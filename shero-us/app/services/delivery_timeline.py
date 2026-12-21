"""One delivery timeline per order for the Orders page (owner, 18 Dec 2026:
"Delivered date and delivery timeline also not properly implemented also
delivery slot only is there its confusing we need to properly streamline").

The slot the customer booked, where the order stands against it (delivered
on time or late, due, overdue), and every step from order to door with the
time it happened. Times stay UTC here; the page shows them in the business's
own zone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from app.db.models.enums import OrderStage, PaymentStatus

# A delivery up to this long after the slot ends still counts as on time.
GRACE = timedelta(minutes=10)

# How far along each stage is (later stages mean the earlier steps were done,
# even when the team skipped a button and no time was stored).
_REACHED = {
    OrderStage.PENDING_PAYMENT: 0,
    OrderStage.PAID_SLOT_BOOKED: 1,
    OrderStage.SENT_TO_KITCHEN: 2,
    OrderStage.OUT_FOR_DELIVERY: 4,
    OrderStage.DELIVERED: 5,
}


@dataclass
class Step:
    label: str
    at: datetime | None          # None: not reached, or reached with no time stored
    done: bool
    current: bool = False        # the step the order is at now


@dataclass
class Timeline:
    status: str                  # delivered | cancelled | overdue | due | unpaid | unscheduled
    headline: str                # "Delivered", "Overdue", "Due", ...
    note: str                    # "on time", "35 min late", "in 2 h", "slot ended 1 h ago"
    tone: str                    # good | warn | bad | muted
    slot_label: str | None
    slot_starts_at: datetime | None
    slot_ends_at: datetime | None
    delivered_at: datetime | None
    steps: list[Step] = field(default_factory=list)


def _aware(when: datetime | None) -> datetime | None:
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def span(delta: timedelta) -> str:
    """A short, rounded length of time: "8 min", "2 h", "1 h 20 min", "3 days"."""
    minutes = max(0, round(delta.total_seconds() / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h" + (f" {rest} min" if rest and hours < 3 else "")
    days = round(minutes / 1440)
    return f"{days} day" + ("s" if days != 1 else "")


def _stage(order) -> OrderStage | None:
    try:
        return OrderStage(order.stage)
    except ValueError:
        return None


def build(order, now: datetime | None = None) -> Timeline:
    now = _aware(now) or datetime.now(timezone.utc)
    stage = _stage(order)
    starts, ends = _aware(order.slot_starts_at), _aware(order.slot_ends_at)
    ends = ends or starts
    delivered = _aware(order.delivered_at)
    cancelled = stage in (OrderStage.CANCELLED, OrderStage.REFUNDED)
    paid = order.payment_status in (PaymentStatus.PAID, PaymentStatus.REFUNDED) or order.paid_at is not None
    reached = _REACHED.get(stage, 0) if stage else 0
    if delivered:
        reached = 5

    times = [("Ordered", order.created_at), ("Paid", order.paid_at),
             ("Sent to kitchen", order.sent_to_kitchen_at), ("Ready", order.ready_at),
             ("Out for delivery", order.out_for_delivery_at), ("Delivered", delivered)]
    steps = []
    for i, (label, at) in enumerate(times):
        at = _aware(at)
        # A later stage means this step was passed, time stored or not.
        steps.append(Step(label, at, at is not None or i <= reached))
    if cancelled:
        # Keep what happened, then the cancellation; the rest never will.
        steps = [s for s in steps if s.at is not None or s.label == "Ordered"]
        steps.append(Step("Refunded" if stage == OrderStage.REFUNDED else "Cancelled",
                          _aware(order.cancelled_at), True))
    else:
        pending = [s for s in steps if not s.done]
        if pending:
            pending[0].current = True

    base = dict(slot_label=order.slot_label, slot_starts_at=starts, slot_ends_at=ends,
                delivered_at=delivered, steps=steps)
    if cancelled:
        return Timeline("cancelled", "Refunded" if stage == OrderStage.REFUNDED else "Cancelled",
                        "not delivered", "muted", **base)
    if delivered or stage == OrderStage.DELIVERED:
        if delivered is None:
            return Timeline("delivered", "Delivered", "time not recorded", "good", **base)
        if ends and delivered > ends + GRACE:
            return Timeline("delivered", "Delivered", f"{span(delivered - ends)} after the slot", "warn", **base)
        if starts and delivered < starts - timedelta(hours=2):
            return Timeline("delivered", "Delivered", "marked before the slot", "warn", **base)
        return Timeline("delivered", "Delivered", "in the slot" if starts else "", "good", **base)
    if not paid:
        return Timeline("unpaid", "Not paid yet", "no delivery until paid", "muted", **base)
    if not starts:
        return Timeline("unscheduled", "No slot", "paid, no delivery slot booked", "bad", **base)
    if ends and now > ends + GRACE:
        return Timeline("overdue", "Overdue", f"slot ended {span(now - ends)} ago", "bad", **base)
    if now >= starts:
        return Timeline("due", "Due now", "in its slot", "warn", **base)
    return Timeline("due", "Upcoming", f"in {span(starts - now)}", "default", **base)
