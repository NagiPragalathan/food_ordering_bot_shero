"""Track rider: one order's rider, live (admin Orders / Delivery queue ->
Track rider, admin/routes/orders.py).

The page asks the partner that has the booking (Shiprocket or Shadowfax) for
its tracking when it opens, then every POLL_SECONDS while it stays open, until
the order is delivered or the booking cancelled. Every answer is kept on the
order's `courier` (shiprocket_booking.check_rider / shadowfax_booking.check_rider),
so the Orders page shows the same status. Asking is read-only: nothing is
booked, cancelled or charged by it.

What it shows: where the delivery is (Booked -> Rider assigned -> Picked up ->
On the way -> Delivered), the rider with a call link, the ETA, the partner's
own events, a map of the kitchen, the drop and the rider when the partner
gives their position, and links to the partner's tracking page and dashboard.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Customer, Order, OrderStage, Outlet
from app.services import shadowfax_booking, shiprocket_booking
from app.services.slots import outlet_tz

POLL_SECONDS = 30
# A page opened twice, or two people watching, ask the partner at most this often.
FRESH_SECONDS = 20
STEPS = ("Booked", "Rider assigned", "Picked up", "On the way", "Delivered")
BOOKED, ASSIGNED, PICKED_UP, ON_THE_WAY, DELIVERED = range(5)

# Words in a partner's status, newest step first (Shiprocket Quick's riders,
# Shiprocket's courier statuses and Shadowfax's, as the pages show them).
_WORDS = (
    (DELIVERED, ("DELIVERED",)),
    (ON_THE_WAY, ("OUT FOR DELIVERY", "IN TRANSIT", "SHIPPED", "REACHED DROP", "ON THE WAY",
                  "ARRIVED AT DROP", "AT THE HUB", "RIDER ASSIGNED FOR DELIVERY")),
    (PICKED_UP, ("PICKED UP", "PICKUP DONE", "PICKED", "ORDER PICKED")),
    # ("Assigning a rider" is not one: Shiprocket is still looking.)
    (ASSIGNED, ("ASSIGNED", "OUT FOR PICKUP", "REACHED PICKUP", "ARRIVED AT PICKUP",
                "AT PICKUP")),
)
_NOT_DELIVERED = ("UNDELIVERED", "NOT DELIVERED", "RTO", "RETURN")


def partner(order: Order) -> str:
    return "shadowfax" if shadowfax_booking.owns(order) else "shiprocket"


def partner_name(order: Order) -> str:
    return "Shadowfax" if partner(order) == "shadowfax" else "Shiprocket"


def has_booking(order: Order) -> bool:
    """Something to track: a rider booked, or a booking that was cancelled
    (the page then says so and links back)."""
    info = order.courier or {}
    return bool(info.get("assigned") or info.get("shipment_id") or info.get("awb")
                or info.get("cancelled") or info.get("error"))


def step(order: Order) -> int:
    """How far the delivery has got (an index into STEPS); -1: no rider booked."""
    info = order.courier or {}
    if order.stage == str(OrderStage.DELIVERED):
        return DELIVERED
    if not info.get("assigned"):
        return -1
    words = " ".join(str(info.get(k) or "") for k in ("status", "status_id")).upper()
    words += " " + " ".join(str(e.get("status") or "") for e in (info.get("events") or [])[:3]
                            if isinstance(e, dict)).upper()
    found = BOOKED
    for index, keys in _WORDS:
        if any(k in words for k in keys):
            if index == DELIVERED and any(n in words for n in _NOT_DELIVERED):
                continue
            found = index
            break
    if found < ON_THE_WAY and order.stage == str(OrderStage.OUT_FOR_DELIVERY):
        found = ON_THE_WAY
    if found < ASSIGNED and (info.get("awb") or info.get("rider") or info.get("rider_name")):
        found = ASSIGNED
    if found < PICKED_UP and info.get("picked_up_at"):
        found = PICKED_UP
    return found


def finished(order: Order) -> bool:
    """Nothing more will change: delivered, or no booking left to watch."""
    info = order.courier or {}
    return order.stage == str(OrderStage.DELIVERED) or not info.get("assigned")


def _aware(text) -> datetime | None:
    if isinstance(text, datetime):
        value = text
    else:
        try:
            value = datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
        except ValueError:
            return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def stale(order: Order, now: datetime | None = None) -> bool:
    checked = _aware((order.courier or {}).get("checked_at"))
    now = now or datetime.now(timezone.utc)
    return checked is None or now - checked >= timedelta(seconds=FRESH_SECONDS)


async def refresh(session: AsyncSession, order: Order, *, force: bool = False):
    """Ask the partner for the rider now (unless it was asked a moment ago, or
    there is nothing left to watch). Returns the partner's Result, or None
    when it was not asked."""
    info = order.courier or {}
    if not info.get("assigned") or order.stage == str(OrderStage.DELIVERED):
        return None
    if not force and not stale(order):
        return None
    booking = shadowfax_booking if partner(order) == "shadowfax" else shiprocket_booking
    return await booking.check_rider(session, order)


# --- the page -------------------------------------------------------------------------------
def _coord(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number != 0 else None


def _point(lat, lng) -> tuple[float, float] | None:
    lat, lng = _coord(lat), _coord(lng)
    return (lat, lng) if lat is not None and lng is not None else None


def map_embed(points: list[tuple[float, float]], marker: tuple[float, float] | None) -> str | None:
    """An OpenStreetMap view around the kitchen, the drop and the rider (no key needed)."""
    if not points:
        return None
    lats, lngs = [p[0] for p in points], [p[1] for p in points]
    pad_lat = max(0.004, (max(lats) - min(lats)) * 0.25)
    pad_lng = max(0.004, (max(lngs) - min(lngs)) * 0.25)
    bbox = (min(lngs) - pad_lng, min(lats) - pad_lat, max(lngs) + pad_lng, max(lats) + pad_lat)
    query = {"bbox": ",".join(f"{v:.5f}" for v in bbox), "layer": "mapnik"}
    if marker:
        query["marker"] = f"{marker[0]:.6f},{marker[1]:.6f}"
    return "https://www.openstreetmap.org/export/embed.html?" + urlencode(query)


def _phone_link(phone: str | None) -> str | None:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit() or ch == "+")
    return f"tel:{digits}" if len(digits.lstrip("+")) >= 6 else None


def _local(value, tz) -> str | None:
    """A time as the kitchen's clock reads it. Our own times carry their zone;
    a partner's without one (Shiprocket's "2026-12-04 12:55:00") is already
    the kitchen's local time."""
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
        except ValueError:
            return str(value) if value else None
    if moment.tzinfo is not None:
        moment = moment.astimezone(tz)
    return moment.strftime("%d %b, %I:%M %p").replace(", 0", ", ")


def _words(text) -> str | None:
    """A partner's status as the page says it: "OUT FOR DELIVERY" -> "Out for delivery"."""
    text = str(text or "").strip()
    return (text.capitalize() if text.isupper() else text) or None


def view(order: Order, outlet: Outlet | None, customer: Customer | None,
         now: datetime | None = None) -> dict:
    """Everything the Track rider page shows, from what is kept on the order."""
    info = dict(order.courier or {})
    now = now or datetime.now(timezone.utc)
    tz = outlet_tz(outlet) if outlet else timezone.utc
    kitchen = _point(outlet.latitude, outlet.longitude) if outlet else None
    drop = _point(order.delivery_latitude, order.delivery_longitude)
    rider_at = _point(info.get("rider_lat"), info.get("rider_lng"))
    current = step(order)
    sr = partner(order) == "shiprocket"
    dashboard = (f"https://app.shiprocket.in/seller/orders/details/{info['order_id']}"
                 if sr and info.get("order_id") else None)
    directions = None
    if kitchen and drop:
        directions = "https://www.google.com/maps/dir/?" + urlencode(
            {"api": "1", "origin": f"{kitchen[0]},{kitchen[1]}",
             "destination": f"{drop[0]},{drop[1]}", "travelmode": "driving"})
    checked = _aware(info.get("checked_at"))
    events = [e for e in (info.get("events") or []) if isinstance(e, dict)]
    last_cancel = (info.get("cancelled") or [None])[-1] if not info.get("assigned") else None
    return {
        "partner": partner(order),
        "partner_name": partner_name(order),
        "booked": bool(info.get("assigned")),
        "status": _words(info.get("status")) or ("Booked" if info.get("assigned") else "No rider booked"),
        "step": current,
        "steps": STEPS,
        "finished": finished(order),
        "delivered": current == DELIVERED,
        "courier_name": info.get("courier_name"),
        "awb": info.get("awb"),
        "fee": info.get("fee"),
        "eta": _local(info.get("eta"), tz),
        "rider_name": info.get("rider_name") or (info.get("rider") if not info.get("rider_phone")
                                                 else None),
        "rider_phone": info.get("rider_phone"),
        "rider_call": _phone_link(info.get("rider_phone")),
        "rider_line": info.get("rider"),
        "location": info.get("location"),
        "remarks": info.get("remarks"),
        "error": info.get("error"),
        "check_error": info.get("check_error"),
        "booked_at": _local(info.get("booked_at"), tz),
        "checked_at": _local(checked, tz) if checked else None,
        "checked_ago": int((now - checked).total_seconds()) if checked else None,
        "events": [{**e, "status": _words(e.get("status")), "when": _local(e.get("at"), tz)}
                   for e in events],
        "tracking_url": info.get("tracking_url"),
        "dashboard_url": dashboard,
        "directions_url": directions,
        "map_url": map_embed([p for p in (kitchen, drop, rider_at) if p], rider_at or drop),
        "rider_on_map": bool(rider_at),
        "rider_map_url": (f"https://www.google.com/maps?q={rider_at[0]},{rider_at[1]}"
                          if rider_at else None),
        "kitchen": {"name": outlet.name if outlet else None,
                    "address": outlet.full_address if outlet else None,
                    "phone": (outlet.kitchen_whatsapp or outlet.phone) if outlet else None},
        "drop": {"name": customer.name if customer else None,
                 "address": order.delivery_address, "postal_code": order.postal_code,
                 "instructions": order.delivery_instructions},
        "cancelled": last_cancel if isinstance(last_cancel, dict) else None,
        "can_cancel": (shadowfax_booking.can_cancel(order) if partner(order) == "shadowfax"
                       else shiprocket_booking.can_cancel(order)),
        "poll_seconds": POLL_SECONDS,
        "timezone": getattr(tz, "key", "UTC"),
    }
