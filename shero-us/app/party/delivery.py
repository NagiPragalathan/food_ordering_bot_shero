"""Party Orders' Shiprocket riders: one booked for a paid party order, from
its kitchen to the customer's map pin, and followed to the door.

    Book a rider    the team, on the order's admin page, once the food is
                    packed. The order goes to Shiprocket as a prepaid
                    Hyperlocal (Shiprocket Quick) shipment from the kitchen's
                    pickup location - made from the kitchen's own record the
                    first time, as SMO India's Mark ready does - to the pin,
                    and the cheapest rider Shiprocket offers is assigned.
                    Assigning a rider is real: it sends a rider and charges
                    the Shiprocket wallet. The customer is told it is packed.
    Follow it       every 5 minutes (job party_delivery), Shiprocket's
                    tracking: picked up -> Out for delivery (with the tracking
                    link), delivered -> Delivered, each told to the customer
                    as the team's own update buttons do.
    Cancel          cancels the Shiprocket order and its rider; booking again
                    makes a new Shiprocket order (PO-...-2, -3...).

What came back (Shiprocket's ids, courier, AWB, tracking link, status, rider,
any error) is kept on the order's `courier`, so a second press never books
twice and a failed one can simply be pressed again.

It uses the business's Shiprocket API user (DST_SHIPROCKET_EMAIL /
_PASSWORD), the same one SMO India's Mark ready uses. Without it nothing here
runs, and the team's own update buttons work as before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Outlet, PartyOrder
from app.integrations.shiprocket import client as shiprocket
from app.integrations.shiprocket.client import ShiprocketError
from app.party import config, flow
from app.party.config import PartyConfig
from app.party.orders import event
from app.services import shiprocket_booking
from app.services.slots import outlet_tz

log = get_logger(__name__)

PROVIDER = "shiprocket"
# A party order's packed boxes, in cm, as one shipment.
BOX_CM = (45, 45, 30)
# Shiprocket Quick's riders carry up to this; a bigger order goes in the
# team's own vehicle (their update buttons still tell the customer).
MAX_WEIGHT_KG = 20.0
BATCH = 200


@dataclass(frozen=True)
class Result:
    ok: bool
    message: str


def enabled() -> bool:
    """The business has a Shiprocket API user (an Indian courier: never for
    SMO US, whose team delivers and presses the updates)."""
    return (settings.country_code or "").upper() == "IN" and shiprocket.configured()


def details(order: PartyOrder) -> dict:
    return dict(order.courier or {})


def booked(order: PartyOrder) -> bool:
    """A rider is booked (or being assigned) for this order."""
    return bool(details(order).get("assigned"))


def can_book(order: PartyOrder) -> bool:
    return (order.is_paid and order.closed_at is None and not booked(order)
            and order.fulfilment != "delivered")


def can_cancel(order: PartyOrder) -> bool:
    return bool(details(order).get("order_id")) and order.fulfilment != "delivered"


def shiprocket_ref(order: PartyOrder) -> str:
    """The order's id on Shiprocket: its number, then -2, -3 ... after a
    cancelled booking (Shiprocket keeps the cancelled one under the number)."""
    tries = len(details(order).get("cancelled") or [])
    return order.number if not tries else f"{order.number}-{tries + 1}"


def _save(order: PartyOrder, **changes) -> None:
    # A new dict, so the JSON column is seen to change.
    data = details(order)
    data.update(changes)
    order.courier = data


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _money(value) -> float:
    return float(Decimal(str(value or 0)).quantize(Decimal("0.01")))


def payload(order: PartyOrder, outlet: Outlet, *, weight: float, now: datetime | None = None,
            ref: str | None = None) -> dict:
    """The party order as Shiprocket's Create Custom Order takes it: a
    Hyperlocal (HL) prepaid drop at the customer's map pin."""
    now = now or datetime.now(timezone.utc)
    name = (order.customer_name or order.profile_name or "Customer").strip()
    first, _, last = name.partition(" ")
    items = []
    for line in order.items or []:
        if not isinstance(line, dict):
            continue
        quantity = int(line.get("quantity") or 0)
        if quantity < 1:
            continue
        label = str(line.get("name") or line.get("retailer_id") or "Dish")
        items.append({"name": label[:200], "sku": str(line.get("retailer_id") or label)[:50],
                      "units": quantity, "selling_price": _money(line.get("unit_price"))})
    delivery = _money(order.delivery_fee)
    food = _money(Decimal(str(order.total or 0)) - Decimal(str(delivery)))
    if not items:
        # A quote taken outside the menu: one line for the whole order.
        items = [{"name": f"Party order {order.number}", "sku": order.number, "units": 1,
                  "selling_price": food}]
    state = (outlet.state or "").strip()
    length, breadth, height = BOX_CM
    return {
        "order_id": ref or order.number,
        "order_date": now.astimezone(outlet_tz(outlet)).strftime("%Y-%m-%d %H:%M"),
        "pickup_location": outlet.shiprocket_pickup,
        "billing_customer_name": first[:60],
        "billing_last_name": last[:60],
        "billing_address": (order.address or "")[:200],
        "billing_address_2": f"Party order {order.number}"[:200],
        # A hyperlocal drop is in the kitchen's own city.
        "billing_city": (outlet.city or "")[:30],
        "billing_pincode": order.postal_code,
        "billing_state": shiprocket_booking.STATES.get(state.upper(), state),
        "billing_country": "India",
        "billing_email": (order.email or settings.shiprocket_email).strip(),
        "billing_phone": _digits(order.whatsapp_number)[-10:],
        "shipping_is_billing": True,
        "order_items": items,
        "payment_method": "Prepaid",
        "shipping_charges": delivery,
        "total_discount": _money(order.discount),
        # After deductions, before the delivery charge: Shiprocket adds that.
        "sub_total": food,
        "length": length, "breadth": breadth, "height": height,
        "weight": weight,
        "latitude": order.latitude,
        "longitude": order.longitude,
        "shipping_method": "HL",
    }


async def book(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, *,
               weight: float | None = None, by: str) -> Result:
    """Book a Shiprocket rider for this paid party order (module docstring)."""
    number = order.number
    weight = float(weight if weight is not None else cfg.delivery_weight_kg)
    if not enabled():
        return Result(False, "Shiprocket is not connected on this bot, so no rider was booked.")
    if not order.is_paid:
        return Result(False, f"{number} is not paid.")
    if booked(order):
        return Result(True, f"{number} already has a Shiprocket rider booked.")
    if order.fulfilment == "delivered" or order.closed_at is not None:
        return Result(False, f"{number} is delivered or closed: there is nothing to book.")
    if not 0 < weight <= MAX_WEIGHT_KG:
        return Result(False, f"A Shiprocket rider carries up to {MAX_WEIGHT_KG:g} kg. Enter the "
                             "packed weight, or deliver a bigger order yourselves.")
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    if outlet is None:
        return Result(False, f"{number} has no kitchen to collect it from.")
    if order.latitude is None or order.longitude is None:
        return Result(False, f"{number} has no map pin for the drop, which Shiprocket needs.")

    now = datetime.now(timezone.utc)
    try:
        # A kitchen without one gets its pickup location now, from its own record.
        await shiprocket_booking.ensure_pickup(session, outlet)
        if not details(order).get("shipment_id"):
            created = await shiprocket.create_order(
                payload(order, outlet, weight=weight, now=now, ref=shiprocket_ref(order)))
            if not created.get("shipment_id"):
                raise ShiprocketError("no shipment came back: "
                                      + str(created.get("message") or created)[:200])
            _save(order, provider=PROVIDER, order_id=str(created.get("order_id") or ""),
                  shipment_id=str(created["shipment_id"]),
                  status=str(created.get("status") or "NEW"), created_at=now.isoformat(),
                  weight_kg=weight, error=None)
            await session.flush()
        shipment_id = details(order)["shipment_id"]

        # The cheapest rider Shiprocket offers; without an answer, its default one.
        options = None
        try:
            options = await shiprocket.hyperlocal_rates(
                pickup_postcode=outlet.postal_code, delivery_postcode=order.postal_code or "",
                lat_from=None if outlet.latitude is None else float(outlet.latitude),
                long_from=None if outlet.longitude is None else float(outlet.longitude),
                lat_to=order.latitude, long_to=order.longitude, weight=weight)
        except ShiprocketError as exc:
            log.warning("party_shiprocket_rates_failed", number=number, error=exc.message)
        if options == []:
            raise ShiprocketError("no rider is available for this drop right now")
        choice = (options or [None])[0]

        assigned = shiprocket.assignment(
            await shiprocket.assign_rider(shipment_id, (choice or {}).get("id")))
        if assigned["error"]:
            raise ShiprocketError(assigned["error"])
    except Exception as exc:  # noqa: BLE001 - any failure is the same failed booking
        if isinstance(exc, ShiprocketError):
            reason = exc.message
            log.error("party_shiprocket_booking_failed", number=number, error=reason)
        else:
            reason = (f"an unexpected error on our side ({exc.__class__.__name__}); "
                      "tell the tech team")
            log.exception("party_shiprocket_booking_crashed", number=number)
        _save(order, provider=PROVIDER, error=reason[:300], failed_at=now.isoformat())
        await event(session, order, "team", f"Shiprocket rider not booked: {reason}"[:300])
        await session.flush()
        return Result(False, f"Shiprocket could not book a rider for {number}: {reason}")

    awb = assigned["awb"]
    who = assigned["courier"] or (choice or {}).get("name")
    _save(order, assigned=True, awb=awb, courier_name=who, fee=(choice or {}).get("rate"),
          booked_at=now.isoformat(), booked_by=by, error=None,
          status="Rider assigned" if awb else "Assigning a rider",
          tracking_url=f"https://shiprocket.co/tracking/{awb}" if awb else None)
    await event(session, order, "team",
                f"Shiprocket rider booked by {by}" + (f": {who}, AWB {awb}" if awb else ""),
                data={"courier": details(order)})
    await session.flush()
    log.info("party_shiprocket_rider_booked", number=number, awb=awb, courier=who)
    # The rider is coming for packed food: the customer is told, once.
    if order.fulfilment not in ("packed", "dispatched", "delivered"):
        await flow.fulfilment(session, order, cfg, "packed", by=by)
    return Result(True, f"{number}: a Shiprocket rider is booked"
                        + (f" ({who}, AWB {awb})." if awb else ". Shiprocket is assigning one now."))


async def cancel(session: AsyncSession, order: PartyOrder, *, by: str) -> Result:
    """Cancel the order's Shiprocket order and its rider. What was booked is
    kept under `cancelled`; booking again makes a new Shiprocket order."""
    number = order.number
    info = details(order)
    if not info.get("order_id"):
        if info.get("shipment_id"):
            return Result(False, f"{number}: cancel it on Shiprocket's dashboard "
                                 f"(shipment {info['shipment_id']}).")
        return Result(False, f"{number} has no Shiprocket booking to cancel.")
    if order.fulfilment == "delivered":
        return Result(False, f"{number} is delivered: there is nothing to cancel.")
    try:
        await shiprocket.cancel_order(info["order_id"])
    except ShiprocketError as exc:
        log.error("party_shiprocket_cancel_failed", number=number, error=exc.message)
        return Result(False, f"Shiprocket could not cancel {number}: {exc.message}")
    now = datetime.now(timezone.utc).isoformat()
    history = list(info.get("cancelled") or [])
    history.append({k: info.get(k) for k in ("order_id", "shipment_id", "awb", "courier_name", "fee")}
                   | {"at": now, "by": by})
    _save(order, cancelled=history, assigned=False, order_id=None, shipment_id=None, awb=None,
          courier_name=None, fee=None, tracking_url=None, rider=None, eta=None, error=None,
          status="Cancelled on Shiprocket", cancelled_at=now)
    await event(session, order, "team", f"Shiprocket booking cancelled by {by}")
    await session.flush()
    log.info("party_shiprocket_booking_cancelled", number=number)
    return Result(True, f"{number}: the Shiprocket booking is cancelled. Book a rider again "
                        "when it is ready.")


def phase(status: str | None) -> str:
    """Shiprocket's tracking status as the customer's update: "dispatched"
    (picked up, on the way), "delivered", "cancelled", or "" (not yet)."""
    said = (status or "").upper()
    if not said:
        return ""
    if "CANCEL" in said or "RTO" in said or "UNDELIVERED" in said or "NOT DELIVERED" in said:
        return "cancelled" if "CANCEL" in said else ""
    if "DELIVERED" in said:
        return "delivered"
    if any(word in said for word in ("PICKED", "OUT FOR DELIVERY", "IN TRANSIT", "SHIPPED")):
        return "dispatched"
    # "Reached at destination hub" is on the way; a rider who has reached the
    # pickup point (the kitchen), or a parcel back with the seller, is not.
    if "REACHED" in said and not any(word in said for word in ("PICKUP", "SELLER", "BACK")):
        return "dispatched"
    return ""


async def check(session: AsyncSession, order: PartyOrder, cfg: PartyConfig) -> Result:
    """Ask Shiprocket where this order's rider is, keep the answer, and tell
    the customer when it is picked up or delivered."""
    info = details(order)
    if not info.get("shipment_id"):
        return Result(False, f"{order.number} has no Shiprocket shipment yet.")
    try:
        found = shiprocket.tracking(await shiprocket.track_shipment(info["shipment_id"]))
    except ShiprocketError as exc:
        _save(order, check_error=exc.message[:300],
              checked_at=datetime.now(timezone.utc).isoformat())
        await session.flush()
        return Result(False, f"Could not reach Shiprocket for {order.number}: {exc.message}")
    # The rider (name, phone, where they are) and Shiprocket's own events: the
    # Track rider page (app/party/tracking.py).
    changes = {k: v for k, v in {
        "status": found["status"], "status_code": found["status_code"], "awb": found["awb"],
        "rider": found["rider"], "rider_name": found["rider_name"],
        "rider_phone": found["rider_phone"], "rider_lat": found["rider_lat"],
        "rider_lng": found["rider_lng"], "eta": found["eta"], "tracking_url": found["url"],
        "courier_name": found["courier"], "picked_up_at": found["picked_up_at"],
        "events": found["events"]}.items() if v}
    if changes.get("awb") and not changes.get("tracking_url") and not info.get("tracking_url"):
        changes["tracking_url"] = f"https://shiprocket.co/tracking/{changes['awb']}"
    changes["checked_at"] = datetime.now(timezone.utc).isoformat()
    changes["check_error"] = None
    _save(order, **changes)
    now_phase = phase(found["status"])
    if now_phase == "delivered" and order.fulfilment != "delivered":
        await flow.fulfilment(session, order, cfg, "delivered", by="Shiprocket")
    elif now_phase == "dispatched" and order.fulfilment not in ("dispatched", "delivered"):
        await flow.fulfilment(session, order, cfg, "dispatched", by="Shiprocket")
    elif now_phase == "cancelled" and info.get("assigned"):
        _save(order, assigned=False,
              error="Shiprocket cancelled this shipment: book a rider again, or deliver it "
                    "yourselves")
        await event(session, order, "team", f"Shiprocket cancelled the shipment ({found['status']})")
    await session.flush()
    status = found["status"] or found["error"] or "no update yet"
    return Result(True, f"{order.number}: {status}"
                        + (f" · rider {found['rider']}" if found["rider"] else ""))


SHADOWFAX_CHECK = timedelta(minutes=10)


def waiting_for_rider(rows) -> list:
    """The orders with a rider booked and not delivered yet, in order."""
    return [o for o in rows if booked(o) and o.fulfilment != "delivered"]


def _quiet_for(order: PartyOrder, now: datetime) -> timedelta:
    """How long since Shadowfax last told us anything about this booking."""
    info = details(order)
    times = []
    for key in ("pushed_at", "checked_at", "booked_at"):
        try:
            when = datetime.fromisoformat(str(info.get(key) or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        times.append(when if when.tzinfo else when.replace(tzinfo=timezone.utc))
    return now - max(times) if times else SHADOWFAX_CHECK


async def run(session: AsyncSession) -> int:
    """Every booked, undelivered party order's rider, checked once."""
    if not enabled():
        return 0
    from app.party import shadowfax as party_shadowfax

    cfg = await config.load(session, fresh=True)
    rows = (await session.execute(
        select(PartyOrder).where(PartyOrder.paid_at.is_not(None),
                                 PartyOrder.delivered_at.is_(None))
        .order_by(PartyOrder.paid_at))).scalars().all()
    # Only orders with a rider on the way: paid orders waiting for a booking
    # (or marked delivered by hand) must never fill the batch and starve them.
    due = waiting_for_rider(rows)[:BATCH]
    now = datetime.now(timezone.utc)
    checked = 0
    for order in due:
        try:
            async with session.begin_nested():
                if details(order).get("provider") == "shadowfax":
                    # Pushes keep it current; a check is the safety net for a
                    # push that never came.
                    if _quiet_for(order, now) >= SHADOWFAX_CHECK:
                        await party_shadowfax.check(session, order)
                        checked += 1
                elif (await check(session, order, cfg)).ok:
                    checked += 1
        except Exception as exc:  # noqa: BLE001 - one order never stops the rest
            log.error("party_delivery_check_failed", number=order.number, error=str(exc))
    if checked:
        log.info("party_deliveries_checked", checked=checked)
    return checked
