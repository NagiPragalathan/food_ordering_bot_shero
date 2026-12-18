"""The Orders page's delivery timeline (owner, 18 Dec 2026: "delivery slot only
is there its confusing we need to properly streamline")."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.services import delivery_timeline as dt

UTC = timezone.utc
SLOT = datetime(2026, 12, 18, 23, 0, tzinfo=UTC)          # 18:00-20:00 US Eastern


def order(**kw):
    base = dict(stage="Paid & Slot Booked", payment_status="paid", slot_label="Thu 18 Dec, 6-8 PM",
                slot_starts_at=SLOT, slot_ends_at=SLOT + timedelta(hours=2),
                created_at=SLOT - timedelta(hours=20), paid_at=SLOT - timedelta(hours=19),
                sent_to_kitchen_at=None, ready_at=None, out_for_delivery_at=None,
                delivered_at=None, cancelled_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def labels(tl):
    return [(s.label, s.done, s.current) for s in tl.steps]


def test_a_paid_order_before_its_slot_is_upcoming_and_waits_for_the_kitchen():
    tl = dt.build(order(), now=SLOT - timedelta(hours=3))
    assert (tl.status, tl.headline, tl.note) == ("due", "Upcoming", "in 3 h")
    assert labels(tl)[:3] == [("Ordered", True, False), ("Paid", True, False), ("Sent to kitchen", False, True)]


def test_in_the_slot_it_is_due_now_and_after_it_overdue():
    o = order(stage="Out for Delivery", sent_to_kitchen_at=SLOT - timedelta(hours=2),
              out_for_delivery_at=SLOT + timedelta(minutes=20))
    assert dt.build(o, now=SLOT + timedelta(hours=1)).headline == "Due now"
    late = dt.build(o, now=SLOT + timedelta(hours=3))
    assert (late.status, late.note, late.tone) == ("overdue", "slot ended 1 h ago", "bad")
    # Out for delivery means it was ready, though no Ready time was stored.
    ready = next(s for s in late.steps if s.label == "Ready")
    assert ready.done and ready.at is None
    assert next(s for s in late.steps if s.current).label == "Delivered"


def test_delivered_in_the_slot_or_late_says_which():
    on_time = dt.build(order(stage="Delivered", delivered_at=SLOT + timedelta(minutes=90)))
    assert (on_time.headline, on_time.note, on_time.tone) == ("Delivered", "in the slot", "good")
    assert on_time.delivered_at == SLOT + timedelta(minutes=90)
    late = dt.build(order(stage="Delivered", delivered_at=SLOT + timedelta(hours=2, minutes=40)))
    assert (late.note, late.tone) == ("40 min after the slot", "warn")
    # Pressed days later (the team catching up): still late, never "on time".
    days = dt.build(order(stage="Delivered", delivered_at=SLOT + timedelta(days=3)))
    assert days.note == "3 days after the slot"
    assert not any(s.current for s in days.steps) and all(s.done for s in days.steps)


def test_delivered_by_hand_without_a_time_says_so():
    tl = dt.build(order(stage="Delivered"))
    assert (tl.headline, tl.note) == ("Delivered", "time not recorded")


def test_cancelled_keeps_what_happened_then_the_cancellation():
    tl = dt.build(order(stage="Cancelled", cancelled_at=SLOT - timedelta(hours=5)))
    assert tl.status == "cancelled" and [s.label for s in tl.steps] == ["Ordered", "Paid", "Cancelled"]
    assert dt.build(order(stage="Refunded")).headline == "Refunded"


def test_unpaid_and_slotless_orders():
    unpaid = dt.build(order(stage="Pending Payment", payment_status="link_sent", paid_at=None))
    assert unpaid.status == "unpaid" and labels(unpaid)[1] == ("Paid", False, True)
    slotless = dt.build(order(slot_starts_at=None, slot_ends_at=None, slot_label=None))
    assert (slotless.status, slotless.tone) == ("unscheduled", "bad")


def test_naive_times_are_read_as_utc():
    naive = SLOT.replace(tzinfo=None)
    tl = dt.build(order(slot_starts_at=naive, slot_ends_at=naive + timedelta(hours=2)),
                  now=SLOT + timedelta(hours=5))
    assert tl.note == "slot ended 3 h ago"
