"""Mark ready: book a Shiprocket rider for a prepared order (own delivery).

When the food is prepared, staff press Mark ready on the Delivery queue or
the Orders page. The order is created on Shiprocket as a Hyperlocal
shipment - from the kitchen's Shiprocket pickup location to the customer's
map pin, prepaid - and a rider is assigned to it, the cheapest Shiprocket
offers. What came back (Shiprocket's ids, the courier, its tracking number
and link, the status, any error) is kept on the order's `courier`, so a
second press never books twice and a failed one can simply be pressed again.

A kitchen without a Shiprocket pickup location gets one on its first Mark
ready: created on Shiprocket from the kitchen's own address, the cook's
WhatsApp number, PIN code and map pin (ensure_pickup), and kept on the
kitchen. The rider goes where the kitchen record says the food is cooked.

Cancel booking cancels the Shiprocket order (and its rider); the order can
then be marked ready again, which creates a new Shiprocket order. Cancelling
the order itself (ops API) cancels its Shiprocket booking too.

Out for delivery and Delivered stay with the staff, as before. Without a
Shiprocket API user (DST_SHIPROCKET_EMAIL / _PASSWORD) nothing here runs and
the business's own riders deliver.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Customer, Order, OrderStage, Outlet, PaymentStatus
from app.integrations.shiprocket import client as shiprocket
from app.integrations.shiprocket.client import ShiprocketError
from app.services import dst_crm
from app.services.slots import outlet_tz

log = get_logger(__name__)

PROVIDER = "shiprocket"
# The stage an order can be marked ready in: paid and with the kitchen. Before
# that its one step is Send to kitchen; after the rider, Out for delivery.
READY_STAGES = (OrderStage.SENT_TO_KITCHEN,)
# One food order's box, in cm (Shiprocket asks for every shipment's size).
BOX_CM = (25, 25, 10)
# Shiprocket wants a state's name; a kitchen may have been saved with its code.
STATES = {
    "AP": "Andhra Pradesh", "KA": "Karnataka", "KL": "Kerala", "TN": "Tamil Nadu",
    "TS": "Telangana", "TG": "Telangana", "MH": "Maharashtra", "DL": "Delhi",
    "GJ": "Gujarat", "WB": "West Bengal", "UP": "Uttar Pradesh", "HR": "Haryana",
    "PY": "Puducherry", "GA": "Goa", "RJ": "Rajasthan", "MP": "Madhya Pradesh",
}


# An AWB is what starts Shiprocket's rider search. A booking it answered
# without one (status NEW, no courier) is cancelled by Shiprocket 30 minutes
# later with "This AWB has been cancelled": 11, 15 and 18 Dec 2026, every one
# exactly 30 minutes after it was made. So a missing AWB is asked for again
# (at most once a minute, AWB_TRIES in all) and the team is alerted after
# AWB_ALERT_MINUTES, while there is still time to act.
NO_AWB_STATUS = "No AWB yet"
AWB_TRIES = 5
AWB_RETRY_SECONDS = 60
AWB_ALERT_MINUTES = 10
ANSWER_CHARS = 600


def answer_text(answer) -> str:
    """Shiprocket's reply to Generate AWB, as text short enough to keep."""
    import json

    try:
        text = json.dumps(answer, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(answer)
    return text[:ANSWER_CHARS]


@dataclass(frozen=True)
class Result:
    ok: bool
    message: str


def enabled() -> bool:
    """Mark ready books riders: own delivery, with a Shiprocket API user."""
    return settings.delivery_provider == "own" and shiprocket.configured()


def details(order: Order) -> dict:
    return dict(order.courier or {})


def booked(order: Order) -> bool:
    """A rider is booked (or being assigned) for this order."""
    return bool(details(order).get("assigned"))


def can_mark_ready(order: Order) -> bool:
    # A rider the team booked outside (services/outside_rider.py) is a booking too.
    return (order.payment_status == PaymentStatus.PAID
            and order.stage in {str(s) for s in READY_STAGES}
            and not booked(order) and not details(order).get("outside"))


def awaits_rider(order: Order) -> bool:
    """The order's next step is Mark ready (Shiprocket connected, with the
    kitchen, no rider yet): the pages show that one button, not Out for
    delivery beside it."""
    return enabled() and can_mark_ready(order)


def can_cancel(order: Order) -> bool:
    """There is a Shiprocket order to cancel, and the food is not delivered."""
    return bool(details(order).get("order_id")) and order.stage != str(OrderStage.DELIVERED)


def shiprocket_ref(order: Order) -> str:
    """The order's id on Shiprocket: its number, then -2, -3 ... after a
    cancelled booking (Shiprocket keeps the cancelled one under the number)."""
    tries = len(details(order).get("cancelled") or [])
    return order.order_number if not tries else f"{order.order_number}-{tries + 1}"


def answer_lost(exc: BaseException) -> bool:
    """The call may have been done on their side: it timed out after being
    sent, or they failed (5xx). A refusal (4xx) or a call that never left
    (cannot connect) did nothing."""
    from app.integrations.base import NEVER_SENT

    status = getattr(exc, "status_code", None)
    if status is not None:
        return status >= 500
    cause = exc.__cause__
    return isinstance(cause, httpx.HTTPError) and not isinstance(cause, NEVER_SENT)


def _save(order: Order, **changes) -> None:
    # A new dict, so the JSON column is seen to change.
    data = details(order)
    data.update(changes)
    order.courier = data


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def indian_mobile(value: str | None) -> str:
    """The 10-digit Indian mobile a courier needs, from "+91 98765 43210",
    "919876543210" or "09876543210". A number from another country raises
    ValueError: its last 10 digits would ring a stranger."""
    digits = _digits(value)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) != 10:
        raise ValueError(f"{value or 'no number'} is not an Indian mobile number")
    return digits


def pincode(value) -> str:
    """A 6-digit PIN code, from "600 041" or "600041 "; else as it was."""
    digits = _digits(str(value or ""))
    return digits if len(digits) == 6 else str(value or "").strip()


def _money(value) -> float:
    return float(Decimal(str(value or 0)).quantize(Decimal("0.01")))


def pin_link(order: Order) -> str:
    """"Pin: <Google Maps link>" at the customer's exact pin, or "" without one."""
    lat, lng = _coord(order.delivery_latitude), _coord(order.delivery_longitude)
    if lat is None or lng is None:
        return ""
    return f"Pin: https://maps.google.com/?q={lat:.6f},{lng:.6f}"


def _coord(value) -> float | None:
    """A map-pin coordinate as a plain number. The order's pin is a Numeric
    column, so it comes back from the database as a Decimal, which JSON
    cannot carry."""
    return None if value is None else float(value)


# --- the kitchen's pickup location ------------------------------------------------------------
PICKUP_NAME_LIMIT = 36          # Shiprocket's limit on a pickup location's name
SKID_RE = re.compile(r"SKID[\s-]*(?:IND[\s-]*)?(\d+)\s*([A-Z])?\b", re.I)


def pickup_name(outlet: Outlet) -> str:
    """The name a kitchen's own pickup location gets on Shiprocket:
    "DST SKID-1263 A" from "Shero Home Food-Chettinad SKID-IND-1263 A"."""
    found = SKID_RE.search(outlet.name or "")
    if found:
        name = f"DST SKID-{found.group(1)}" + (f" {found.group(2).upper()}" if found.group(2) else "")
    else:
        name = f"DST {outlet.code or outlet.name or 'kitchen'}"
    return name[:PICKUP_NAME_LIMIT].strip()


def _split_address(text: str, limit: int = 80) -> tuple[str, str]:
    """Two address lines, the first ending at a comma where it can."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text, ""
    cut = text.rfind(",", 0, limit)
    cut = cut if cut > 20 else limit
    return text[:cut].strip(" ,"), text[cut:].strip(" ,")[:limit]


def pickup_payload(outlet: Outlet, name: str) -> dict:
    """The kitchen as Shiprocket's Add Pickup Location takes it."""
    line1, line2 = _split_address(", ".join(
        p for p in (outlet.address_line1, outlet.address_line2) if p))
    state = (outlet.state or "").strip()
    return {
        "pickup_location": name,
        "name": (outlet.name or "Shero kitchen")[:60],
        "email": (outlet.kitchen_email or settings.shiprocket_email).strip(),
        # The cook's own number: the rider calls them, not a head-office line.
        "phone": _digits(outlet.kitchen_whatsapp or outlet.phone)[-10:],
        "address": line1,
        "address_2": line2,
        "city": (outlet.city or "")[:30],
        "state": STATES.get(state.upper(), state),
        "country": "India",
        "pin_code": str(outlet.postal_code or "").strip(),
        "lat": outlet.latitude,
        "long": outlet.longitude,
    }


async def ensure_pickup(session: AsyncSession, outlet: Outlet) -> str:
    """The kitchen's Shiprocket pickup location, created from its own record
    the first time it is needed. Raises ShiprocketError when Shiprocket
    refuses the address."""
    current = (outlet.shiprocket_pickup or "").strip()
    if current:
        return current
    name = pickup_name(outlet)
    try:
        await shiprocket.add_pickup(pickup_payload(outlet, name))
    except ShiprocketError as exc:
        # Already there (an earlier press that failed afterwards): use it.
        if not any(n.strip().lower() == name.lower() for n in await shiprocket.pickup_locations()):
            raise ShiprocketError(f"could not add this kitchen's pickup address to Shiprocket "
                                  f"({exc.message}). Check the kitchen's address and number on "
                                  "the Kitchens page") from exc
    outlet.shiprocket_pickup = name
    await session.flush()
    log.info("shiprocket_pickup_created", outlet=outlet.code, pickup=name)
    return name


def order_payload(order: Order, outlet: Outlet, customer: Customer | None, *,
                  now: datetime | None = None, ref: str | None = None) -> dict:
    """The order as Shiprocket's Create Custom Order takes it, for a
    Hyperlocal (HL) prepaid drop at the customer's map pin."""
    now = now or datetime.now(timezone.utc)
    name = ((customer.name if customer else None)
            or (customer.whatsapp_profile_name if customer else None) or "Customer").strip()
    first, _, last = name.partition(" ")
    try:
        phone = indian_mobile(order.contact_number or (customer.whatsapp_number if customer else ""))
    except ValueError as exc:
        raise ShiprocketError(f"{exc}: put an Indian contact number on the order") from exc
    items = []
    for line in order.items or []:
        quantity = int(line.get("quantity") or 0)
        if quantity < 1:
            continue
        label = str(line.get("name") or line.get("retailer_id") or "Dish")
        items.append({
            "name": label[:200],
            "sku": str(line.get("retailer_id") or label)[:50],
            "units": quantity,
            "selling_price": _money(line.get("unit_price")),
        })
    delivery = _money(Decimal(str(order.delivery_fee or 0)) + Decimal(str(order.extra_fees or 0)))
    state = (outlet.state or "").strip()
    length, breadth, height = BOX_CM
    return {
        "order_id": ref or order.order_number,
        "order_date": now.astimezone(outlet_tz(outlet)).strftime("%Y-%m-%d %H:%M"),
        "pickup_location": outlet.shiprocket_pickup,
        "billing_customer_name": first[:60],
        "billing_last_name": last[:60],
        "billing_address": (order.delivery_address or "")[:200],
        # The rider reads this line: the exact pin comes first, as a link that
        # opens the map at the door, so a cut at 200 characters cannot lose it.
        "billing_address_2": ", ".join(p for p in (pin_link(order), order.apartment_unit,
                                                   order.delivery_instructions) if p)[:200],
        # A hyperlocal drop is in the kitchen's own city.
        "billing_city": (outlet.city or "")[:30],
        "billing_pincode": pincode(order.postal_code),
        "billing_state": STATES.get(state.upper(), state),
        "billing_country": "India",
        "billing_email": (customer.email if customer and customer.email else settings.shiprocket_email.strip()),
        "billing_phone": phone,
        "shipping_is_billing": True,
        "order_items": items,
        "payment_method": "Prepaid",
        "shipping_charges": delivery,
        "total_discount": _money(order.discount),
        # After deductions, before the delivery charge: Shiprocket adds that.
        "sub_total": _money(Decimal(str(order.total or 0)) - Decimal(str(delivery))),
        "length": length, "breadth": breadth, "height": height,
        "weight": settings.shiprocket_weight_kg,
        "latitude": _coord(order.delivery_latitude),
        "longitude": _coord(order.delivery_longitude),
        "shipping_method": "HL",
    }


async def mark_ready(session: AsyncSession, order: Order) -> Result:
    """Book a Shiprocket rider for this order (see the module docstring)."""
    number = order.order_number
    if not enabled():
        return Result(False, "Shiprocket is not connected yet, so no rider was booked.")
    if order.payment_status != PaymentStatus.PAID:
        return Result(False, f"{number} is not paid.")
    if booked(order):
        return Result(True, f"{number} already has a Shiprocket rider booked.")
    if order.stage not in {str(s) for s in READY_STAGES}:
        return Result(False, f"{number} is {order.stage}: only an order with the kitchen can be marked ready.")
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    if outlet is None:
        return Result(False, f"{number} has no kitchen to collect it from.")
    if order.delivery_latitude is None or order.delivery_longitude is None:
        return Result(False, f"{number} has no map pin for the drop, which Shiprocket needs.")
    customer = await session.get(Customer, order.customer_id)

    now = datetime.now(timezone.utc)
    # The food is ready: recorded once, and the customer told (Food Ready),
    # whether or not a rider can be booked just now.
    from app.services import order_updates
    await order_updates.record_ready(session, order)
    try:
        # A kitchen without one gets its pickup location now, from its own record.
        await ensure_pickup(session, outlet)
        info = details(order)
        if not info.get("shipment_id"):
            ref = shiprocket_ref(order)
            try:
                created = await shiprocket.create_order(
                    order_payload(order, outlet, customer, now=now, ref=ref))
            except ShiprocketError as exc:
                if answer_lost(exc):
                    # Shiprocket may have made the order: that reference is
                    # never used again (Shiprocket refuses a repeat), and the
                    # team is told where to look.
                    history = list(details(order).get("cancelled") or [])
                    history.append({"ref": ref, "at": now.isoformat(), "by": "us",
                                    "answer_lost": True})
                    _save(order, cancelled=history)
                    log.warning("shiprocket_answer_lost", order_number=number, ref=ref)
                    raise ShiprocketError(
                        f"{exc.message}. Shiprocket may have made order {ref} anyway: cancel it "
                        "on Shiprocket's dashboard if it is there; Mark ready books under a "
                        "new reference") from exc
                raise
            if not created.get("shipment_id"):
                raise ShiprocketError("no shipment came back: "
                                      + str(created.get("message") or created)[:200])
            _save(order, provider=PROVIDER, order_id=str(created.get("order_id") or ""),
                  shipment_id=str(created["shipment_id"]), status=str(created.get("status") or "NEW"),
                  created_at=now.isoformat(), error=None)
            await session.flush()
        shipment_id = details(order)["shipment_id"]

        # The cheapest rider Shiprocket offers; without an answer, its default one.
        # Shiprocket Quick comes without a courier id: Shiprocket then assigns it.
        options = None
        try:
            options = await shiprocket.hyperlocal_rates(
                pickup_postcode=outlet.postal_code, delivery_postcode=order.postal_code or "",
                lat_from=_coord(outlet.latitude), long_from=_coord(outlet.longitude),
                lat_to=_coord(order.delivery_latitude), long_to=_coord(order.delivery_longitude),
                weight=settings.shiprocket_weight_kg)
        except ShiprocketError as exc:
            log.warning("shiprocket_rates_failed", order_number=number, error=exc.message)
        if options == []:
            raise ShiprocketError("no rider is available for this drop right now")
        choice = (options or [None])[0]

        answer = await shiprocket.assign_rider(shipment_id, (choice or {}).get("id"))
        # Shiprocket's own words, kept: the evidence when an AWB never comes.
        _save(order, assign_answer=answer_text(answer), assign_asked_at=now.isoformat())
        assigned = shiprocket.assignment(answer)
        if assigned["error"]:
            raise ShiprocketError(assigned["error"])
    except Exception as exc:  # noqa: BLE001 - any failure is the same failed booking
        # Food Ready is already recorded and the customer told: the press must
        # end here, kept, and never as an error page. A crash would undo the
        # ready time, and every press after it would message the customer again.
        if isinstance(exc, ShiprocketError):
            reason = exc.message
            log.error("shiprocket_booking_failed", order_number=number, error=reason)
        else:
            reason = f"an unexpected error on our side ({exc.__class__.__name__}); tell the tech team"
            log.exception("shiprocket_booking_crashed", order_number=number)
        _save(order, provider=PROVIDER, error=reason[:300], failed_at=now.isoformat())
        await session.flush()
        return Result(False, f"Shiprocket could not book a rider for {number}: {reason}")

    awb = assigned["awb"]
    _save(order, assigned=True, awb=awb, courier_name=assigned["courier"] or (choice or {}).get("name"),
          fee=(choice or {}).get("rate"), booked_at=now.isoformat(), error=None,
          status="Rider assigned" if awb else NO_AWB_STATUS,
          awb_pending=not awb, awb_tries=1, awb_alerted=False,
          tracking_url=f"https://shiprocket.co/tracking/{awb}" if awb else None)
    if not awb:
        log.warning("shiprocket_awb_not_given", order_number=number,
                    answer=details(order).get("assign_answer", "")[:200])
    if order.pos_store_code:
        # The Shero POS's kitchen app shows who is coming (app/pos/outbound.py).
        from app.pos import outbound as pos_outbound
        pos_outbound.rider(order, "RIDER_ASSIGNED", name=details(order).get("courier_name"))
    await session.flush()
    # The dispatch event: DST's CRM moves the lead to Delivery Status.
    await dst_crm.record_dispatch(customer, order, booked=True)
    log.info("shiprocket_rider_booked", order_number=number, awb=awb,
             courier=details(order).get("courier_name"))
    who = details(order).get("courier_name")
    if not awb:
        return Result(True, f"{number} is ready and booked on Shiprocket, but Shiprocket gave no AWB "
                            "yet, so no rider is being searched. We ask Shiprocket again every few "
                            f"minutes and alert the team if none comes within {AWB_ALERT_MINUTES} "
                            "minutes (Shiprocket cancels a shipment without one after 30).")
    return Result(True, f"{number} is ready: a rider is booked on Shiprocket ({who}, AWB {awb}).")


async def cancel_booking(session: AsyncSession, order: Order) -> Result:
    """Cancel the order's Shiprocket order and its rider. What was booked is
    kept under `cancelled`; Mark ready can then book afresh."""
    number = order.order_number
    info = details(order)
    if not info.get("order_id"):
        if info.get("shipment_id"):
            return Result(False, f"{number}: cancel it on Shiprocket's dashboard "
                                 f"(shipment {info['shipment_id']}).")
        return Result(False, f"{number} has no Shiprocket booking to cancel.")
    if order.stage == str(OrderStage.DELIVERED):
        return Result(False, f"{number} is delivered: there is nothing to cancel.")
    try:
        answer = await shiprocket.cancel_order(info["order_id"])
    except ShiprocketError as exc:
        log.error("shiprocket_cancel_failed", order_number=number, error=exc.message)
        return Result(False, f"Shiprocket could not cancel {number}: {exc.message}")
    now = datetime.now(timezone.utc).isoformat()
    history = list(info.get("cancelled") or [])
    history.append({k: info.get(k) for k in ("order_id", "shipment_id", "awb", "courier_name", "fee")}
                   | {"at": now})
    _save(order, cancelled=history, assigned=False, order_id=None, shipment_id=None, awb=None,
          courier_name=None, fee=None, tracking_url=None, rider=None, eta=None, error=None,
          status="Cancelled on Shiprocket", cancelled_at=now)
    if order.pos_store_code:
        from app.pos import outbound as pos_outbound
        pos_outbound.rider(order, "RIDER_CANCELLED")
    await session.flush()
    await dst_crm.record_dispatch(await session.get(Customer, order.customer_id), order, booked=False)
    log.info("shiprocket_booking_cancelled", order_number=number, order_id=history[-1]["order_id"],
             answer=str(answer.get("message") or "")[:120])
    return Result(True, f"{number}: the Shiprocket booking is cancelled"
                        + (" and its rider released." if history[-1].get("awb") else ".")
                        + " Mark ready books again.")


async def check_rider(session: AsyncSession, order: Order) -> Result:
    """Ask Shiprocket where this order's rider is, and keep the answer: the
    status, the rider (name, phone, where they are), the ETA and Shiprocket's
    own events (the Track rider page, services/rider_tracking.py). A shipment
    Shiprocket cancelled on its side is released, as Cancel booking would, so
    Mark ready books again."""
    info = details(order)
    if not info.get("shipment_id"):
        return Result(False, f"{order.order_number} has no Shiprocket shipment yet.")
    try:
        found = shiprocket.tracking(await shiprocket.track_shipment(info["shipment_id"]))
    except ShiprocketError as exc:
        _save(order, check_error=exc.message[:300],
              checked_at=datetime.now(timezone.utc).isoformat())
        if info.get("awb_pending"):
            # Tracking may refuse a shipment with no AWB: still ask for one.
            await _ask_awb_again(session, order)
        await session.flush()
        return Result(False, f"Could not reach Shiprocket for {order.order_number}: {exc.message}")
    now = datetime.now(timezone.utc).isoformat()
    changes = {k: v for k, v in {
        "status": found["status"], "status_code": found["status_code"], "awb": found["awb"],
        "rider": found["rider"], "rider_name": found["rider_name"],
        "rider_phone": found["rider_phone"], "rider_lat": found["rider_lat"],
        "rider_lng": found["rider_lng"], "eta": found["eta"], "tracking_url": found["url"],
        "courier_name": found["courier"], "picked_up_at": found["picked_up_at"],
        "delivered_at": found["delivered_at"]}.items() if v}
    if found["events"]:
        changes["events"] = found["events"]
    if changes.get("awb") and not changes.get("tracking_url") and not info.get("tracking_url"):
        changes["tracking_url"] = f"https://shiprocket.co/tracking/{changes['awb']}"
    _save(order, checked_at=now, check_error=None, **changes)
    if changes.get("awb") and info.get("awb_pending"):
        _save(order, awb_pending=False)
        log.info("shiprocket_awb_came_late", order_number=order.order_number, awb=changes["awb"])
    if found["cancelled"] and order.stage != str(OrderStage.DELIVERED):
        said = found["error"] or found["status"] or "Cancelled"
        if not (info.get("awb") or changes.get("awb")):
            said = f"cancelled without ever giving an AWB, so no rider was searched ({said})"
        await _settle_cancelled(session, order, said)
        return Result(True, f"{order.order_number}: Shiprocket cancelled this booking"
                            f" ({said}). Mark ready books again.")
    if details(order).get("awb_pending"):
        await _ask_awb_again(session, order)
    await session.flush()
    if is_delivered(found):
        from app.services import order_updates
        await order_updates.courier_delivered(session, order, "shiprocket")
    status = found["status"] or found["error"] or "no update yet"
    return Result(True, f"{order.order_number}: {status}"
                        + (f" · rider {found['rider']}" if found["rider"] else ""))


def _since(moment: str | None, now: datetime) -> float | None:
    """Seconds from an ISO time kept on the courier to now (None if not kept)."""
    try:
        then = datetime.fromisoformat(str(moment))
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds()


async def _ask_awb_again(session: AsyncSession, order: Order) -> None:
    """Booked, but Shiprocket gave no AWB: ask again (Generate AWB on the same
    shipment, at most once a minute, AWB_TRIES in all), keep its reply, and
    after AWB_ALERT_MINUTES with still none, alert the team once."""
    info = details(order)
    now = datetime.now(timezone.utc)
    tries = int(info.get("awb_tries") or 0)
    waited = _since(info.get("assign_asked_at"), now)
    if tries < AWB_TRIES and (waited is None or waited >= AWB_RETRY_SECONDS):
        try:
            answer = await shiprocket.assign_rider(info["shipment_id"])
        except ShiprocketError as exc:
            answer = {"error": exc.message}
        assigned = shiprocket.assignment(answer) if isinstance(answer, dict) else {"awb": None}
        _save(order, assign_answer=answer_text(answer), assign_asked_at=now.isoformat(),
              awb_tries=tries + 1)
        if assigned.get("awb"):
            awb = assigned["awb"]
            _save(order, awb=awb, awb_pending=False, status="Rider assigned",
                  courier_name=assigned.get("courier") or info.get("courier_name"),
                  tracking_url=f"https://shiprocket.co/tracking/{awb}")
            log.info("shiprocket_awb_came_late", order_number=order.order_number, awb=awb)
            return
    info = details(order)
    booked_for = _since(info.get("booked_at"), now)
    if (not info.get("awb_alerted") and booked_for is not None
            and booked_for >= AWB_ALERT_MINUTES * 60):
        _save(order, awb_alerted=True)
        log.error("shiprocket_awb_missing", order_number=order.order_number,
                  minutes=int(booked_for // 60), tries=info.get("awb_tries"),
                  shipment_id=info.get("shipment_id"),
                  answer=str(info.get("assign_answer") or "")[:200])


def is_delivered(found: dict) -> bool:
    """Shiprocket's answer says the food reached the customer (status 7, a
    delivered date, or the words; "Undelivered" is not)."""
    return not found.get("cancelled") and (
        found.get("status_code") == 7 or bool(found.get("delivered_at"))
        or (found.get("status") or "").strip().upper() == "DELIVERED")


async def _settle_cancelled(session: AsyncSession, order: Order, reason: str) -> None:
    """Shiprocket cancelled the shipment on its side (on its dashboard, or no
    rider took it): the booking goes to `cancelled`, as Cancel booking would,
    so Mark ready books a rider again."""
    info = details(order)
    now = datetime.now(timezone.utc).isoformat()
    history = list(info.get("cancelled") or [])
    history.append({k: info.get(k) for k in ("order_id", "shipment_id", "awb", "courier_name", "fee")}
                   | {"at": now, "by": "Shiprocket", "reason": str(reason)[:200]})
    _save(order, cancelled=history, assigned=False, order_id=None, shipment_id=None, awb=None,
          courier_name=None, fee=None, tracking_url=None, rider=None, rider_name=None,
          rider_phone=None, rider_lat=None, rider_lng=None, eta=None, cancelled_at=now,
          status="Cancelled on Shiprocket",
          error=f"Shiprocket: {str(reason)[:160]}. Mark ready books a rider again.")
    if order.pos_store_code:
        from app.pos import outbound as pos_outbound
        pos_outbound.rider(order, "RIDER_CANCELLED")
    await session.flush()
    await dst_crm.record_dispatch(await session.get(Customer, order.customer_id), order, booked=False)
    log.warning("shiprocket_shipment_cancelled_by_shiprocket", order_number=order.order_number,
                reason=str(reason)[:120])
