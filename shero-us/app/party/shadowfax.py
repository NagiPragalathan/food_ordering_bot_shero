"""Ready for Shadowfax: the second rider partner for a confirmed party order,
beside Shiprocket (app/party/delivery.py).

On a paid party order the team presses Ready for Shadowfax when the food is
packed. Shadowfax gets a forward marketplace order - picked up from the order's
kitchen, dropped at the event's address and map pin, prepaid - and answers with
its AWB. The booking is kept on the order's `courier` with provider
"shadowfax" and `assigned`, the same field and flag Shiprocket's booking uses,
so an order booked with one partner is never booked with the other. While a
Shiprocket order is still open on it, Shadowfax refuses: cancel that first.

Status pushes (api/routes/webhooks_shadowfax.py) and Check rider update the
status and rider, and tell the customer as Shiprocket's follow-up does:
picked up -> Out for delivery, delivered -> Delivered. Shiprocket's
follow-up job skips Shadowfax bookings. Cancel booking cancels it on
Shadowfax (it cannot be reopened); the next press books as `<number>-R2`.

Without DST_SHADOWFAX_TOKEN there is no button.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Outlet, PartyOrder
from app.integrations.shadowfax import client as shadowfax
from app.integrations.shadowfax.client import ShadowfaxError
from app.party import config, flow, orders, rules

log = get_logger(__name__)

STATES = {
    "AP": "Andhra Pradesh", "KA": "Karnataka", "KL": "Kerala", "TN": "Tamil Nadu",
    "TS": "Telangana", "TG": "Telangana", "MH": "Maharashtra", "DL": "Delhi",
    "PY": "Puducherry",
}
STATUS_WORDS = {
    "new": "Booked", "assigned_for_seller_pickup": "Rider assigned for pickup",
    "picked": "Picked up", "recd_at_fwd_hub": "At the hub",
    "assigned_for_delivery": "Rider assigned for delivery", "ofd": "Out for delivery",
    "delivered": "Delivered", "cid": "Customer asked to deliver later",
    "nc": "Customer not reachable", "na": "Delivery not attempted", "on_hold": "On hold",
    "reopen_ndr": "Delivery to retry", "rts": "Returning to the kitchen",
    "rts_d": "Returned to the kitchen", "rto": "Returning", "rto_d": "Returned", "lost": "Lost",
    "cancelled": "Cancelled",
}
# How far along each status is: a push that arrives late never moves a
# booking back, and a final one stays (Shadowfax does not promise the order).
RANK = {"new": 0, "seller_initiated": 0, "assigned_for_seller_pickup": 1, "picked": 2,
        "recd_at_fwd_hub": 3, "assigned_for_delivery": 4, "ofd": 5, "cid": 5, "nc": 5,
        "na": 5, "on_hold": 5, "reopen_ndr": 5, "rts": 7, "rto": 7}
ENDED = {"delivered", "rts_d", "rto_d", "lost", "cancelled", "cancelled_by_client"}


def moves_back(current, new: str) -> bool:
    current = (current or "").strip().lower()
    if not current or not new or current == new:
        return False
    if current in ENDED:
        return True
    return new not in ENDED and RANK.get(new, 0) < RANK.get(current, 0)


def enabled() -> bool:
    """Shadowfax is an Indian courier: never for SMO US."""
    return (settings.country_code or "").upper() == "IN" and shadowfax.configured()


def details(order: PartyOrder) -> dict:
    return dict(order.courier or {})


PROVIDER = "shadowfax"
# Shadowfax status ids -> the customer's update (content.FULFILMENT).
DISPATCHED = {"picked", "recd_at_fwd_hub", "assigned_for_delivery", "ofd"}
FAILED = {"cancelled", "cancelled_by_client", "lost", "rto", "rto_d", "rts", "rts_d"}


def booked(order: PartyOrder) -> bool:
    """A rider is booked with either partner (the shared flag)."""
    return bool(details(order).get("assigned"))


def owns(order: PartyOrder) -> bool:
    """The order's courier record is Shadowfax's (booked, failed or cancelled)."""
    return details(order).get("provider") == PROVIDER


def shiprocket_open(order: PartyOrder) -> bool:
    """A Shiprocket order exists on it that has not been cancelled."""
    return not owns(order) and bool(details(order).get("order_id"))


def can_book(order: PartyOrder) -> bool:
    return (enabled() and order.is_paid and order.closed_at is None and not booked(order)
            and not shiprocket_open(order) and order.fulfilment != "delivered")


def ref(order: PartyOrder) -> str:
    tries = len([c for c in details(order).get("cancelled") or []
                 if c.get("provider") == PROVIDER])
    return order.number if not tries else f"{order.number}-R{tries + 1}"


def number_of(client_order_id: str) -> str:
    return re.sub(r"-R\d+$", "", (client_order_id or "").strip(), flags=re.I).upper()


def _save(order: PartyOrder, **changes) -> None:
    data = details(order)
    data.update(changes)
    order.courier = data


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _money(value) -> float:
    return float(Decimal(str(value or 0)).quantize(Decimal("0.01")))


def _pincode(value):
    digits = _digits(value)
    return int(digits) if len(digits) == 6 else str(value or "")


def _state(value) -> str:
    state = (value or "").strip()
    return STATES.get(state.upper(), state)


def payload(order: PartyOrder, outlet: Outlet) -> dict:
    """The party order as Shadowfax's Create Order (forward, v3) takes it."""
    reference = ref(order)
    kitchen = {
        "name": (outlet.name or "Shero kitchen")[:60],
        "contact": _digits(outlet.kitchen_whatsapp or outlet.phone)[-10:],
        "address_line_1": ", ".join(p for p in (outlet.address_line1, outlet.address_line2) if p)[:250],
        "city": (outlet.city or "")[:50],
        "state": _state(outlet.state),
        "pincode": _pincode(outlet.postal_code),
    }
    if outlet.latitude is not None and outlet.longitude is not None:
        kitchen |= {"latitude": float(outlet.latitude), "longitude": float(outlet.longitude)}
    drop = {
        "name": (order.customer_name or order.profile_name or "Customer")[:60],
        "contact": _digits(order.whatsapp_number)[-10:],
        "address_line_1": (order.address or "")[:250],
        "city": (outlet.city or "")[:50],
        "state": _state(outlet.state),
        "pincode": _pincode(order.postal_code),
    }
    if order.latitude is not None and order.longitude is not None:
        drop |= {"latitude": float(order.latitude), "longitude": float(order.longitude)}
    items = [{"sku_name": f"{line['name']} x {line['quantity']}"[:200],
              "sku_id": line["retailer_id"][:50], "price": _money(line["line_total"]),
              "category": "Food", "invoice_no": reference} for line in rules.lines(order)]
    if not items:
        items = [{"sku_name": f"Party order {order.number}", "sku_id": order.number,
                  "price": _money(order.total), "category": "Food", "invoice_no": reference}]
    return {
        "order_type": settings.shadowfax_order_type,
        "order_details": {"client_order_id": reference, "product_value": _money(order.total),
                          "payment_mode": "prepaid", "cod_amount": 0, "order_service": "Regular"},
        "customer_details": drop,
        "pickup_details": {"pickup_type": "seller", **kitchen},
        "return_details": {"return_type": "seller", **kitchen},
        "product_details": items,
    }


async def book(session: AsyncSession, order: PartyOrder, *, by: str) -> str:
    """Book Shadowfax. Raises ValueError with what to tell the team."""
    if not enabled():
        raise ValueError("Shadowfax is not connected (DST_SHADOWFAX_TOKEN).")
    if not order.is_paid:
        raise ValueError("Only a confirmed (paid) order can go to Shadowfax.")
    if booked(order):
        if owns(order):
            return f"Already booked on Shadowfax (AWB {details(order).get('awb')})."
        raise ValueError("A Shiprocket rider is already booked for this order.")
    if shiprocket_open(order):
        raise ValueError("This order still has a Shiprocket order: cancel it first.")
    if not can_book(order):
        raise ValueError("This order cannot be sent to Shadowfax now.")
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    if outlet is None:
        raise ValueError("This order has no kitchen to collect it from.")
    if not _digits(outlet.kitchen_whatsapp or outlet.phone):
        raise ValueError(f"{outlet.name} has no phone number for the rider (Kitchens page).")
    if not order.address or not order.postal_code:
        raise ValueError("This order has no delivery address and PIN code yet.")
    at = datetime.now(timezone.utc).isoformat()
    try:
        created = await shadowfax.create_order(payload(order, outlet))
    except ShadowfaxError as exc:
        _save(order, provider=PROVIDER, error=exc.message[:300], failed_at=at)
        await orders.event(session, order, "team", f"Shadowfax refused ({by}): {exc.message[:200]}")
        await session.flush()
        log.error("party_shadowfax_failed", number=order.number, error=exc.message)
        raise ValueError(f"Shadowfax could not book it: {exc.message}") from exc
    awb = str(created["awb_number"])
    status_id = str(created.get("status") or "new")
    _save(order, provider=PROVIDER, assigned=True, awb=awb, ref=ref(order), status_id=status_id,
          status=STATUS_WORDS.get(status_id, "Booked"), eta=created.get("promised_delivery_date"),
          courier_name="Shadowfax" + (" (staging)" if shadowfax.staging() else ""),
          booked_at=at, booked_by=by, error=None, staging=shadowfax.staging(),
          order_id=None, shipment_id=None, tracking_url=None, fee=None, rider=None)
    await orders.event(session, order, "team", f"Ready for Shadowfax: AWB {awb} (by {by})")
    await session.flush()
    log.info("party_shadowfax_booked", number=order.number, awb=awb)
    return f"Booked on Shadowfax: AWB {awb}." + (
        " Staging: no real rider comes." if shadowfax.staging() else "")


async def cancel(session: AsyncSession, order: PartyOrder, *, by: str) -> str:
    info = details(order)
    if not (owns(order) and info.get("awb")):
        raise ValueError("There is no Shadowfax booking to cancel.")
    try:
        await shadowfax.cancel_order(info["awb"])
    except ShadowfaxError as exc:
        raise ValueError(f"Shadowfax could not cancel it: {exc.message}") from exc
    at = datetime.now(timezone.utc).isoformat()
    history = list(info.get("cancelled") or []) + [{"provider": PROVIDER, "awb": info["awb"],
                                                    "ref": info.get("ref"), "at": at}]
    _save(order, cancelled=history, assigned=False, awb=None, ref=None, status_id="cancelled",
          status="Cancelled on Shadowfax", rider=None, location=None, eta=None, error=None)
    await orders.event(session, order, "team", f"Shadowfax booking {history[-1]['awb']} "
                                               f"cancelled (by {by})")
    await session.flush()
    return "The Shadowfax booking is cancelled. Ready for Shadowfax books again."


async def check(session: AsyncSession, order: PartyOrder) -> str:
    info = details(order)
    if not (owns(order) and info.get("awb")):
        raise ValueError("There is no Shadowfax booking yet.")
    try:
        found = shadowfax.tracking(await shadowfax.track(info["awb"]))
    except ShadowfaxError as exc:
        raise ValueError(f"Could not reach Shadowfax: {exc.message}") from exc
    current = _apply(order, status_id=found["status_id"], status=found["status"],
                     location=found["location"], rider=found["rider"],
                     contact=found["rider_contact"])
    _save(order, checked_at=datetime.now(timezone.utc).isoformat(),
          **{k: v for k, v in {"events": found["events"], "tracking_url": found["tracking_url"],
                               "rider_name": found["rider"],
                               "rider_phone": found["rider_contact"]}.items() if v})
    if current:
        await _follow(session, order, found["status_id"])
    await session.flush()
    return f"Shadowfax: {details(order).get('status') or 'no update yet'}" + (
        f" · {found['location']}" if found["location"] else "")


def _apply(order: PartyOrder, *, status_id="", status="", location="", rider="",
           contact="") -> bool:
    """Keep what Shadowfax says; False (nothing kept) for a late status."""
    status_id = (status_id or "").strip().lower()
    if moves_back(details(order).get("status_id"), status_id):
        log.info("party_shadowfax_status_kept", number=order.number, late=status_id)
        return False
    changes = {"status_id": status_id or None,
               "status": STATUS_WORDS.get(status_id) or status or None,
               "location": location or None,
               "rider": " · ".join(p for p in (rider, contact) if p) or None}
    _save(order, **{k: v for k, v in changes.items() if v})
    return True


async def apply_push(session: AsyncSession, push: dict) -> str:
    """One status push for a party order (its client order id starts PO-)."""
    def field(*names) -> str:
        for name in names:
            value = push.get(name)
            if value not in (None, ""):
                return str(value).strip()
        return ""

    awb = field("awb_number", "awb")
    order = await orders.by_number(session, number_of(field("client_order_id", "order_id")))
    if (order is None or not owns(order) or not details(order).get("awb")
            or (awb and details(order)["awb"] != awb)):
        return "no matching booking"
    current = _apply(order, status_id=field("status_id"), status=field("status"),
                     location=field("current_location", "location"), rider=field("rider_name"),
                     contact=field("rider_contact"))
    _save(order, **{k: v for k, v in {"rider_name": field("rider_name"),
                                      "rider_phone": field("rider_contact")}.items() if v})
    _save(order, pushed_at=datetime.now(timezone.utc).isoformat())
    if current:
        await _follow(session, order, field("status_id"))
    await session.flush()
    return "updated"


async def _follow(session: AsyncSession, order: PartyOrder, status_id: str) -> None:
    """Tell the customer as Shiprocket's follow-up does (app/party/delivery.py):
    picked up -> Out for delivery, delivered -> Delivered. A shipment Shadowfax
    gave up on frees the order to be booked again. Safe to repeat."""
    status_id = (status_id or "").strip().lower()
    if status_id == "delivered" and order.fulfilment != "delivered":
        await flow.fulfilment(session, order, await config.load(session), "delivered",
                              by="Shadowfax")
    elif status_id in DISPATCHED and order.fulfilment not in ("dispatched", "delivered"):
        await flow.fulfilment(session, order, await config.load(session), "dispatched",
                              by="Shadowfax")
    elif status_id in FAILED and details(order).get("awb"):
        # Its AWB goes to `cancelled`, as a cancel from here would, so the
        # next booking takes a new reference (a client order id is used once).
        info = details(order)
        at = datetime.now(timezone.utc).isoformat()
        history = list(info.get("cancelled") or []) + [
            {"provider": PROVIDER, "awb": info["awb"], "ref": info.get("ref"), "at": at,
             "by": "Shadowfax", "status_id": status_id}]
        _save(order, cancelled=history, assigned=False, awb=None, ref=None, rider=None, eta=None,
              error=f"Shadowfax: {STATUS_WORDS.get(status_id, status_id)}"
                    ". Book a rider again, or deliver it yourselves")
        await orders.event(session, order, "team",
                           f"Shadowfax stopped the shipment {info['awb']} ({status_id})")


def is_party(client_order_id: str) -> bool:
    return (client_order_id or "").strip().upper().startswith("PO-")
