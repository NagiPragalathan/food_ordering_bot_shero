"""Mark ready: Shadowfax - SMO India's second rider partner, beside Shiprocket.

When the food is prepared, staff choose the partner on the order: "Mark ready:
Shiprocket" (services/shiprocket_booking.py) or "Mark ready: Shadowfax" (here).
Shadowfax gets a forward marketplace order - picked up from the kitchen's own
address, dropped at the customer's, prepaid - and answers with its AWB. What
came back is kept on the order's `courier` with provider "shadowfax", the same
field Shiprocket uses, so an order booked with one partner is never booked with
the other, and a failed press can simply be pressed again.

Status pushes (api/routes/webhooks_shadowfax.py) update the status, the rider
and where the parcel is. Check rider asks Shadowfax's tracking API. Cancel
booking cancels it on Shadowfax (it cannot be reopened); Mark ready can then
book again, as `<order number>-R2` and so on. Out for delivery and Delivered
stay with the staff, as with Shiprocket.

Without DST_SHADOWFAX_TOKEN nothing here runs. Shadowfax is India only: the
US business never shows it.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Customer, Order, OrderStage, Outlet, PaymentStatus
from app.integrations.shadowfax import client as shadowfax
from app.integrations.shadowfax.client import ShadowfaxError
from app.services import dst_crm
from app.services.shiprocket_booking import (
    READY_STAGES, STATES, Result, answer_lost, booked, can_mark_ready, details, indian_mobile,
)

log = get_logger(__name__)
NO_BOOKING = "no matching booking"

PROVIDER = "shadowfax"
# Shadowfax's status ids (order lifecycle) in the words the pages show.
STATUS_WORDS = {
    "new": "Booked", "assigned_for_seller_pickup": "Rider assigned for pickup",
    "seller_initiated": "Booked", "picked": "Picked up", "recd_at_fwd_hub": "At the hub",
    "assigned_for_delivery": "Rider assigned for delivery", "ofd": "Out for delivery",
    "delivered": "Delivered", "cid": "Customer asked to deliver later", "nc": "Customer not reachable",
    "na": "Delivery not attempted", "on_hold": "On hold", "reopen_ndr": "Delivery to retry",
    "rts": "Returning to the kitchen", "rts_d": "Returned to the kitchen", "rto": "Returning",
    "rto_d": "Returned", "lost": "Lost", "cancelled": "Cancelled", "cancelled_by_client": "Cancelled",
}
# Final: nothing more will happen to this AWB.
FINAL = {"delivered", "rts_d", "rto_d", "lost", "cancelled", "cancelled_by_client"}
# Shadowfax gave up on the shipment: the order is free to be booked again.
FAILED = {"cancelled", "cancelled_by_client", "lost", "rto", "rto_d", "rts", "rts_d"}


def enabled() -> bool:
    """Mark ready can book Shadowfax: SMO India, own delivery, a token set."""
    return settings.delivery_provider == "own" and shadowfax.configured()


def owns(order: Order) -> bool:
    """The order's current booking (or its last failed try) is with Shadowfax."""
    return details(order).get("provider") == PROVIDER


def can_cancel(order: Order) -> bool:
    info = details(order)
    return owns(order) and bool(info.get("awb")) and order.stage != str(OrderStage.DELIVERED)


def shadowfax_ref(order: Order) -> str:
    """The order's id on Shadowfax: its number, then -R2, -R3 ... after a
    cancelled booking (a client order id cannot be used twice)."""
    tries = len([c for c in details(order).get("cancelled") or []
                 if c.get("provider") == PROVIDER])
    return order.order_number if not tries else f"{order.order_number}-R{tries + 1}"


def order_number_of(ref: str) -> str:
    """Back from a Shadowfax client order id to our order number."""
    return re.sub(r"-R\d+$", "", (ref or "").strip(), flags=re.I).upper()


def _save(order: Order, **changes) -> None:
    data = details(order)
    data.update(changes)
    order.courier = data


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _money(value) -> float:
    return float(Decimal(str(value or 0)).quantize(Decimal("0.01")))


def _pincode(value) -> int | str:
    digits = _digits(str(value or ""))
    return int(digits) if len(digits) == 6 else str(value or "")


def _state(value: str | None) -> str:
    state = (value or "").strip()
    return STATES.get(state.upper(), state)


def order_payload(order: Order, outlet: Outlet, customer: Customer | None, *,
                  ref: str | None = None) -> dict:
    """The order as Shadowfax's Create Order (forward, v3) takes it."""
    name = ((customer.name if customer else None)
            or (customer.whatsapp_profile_name if customer else None) or "Customer").strip()
    try:
        phone = indian_mobile(order.contact_number or (customer.whatsapp_number if customer else ""))
    except ValueError as exc:
        raise ShadowfaxError(f"{exc}: put an Indian contact number on the order") from exc
    kitchen_phone = _digits(outlet.kitchen_whatsapp or outlet.phone)[-10:]
    kitchen = {
        "name": (outlet.name or "Shero kitchen")[:60],
        "contact": kitchen_phone,
        "address_line_1": ", ".join(p for p in (outlet.address_line1, outlet.address_line2) if p)[:250],
        "city": (outlet.city or "")[:50],
        "state": _state(outlet.state),
        "pincode": _pincode(outlet.postal_code),
    }
    if outlet.latitude is not None and outlet.longitude is not None:
        kitchen |= {"latitude": float(outlet.latitude), "longitude": float(outlet.longitude)}
    drop = {
        "name": name[:60],
        "contact": phone,
        "address_line_1": (order.delivery_address or "")[:250],
        "address_line_2": ", ".join(p for p in (order.apartment_unit, order.delivery_instructions) if p)[:250],
        # A food drop is in the kitchen's own city.
        "city": (outlet.city or "")[:50],
        "state": _state(outlet.state),
        "pincode": _pincode(order.postal_code),
    }
    if order.delivery_latitude is not None and order.delivery_longitude is not None:
        drop |= {"latitude": float(order.delivery_latitude),
                 "longitude": float(order.delivery_longitude)}
    reference = ref or order.order_number
    items = []
    for line in order.items or []:
        quantity = int(line.get("quantity") or 0)
        if quantity < 1:
            continue
        label = str(line.get("name") or line.get("retailer_id") or "Dish")
        items.append({
            "sku_name": f"{label} x {quantity}"[:200] if quantity > 1 else label[:200],
            "sku_id": str(line.get("retailer_id") or label)[:50],
            "price": _money(Decimal(str(line.get("unit_price") or 0)) * quantity),
            "category": "Food",
            "invoice_no": reference,
        })
    if not items:
        items = [{"sku_name": f"Shero order {order.order_number}", "sku_id": order.order_number,
                  "price": _money(order.total), "category": "Food", "invoice_no": reference}]
    return {
        "order_type": settings.shadowfax_order_type,
        "order_details": {
            "client_order_id": reference,
            "product_value": _money(order.total),
            "payment_mode": "prepaid",
            "cod_amount": 0,
            "order_service": "Regular",
        },
        "customer_details": drop,
        "pickup_details": {"pickup_type": "seller", **kitchen},
        # A refused drop comes back to the kitchen.
        "return_details": {"return_type": "seller", **kitchen},
        "product_details": items,
    }


async def mark_ready(session: AsyncSession, order: Order) -> Result:
    """Book Shadowfax for this order (see the module docstring)."""
    number = order.order_number
    if not enabled():
        return Result(False, "Shadowfax is not connected yet, so no rider was booked.")
    if order.payment_status != PaymentStatus.PAID:
        return Result(False, f"{number} is not paid.")
    if booked(order):
        who = "Shadowfax" if owns(order) else "Shiprocket"
        return Result(owns(order), f"{number} already has a {who} rider booked.")
    if order.stage not in {str(s) for s in READY_STAGES}:
        return Result(False, f"{number} is {order.stage}: only an order with the kitchen can be marked ready.")
    if not owns(order) and details(order).get("order_id"):
        return Result(False, f"{number} still has a Shiprocket order "
                             f"({details(order)['order_id']}): cancel it first, or retry Shiprocket.")
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    if outlet is None:
        return Result(False, f"{number} has no kitchen to collect it from.")
    if not _digits(outlet.kitchen_whatsapp or outlet.phone):
        return Result(False, f"{outlet.name} has no phone number for the Shadowfax rider "
                             "(Kitchens page).")
    customer = await session.get(Customer, order.customer_id)

    now = datetime.now(timezone.utc)
    # The food is ready: recorded once, and the customer told (Food Ready).
    from app.services import order_updates
    await order_updates.record_ready(session, order)
    ref = shadowfax_ref(order)
    try:
        created = await shadowfax.create_order(order_payload(order, outlet, customer, ref=ref))
    except Exception as exc:  # noqa: BLE001 - any failure is the same failed booking
        if isinstance(exc, ShadowfaxError):
            reason = exc.message
            log.error("shadowfax_booking_failed", order_number=number, error=reason)
        else:
            reason = f"an unexpected error on our side ({exc.__class__.__name__}); tell the tech team"
            log.exception("shadowfax_booking_crashed", order_number=number)
        if answer_lost(exc):
            # Shadowfax may have booked it before the answer was lost: that
            # reference is cancelled (if it exists) and never used again.
            try:
                await shadowfax.cancel_order(ref, "Booking answer lost; booked again")
            except ShadowfaxError:
                pass
            history = list(details(order).get("cancelled") or [])
            history.append({"provider": PROVIDER, "ref": ref, "at": now.isoformat(),
                            "by": "us", "answer_lost": True})
            _save(order, cancelled=history)
            reason += (f". Shadowfax may have booked {ref} anyway: it was cancelled, and "
                       "Mark ready books under a new reference")
            log.warning("shadowfax_answer_lost", order_number=number, ref=ref)
        _save(order, provider=PROVIDER, error=reason[:300], failed_at=now.isoformat())
        await session.flush()
        return Result(False, f"Shadowfax could not book {number}: {reason}")

    awb = str(created["awb_number"])
    status_id = str(created.get("status") or "new")
    _save(order, provider=PROVIDER, assigned=True, awb=awb, sfx_ref=ref,
          sfx_id=str(created.get("id") or ""), status_id=status_id,
          status=STATUS_WORDS.get(status_id, str(created.get("status_display") or "Booked")),
          courier_name="Shadowfax" + (" (staging)" if shadowfax.staging() else ""),
          eta=created.get("promised_delivery_date"), booked_at=now.isoformat(),
          error=None, order_id=None, shipment_id=None, tracking_url=None, rider=None)
    if order.pos_store_code:
        from app.pos import outbound as pos_outbound
        pos_outbound.rider(order, "RIDER_ASSIGNED", name="Shadowfax")
    await session.flush()
    await dst_crm.record_dispatch(customer, order, booked=True)
    log.info("shadowfax_booked", order_number=number, awb=awb, staging=shadowfax.staging())
    return Result(True, f"{number} is ready: booked on Shadowfax (AWB {awb})."
                        + (" Staging: no real rider comes." if shadowfax.staging() else ""))


async def cancel_booking(session: AsyncSession, order: Order) -> Result:
    """Cancel the order's Shadowfax booking. What was booked is kept under
    `cancelled`; Mark ready can then book again (either partner)."""
    number = order.order_number
    info = details(order)
    if not (owns(order) and info.get("awb")):
        return Result(False, f"{number} has no Shadowfax booking to cancel.")
    if order.stage == str(OrderStage.DELIVERED):
        return Result(False, f"{number} is delivered: there is nothing to cancel.")
    try:
        await shadowfax.cancel_order(info["awb"])
    except ShadowfaxError as exc:
        log.error("shadowfax_cancel_failed", order_number=number, error=exc.message)
        return Result(False, f"Shadowfax could not cancel {number}: {exc.message}")
    now = datetime.now(timezone.utc).isoformat()
    history = list(info.get("cancelled") or [])
    history.append({"provider": PROVIDER, "awb": info.get("awb"), "ref": info.get("sfx_ref"),
                    "at": now})
    _save(order, cancelled=history, assigned=False, awb=None, sfx_ref=None, sfx_id=None,
          status_id="cancelled", courier_name=None, rider=None, eta=None, error=None,
          status="Cancelled on Shadowfax", cancelled_at=now)
    if order.pos_store_code:
        from app.pos import outbound as pos_outbound
        pos_outbound.rider(order, "RIDER_CANCELLED")
    await session.flush()
    await dst_crm.record_dispatch(await session.get(Customer, order.customer_id), order, booked=False)
    log.info("shadowfax_booking_cancelled", order_number=number, awb=history[-1]["awb"])
    return Result(True, f"{number}: the Shadowfax booking is cancelled. Mark ready books again.")


async def check_rider(session: AsyncSession, order: Order) -> Result:
    """Ask Shadowfax where this order is, and keep the answer."""
    info = details(order)
    if not (owns(order) and info.get("awb")):
        return Result(False, f"{order.order_number} has no Shadowfax booking yet.")
    try:
        found = shadowfax.tracking(await shadowfax.track(info["awb"]))
    except ShadowfaxError as exc:
        return Result(False, f"Could not reach Shadowfax for {order.order_number}: {exc.message}")
    current = _apply(order, status_id=found["status_id"], status=found["status"],
                     location=found["location"], remarks=found["remarks"],
                     rider=found["rider"], rider_contact=found["rider_contact"])
    extra = {k: v for k, v in {"events": found["events"], "tracking_url": found["tracking_url"],
                               "rider_name": found["rider"],
                               "rider_phone": found["rider_contact"]}.items() if v}
    if current:
        _settle(order, found["status_id"])
    _save(order, checked_at=datetime.now(timezone.utc).isoformat(), **extra)
    await session.flush()
    if current and (found["status_id"] or "").strip().lower() == "delivered":
        from app.services import order_updates
        await order_updates.courier_delivered(session, order, PROVIDER)
    return Result(True, f"{order.order_number}: {details(order).get('status') or 'no update yet'}"
                        + (f" · {found['location']}" if found["location"] else ""))


# How far along each status is: a push that arrives late (Shadowfax does not
# promise their order) never moves a booking back, and a final one stays.
RANK = {"new": 0, "seller_initiated": 0, "assigned_for_seller_pickup": 1, "picked": 2,
        "recd_at_fwd_hub": 3, "assigned_for_delivery": 4, "ofd": 5, "cid": 5, "nc": 5,
        "na": 5, "on_hold": 5, "reopen_ndr": 5, "rts": 7, "rto": 7}


def _moves_back(current: str | None, new: str) -> bool:
    current = (current or "").strip().lower()
    if not current or not new or current == new:
        return False
    if current in FINAL:
        return True
    return new not in FINAL and RANK.get(new, 0) < RANK.get(current, 0)


def _apply(order: Order, *, status_id: str = "", status: str = "", location: str = "",
           remarks: str = "", rider: str = "", rider_contact: str = "") -> bool:
    """Keep what Shadowfax says; False (nothing kept) for a late status."""
    status_id = (status_id or "").strip().lower()
    if _moves_back(details(order).get("status_id"), status_id):
        log.info("shadowfax_status_kept", order_number=order.order_number,
                 kept=details(order).get("status_id"), late=status_id)
        return False
    changes = {
        "status_id": status_id or None,
        "status": STATUS_WORDS.get(status_id) or status or None,
        "location": location or None,
        "remarks": remarks or None,
        "rider": " · ".join(p for p in (rider, rider_contact) if p) or None,
    }
    _save(order, **{k: v for k, v in changes.items() if v})
    return True


def _settle(order: Order, status_id: str) -> None:
    """A shipment Shadowfax gave up on (cancelled on their side, lost,
    returned): its AWB goes to `cancelled`, as a cancel from here would, so
    Mark ready books again (either partner) under a new reference."""
    status_id = (status_id or "").strip().lower()
    info = details(order)
    if status_id not in FAILED or not info.get("awb"):
        return
    now = datetime.now(timezone.utc).isoformat()
    history = list(info.get("cancelled") or [])
    history.append({"provider": PROVIDER, "awb": info.get("awb"), "ref": info.get("sfx_ref"),
                    "at": now, "by": "Shadowfax", "status_id": status_id})
    _save(order, cancelled=history, assigned=False, awb=None, sfx_ref=None, sfx_id=None,
          courier_name=None, rider=None, eta=None, cancelled_at=now,
          error=f"Shadowfax: {STATUS_WORDS.get(status_id, status_id)}. "
                "Mark ready books a rider again.")
    log.warning("shadowfax_shipment_failed", order_number=order.order_number, status_id=status_id)


async def apply_push(session: AsyncSession, payload: dict) -> str:
    """One status push from Shadowfax. Its body is a template set per client,
    so every field is optional; the AWB (or our client order id) finds the
    order. Returns what happened, for the log. Safe to repeat."""
    from app.services import orders as order_service

    def field(*names) -> str:
        for name in names:
            value = payload.get(name)
            if value not in (None, ""):
                return str(value).strip()
        return ""

    awb, ref = field("awb_number", "awb"), field("client_order_id", "order_id")
    order = await order_service.get_by_number(session, order_number_of(ref)) if ref else None
    if order is None or not owns(order) or (awb and details(order).get("awb") != awb):
        return NO_BOOKING
    current = _apply(order, status_id=field("status_id"), status=field("status"),
                     location=field("current_location", "location"), remarks=field("remarks"),
                     rider=field("rider_name"), rider_contact=field("rider_contact"))
    _save(order, **{k: v for k, v in {"rider_name": field("rider_name"),
                                      "rider_phone": field("rider_contact")}.items() if v})
    if current:
        _settle(order, field("status_id"))
    _save(order, pushed_at=datetime.now(timezone.utc).isoformat())
    await session.flush()
    if current and field("status_id").lower() == "delivered":
        from app.services import order_updates
        await order_updates.courier_delivered(session, order, PROVIDER)
    log.info("shadowfax_push_applied", order_number=order.order_number,
             status_id=field("status_id"))
    return "updated"
