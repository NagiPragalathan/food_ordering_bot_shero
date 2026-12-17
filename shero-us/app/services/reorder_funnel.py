"""The reorder funnel: how far customers who have already paid get with
their next order (owner, 17 Dec 2026: "funnel stage for the reordering
customer"). The drop-off funnel stays the first order's.

A paid customer stays Converted on every screen (services/funnel.py), but
the bot still walks them through each new order and stamps each step it
enters, with the time it last entered it. So, for the dates:

- a reorder step is reached when its stamp, or a later step's stamp, falls
  after the customer's first real paid order and inside the dates (a later
  step means they went through the earlier ones, as the drop-off funnel
  counts);
- Reordered: a real paid order in the dates that is not the customer's first
  (it went through every step);
- Came back: reached any reorder step.

Stamps keep only the latest entry of each step, so a customer who tried to
reorder twice and stopped at different steps counts at their latest try.
Real paid orders only (test payments and orders marked test are left out).
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from app.db.models import Customer, LeadStage, Order
from app.services import metrics
from app.sft import periods

STEPS = [
    LeadStage.CUISINE_SELECTED,
    LeadStage.CART_CREATED,
    LeadStage.OUTLET_SELECTED,
    LeadStage.SLOT_SELECTED,
    LeadStage.PAYMENT_LINK_SENT,
]
REORDERED = "Paid again (reordered)"
CAME_BACK = "Came back to order again"
LABELS = {str(LeadStage.CUISINE_SELECTED): "Chose a cuisine", str(LeadStage.CART_CREATED): "Built a new cart",
          str(LeadStage.OUTLET_SELECTED): "Picked a kitchen", str(LeadStage.SLOT_SELECTED): "Picked a delivery slot",
          str(LeadStage.PAYMENT_LINK_SENT): "Got a payment link"}
# What each step means, shown when the team points at it (owner, 17 Dec
# 2026: "Came back" was not clear).
MEANINGS = [
    "Customers who had already paid for an order before, and started a new one in these dates "
    "(chose a cuisine, built a cart or paid again).",
    "Of them, those who added dishes to a new cart.",
    "Those who went on to pick a kitchen for the new order.",
    "Those who picked a delivery slot.",
    "Those who were sent a payment link for the new order.",
    "Those who paid for the new order: a second (or later) real paid order in these dates.",
]


def _when(raw) -> datetime | None:
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def furthest(stamps: dict | None, first_paid: datetime, paid_after: list[datetime],
             rng: periods.Range) -> int:
    """How far one customer got with a reorder in the dates: -1 not at all,
    0..len(STEPS)-1 a step, len(STEPS) reordered."""
    if any(rng.has(p) for p in paid_after):
        return len(STEPS)
    best = -1
    for i, step in enumerate(STEPS):
        at = _when((stamps or {}).get(str(step)))
        if at is not None and at > first_paid and rng.has(at):
            best = i
    return best


async def counts(session, rng: periods.Range) -> list[dict]:
    """The reorder funnel's rows for the dates: Came back, each step, Reordered;
    each with its count, % of those who came back and a bar width."""
    found = (await session.execute(
        select(Customer, Order.paid_at)
        .join(Order, Order.customer_id == Customer.id)
        .where(*metrics.real_paid()).order_by(Order.paid_at))).all()
    people: dict = {}
    for c, paid_at in found:
        at = _utc(paid_at)
        if at is None:
            continue
        person = people.setdefault(c.id, {"customer": c, "paid": []})
        person["paid"].append(at)
    steps = len(STEPS) + 1
    reached: list[list[dict]] = [[] for _ in range(steps)]
    for person in people.values():
        paid = sorted(person["paid"])
        c = person["customer"]
        far = furthest(c.stage_timestamps, paid[0], paid[1:], rng)
        if far < 0:
            continue
        who = {"id": str(c.id), "name": c.shown_name or "No name",
               "phone": (c.whatsapp_number or "")[-4:], "stopped": far}
        for i in range(far + 1):
            reached[i].append(who)
    came_back = len(reached[0])
    # The first step is everyone who came back (a later step means they passed it).
    names = [CAME_BACK] + [LABELS[str(s)] for s in STEPS[1:]] + [REORDERED]
    rows = []
    for i, (name, who) in enumerate(zip(names, reached)):
        rows.append({
            "stage": name, "step": i, "count": len(who), "meaning": MEANINGS[i],
            # The actual customers: those who stopped at this step first.
            "people": sorted(who, key=lambda p: (p["stopped"] != i, p["name"].lower())),
            "stopped_here": sum(1 for p in who if p["stopped"] == i),
            "last": i == steps - 1,
            "percent": round(100 * len(who) / came_back) if came_back else None,
            "bar": (100 * len(who) / came_back) if came_back else 0,
        })
    return rows
