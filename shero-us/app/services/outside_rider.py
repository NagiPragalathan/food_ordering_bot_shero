"""A rider the team booked outside the bot (owner, 19 Dec 2026: "as it is not
working i need a button to switch on and off ... And we will be able to book
manually"): by phone or a courier's own app, or one of their own riders.

The order keeps who is bringing it (name and phone) in order.courier, with
`outside` set and `assigned` left unset: Shiprocket's and Shadowfax's own
code (tracking every 5 minutes, Cancel booking) reads `assigned` and
`order_id`, so it leaves this booking alone. Out for delivery and Delivered
are then the team's buttons, as for any order without a rider partner.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.db.models import Order, OrderStage, PaymentStatus
from app.services import order_edit
from app.services.shiprocket_booking import READY_STAGES, Result, booked, details

PROVIDER = "outside"


def booked_outside(order: Order) -> bool:
    return bool(details(order).get("outside"))


def _clean(text, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def book(order: Order, name: str, phone: str, who: str) -> Result:
    """Record that a rider was booked outside for this order."""
    number = order.order_number
    name, phone = _clean(name, 80), _clean(phone, 20)
    if order.payment_status != PaymentStatus.PAID:
        return Result(False, f"{number} is not paid.")
    if order.stage not in {str(s) for s in READY_STAGES}:
        return Result(False, f"{number} is {order.stage}: only an order with the kitchen "
                             "can have a rider booked.")
    if booked(order):
        return Result(False, f"{number} already has a rider booked by the bot: cancel that "
                             "booking first.")
    if not name and not phone:
        return Result(False, "Give the rider's name or phone (or the courier's name).")
    info = details(order)
    order.courier = {
        # What happened before (cancelled bookings) is kept; the rest is this booking.
        **({"cancelled": info["cancelled"]} if info.get("cancelled") else {}),
        "provider": PROVIDER, "outside": True, "status": "Booked outside",
        "rider": " · ".join(x for x in (name, phone) if x),
        "rider_name": name, "rider_phone": phone,
        "booked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "booked_by": who,
    }
    order_edit.record(order, who, "Rider booked outside: " + order.courier["rider"])
    return Result(True, f"{number}: rider booked outside ({order.courier['rider']}). "
                        "Mark Out for delivery and Delivered when they happen.")


def clear(order: Order, who: str) -> Result:
    """Undo a booking made outside (a wrong order, or the rider dropped it)."""
    number = order.order_number
    if not booked_outside(order):
        return Result(False, f"{number} has no rider booked outside.")
    if order.stage == str(OrderStage.DELIVERED):
        return Result(False, f"{number} is delivered: the rider is kept on record.")
    info = details(order)
    order.courier = {"cancelled": [*(info.get("cancelled") or []),
                                   {"provider": PROVIDER, "rider": info.get("rider"),
                                    "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}]}
    order_edit.record(order, who, "Rider booked outside removed: " + (info.get("rider") or ""))
    return Result(True, f"{number}: the outside rider was removed; a rider can be booked again.")
