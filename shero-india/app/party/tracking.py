"""Track rider for a party order (Party Orders -> an order -> Track rider).

The same page as SMO's Orders (smo.shero.us, services/rider_tracking.py), for
the rider a party order has: Shiprocket (app/party/delivery.py) or Shadowfax
(app/party/shadowfax.py). It asks that partner when it opens and every
POLL_SECONDS while it stays open, until the order is delivered or the booking
is gone. Asking is what Check now does: it keeps the answer on the order and,
as the party_delivery job would, tells the customer when the food is picked up
or delivered. Nothing is booked, cancelled or charged by it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Outlet, PartyOrder
from app.party import delivery
from app.party import shadowfax as party_shadowfax
from app.party.config import PartyConfig

POLL_SECONDS = 30
FRESH_SECONDS = 20
STEPS = ("Booked", "Rider assigned", "Picked up", "On the way", "Delivered")
BOOKED, ASSIGNED, PICKED_UP, ON_THE_WAY, DELIVERED = range(5)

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


def info(order: PartyOrder) -> dict:
    return dict(order.courier or {})


def partner(order: PartyOrder) -> str:
    return "shadowfax" if info(order).get("provider") == "shadowfax" else "shiprocket"


def partner_name(order: PartyOrder) -> str:
    return "Shadowfax" if partner(order) == "shadowfax" else "Shiprocket"


def delivered(order: PartyOrder) -> bool:
    return order.fulfilment == "delivered" or order.delivered_at is not None


def step(order: PartyOrder) -> int:
    """How far the delivery has got (an index into STEPS); -1: no rider booked."""
    data = info(order)
    if delivered(order):
        return DELIVERED
    if not data.get("assigned"):
        return -1
    words = " ".join(str(data.get(k) or "") for k in ("status", "status_id")).upper()
    words += " " + " ".join(str(e.get("status") or "") for e in (data.get("events") or [])[:3]
                            if isinstance(e, dict)).upper()
    found = BOOKED
    for index, keys in _WORDS:
        if any(k in words for k in keys):
            if index == DELIVERED and any(n in words for n in _NOT_DELIVERED):
                continue
            found = index
            break
    # "Out for delivery" told to the customer (by hand, or when the partner said
    # picked up): on the way, unless the partner's own words say picked up.
    if found < PICKED_UP and order.fulfilment == "dispatched":
        found = ON_THE_WAY
    if found < ASSIGNED and (data.get("awb") or data.get("rider") or data.get("rider_name")):
        found = ASSIGNED
    if found < PICKED_UP and data.get("picked_up_at"):
        found = PICKED_UP
    return found


def finished(order: PartyOrder) -> bool:
    return delivered(order) or not info(order).get("assigned")


def _aware(value) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except ValueError:
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def stale(order: PartyOrder, now: datetime | None = None) -> bool:
    checked = _aware(info(order).get("checked_at"))
    now = now or datetime.now(timezone.utc)
    return checked is None or now - checked >= timedelta(seconds=FRESH_SECONDS)


async def refresh(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, *,
                  force: bool = False) -> str | None:
    """Ask the partner now (unless asked a moment ago, or nothing is left to
    watch). Returns a problem to show, or None."""
    if finished(order) or (not force and not stale(order)):
        return None
    if partner(order) == "shadowfax":
        try:
            await party_shadowfax.check(session, order)
        except ValueError as exc:
            return str(exc)
        return None
    result = await delivery.check(session, order, cfg)
    return None if result.ok else result.message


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
    text = str(text or "").strip()
    return (text.capitalize() if text.isupper() else text) or None


def _tz(outlet: Outlet | None, cfg: PartyConfig | None):
    for name in ((outlet.timezone if outlet else None), getattr(cfg, "timezone", None),
                 "Asia/Kolkata"):
        try:
            return ZoneInfo(name) if name else None
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return timezone.utc


def can_cancel(order: PartyOrder) -> bool:
    if partner(order) == "shadowfax":
        return bool(info(order).get("assigned") and info(order).get("awb")) and not delivered(order)
    return delivery.can_cancel(order)


def view(order: PartyOrder, outlet: Outlet | None, cfg: PartyConfig | None = None,
         now: datetime | None = None) -> dict:
    """Everything the Track rider page shows, from what is kept on the order."""
    data = info(order)
    now = now or datetime.now(timezone.utc)
    tz = _tz(outlet, cfg)
    kitchen = _point(outlet.latitude, outlet.longitude) if outlet else None
    drop = _point(order.latitude, order.longitude)
    rider_at = _point(data.get("rider_lat"), data.get("rider_lng"))
    sr = partner(order) == "shiprocket"
    directions = None
    if kitchen and drop:
        directions = "https://www.google.com/maps/dir/?" + urlencode(
            {"api": "1", "origin": f"{kitchen[0]},{kitchen[1]}",
             "destination": f"{drop[0]},{drop[1]}", "travelmode": "driving"})
    checked = _aware(data.get("checked_at"))
    events = [e for e in (data.get("events") or []) if isinstance(e, dict)]
    last_cancel = (data.get("cancelled") or [None])[-1] if not data.get("assigned") else None
    current = step(order)
    return {
        "partner": partner(order),
        "partner_name": partner_name(order),
        "booked": bool(data.get("assigned")),
        "status": (_words(data.get("status")) or ("Delivered" if delivered(order) else None)
                   or ("Booked" if data.get("assigned") else "No rider booked")),
        "step": current,
        "steps": STEPS,
        "finished": finished(order),
        "delivered": current == DELIVERED,
        "courier_name": data.get("courier_name"),
        "awb": data.get("awb"),
        "fee": data.get("fee"),
        "eta": _local(data.get("eta"), tz),
        "rider_name": data.get("rider_name") or (data.get("rider") if not data.get("rider_phone")
                                                 else None),
        "rider_phone": data.get("rider_phone"),
        "rider_call": _phone_link(data.get("rider_phone")),
        "rider_line": data.get("rider"),
        "location": data.get("location"),
        "remarks": data.get("remarks"),
        "error": data.get("error"),
        "check_error": data.get("check_error"),
        "booked_at": _local(data.get("booked_at"), tz),
        "checked_at": _local(checked, tz) if checked else None,
        "checked_ago": int((now - checked).total_seconds()) if checked else None,
        "events": [{**e, "status": _words(e.get("status")), "when": _local(e.get("at"), tz)}
                   for e in events],
        "tracking_url": data.get("tracking_url"),
        "dashboard_url": (f"https://app.shiprocket.in/seller/orders/details/{data['order_id']}"
                          if sr and data.get("order_id") else None),
        "directions_url": directions,
        "map_url": map_embed([p for p in (kitchen, drop, rider_at) if p], rider_at or drop),
        "rider_on_map": bool(rider_at),
        "rider_map_url": (f"https://www.google.com/maps?q={rider_at[0]},{rider_at[1]}"
                          if rider_at else None),
        "kitchen": {"name": (outlet.name if outlet else None) or order.outlet_name,
                    "address": outlet.full_address if outlet else None,
                    "phone": (outlet.kitchen_whatsapp or outlet.phone) if outlet else None},
        "drop": {"name": order.customer_name or order.profile_name,
                 "address": order.address, "postal_code": order.postal_code,
                 "instructions": order.special_instructions},
        "cancelled": last_cancel if isinstance(last_cancel, dict) else None,
        "can_cancel": can_cancel(order),
        "poll_seconds": POLL_SECONDS,
    }
