"""The SMO India Dashboard's KPI row: the WhatsApp bot's own orders, the way
the SMO US "Whole US business" row reads, on this business's own rules.

- Orders booked: real paid orders, on the day paid (report timezone, IST),
  the same orders the Dashboard's paid orders and revenue count
  (metrics.paid_in), so the two never disagree.
- Of the booked: where each one is now (paid, not sent to the kitchen yet;
  sent to the kitchen; out for delivery; delivered; cancelled or refunded).
- Revenue: what the orders delivered in the dates kept (total minus any part
  refund), on the day delivered, whenever they were paid (owner, 31 Dec 2026:
  "revenue supposed to show based on the delivered date"; metrics.revenue_in).
  A paid order that was cancelled or is still on its way is not revenue.
- Booked value: what the booked orders kept, on the day paid: the average
  order and the new and repeat orders' amounts.
- Not paid: placed in the dates and never paid (link sent, expired or the
  order cancelled before paying), never in orders or revenue.
- New or existing customer: the customer had a real paid order before this
  one (matched on the phone's last 10 digits).
- Sent to the kitchen: how long after payment the kitchen got the order.

Owner, 16 Dec 2026: "SMO India: Ad spend, leads (split by source with
count), CPL, orders booked, orders delivered, and others".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.config import settings
from app.db.models import Category, Cuisine, Customer, MenuItem, Order, OrderStage, PaymentStatus
from app.services import metrics
from app.sft import periods

ZERO = Decimal("0")

# Where a booked (paid) order is now, in the order they happen.
NOW_AT = (
    ("waiting", "Paid, not sent to the kitchen yet", (str(OrderStage.PAID_SLOT_BOOKED),)),
    ("kitchen", "Sent to the kitchen", (str(OrderStage.SENT_TO_KITCHEN),)),
    ("on_the_way", "Out for delivery", (str(OrderStage.OUT_FOR_DELIVERY),)),
    ("delivered", "Delivered", (str(OrderStage.DELIVERED),)),
    ("cancelled", "Cancelled or refunded after paying",
     (str(OrderStage.CANCELLED), str(OrderStage.REFUNDED))),
)
# A paid order still not delivered this long after its delivery slot needs a person.
OVERDUE_AFTER = timedelta(hours=6)
# Paid but not sent to the kitchen this long after payment needs a person.
KITCHEN_LATE = timedelta(minutes=30)


def utc(moment: datetime | None) -> datetime | None:
    """SQLite gives naive UTC back: make it aware."""
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def phone10(raw: str | None) -> str:
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


@dataclass
class Figures:
    booked: int = 0
    booked_value: Decimal = ZERO       # what the booked orders kept
    # Revenue: the orders delivered in the dates, whenever they were paid.
    revenue: Decimal = ZERO
    revenue_orders: int = 0
    revenue_refunded: Decimal = ZERO   # the part refunds, fees and tax of those orders
    revenue_fees: Decimal = ZERO
    revenue_tax: Decimal = ZERO
    earlier_orders: int = 0            # of them, those paid outside these dates
    earlier_revenue: Decimal = ZERO
    discount: Decimal = ZERO
    delivery_fees: Decimal = ZERO
    tax: Decimal = ZERO
    mrp: Decimal = ZERO
    items: int = 0
    refunded: Decimal = ZERO
    new_customers: int = 0
    existing_customers: int = 0
    new_revenue: Decimal = ZERO        # booked orders' value, first paid orders
    existing_revenue: Decimal = ZERO
    now_at: dict = field(default_factory=lambda: {key: 0 for key, _, _ in NOW_AT})
    unpaid: int = 0
    unpaid_total: Decimal = ZERO
    # Minutes from payment to the kitchen getting the order, per booked order sent.
    kitchen_minutes: list = field(default_factory=list)

    @property
    def delivered(self) -> int:
        return self.now_at["delivered"]

    @property
    def not_delivered(self) -> int:
        """Paid and still on its way to the customer (not delivered, not cancelled)."""
        return self.now_at["waiting"] + self.now_at["kitchen"] + self.now_at["on_the_way"]

    @property
    def booked_not_revenue(self) -> Decimal:
        """Booked in the dates and not delivered in them: cancelled, or still to
        be delivered. booked_value - this + earlier_revenue = revenue."""
        return self.booked_value - (self.revenue - self.earlier_revenue)

    @property
    def average(self) -> Decimal | None:
        return (self.booked_value / self.booked).quantize(Decimal("0.01")) if self.booked else None

    @property
    def kitchen_median(self) -> int | None:
        """The middle time to the kitchen, in whole minutes."""
        times = sorted(self.kitchen_minutes)
        if not times:
            return None
        mid = len(times) // 2
        return round(times[mid] if len(times) % 2 else (times[mid - 1] + times[mid]) / 2)


@dataclass
class Booked:
    figures: Figures
    orders: list = field(default_factory=list)       # [{order, customer, now_at, kitchen_minutes, type}]
    attention: list = field(default_factory=list)    # [{order, kind, text}]
    delivered: list = field(default_factory=list)    # the revenue's orders: [{order, revenue, day, cuisine}]


def now_at(order: Order) -> str:
    for key, _, stages in NOW_AT:
        if order.stage in stages:
            return key
    return "waiting"


async def load(session, rng: periods.Range, now: datetime | None = None) -> Booked:
    """The booked orders of the range and what they add up to."""
    now = now or datetime.now(timezone.utc)
    found = (await session.execute(
        select(Order, Customer).join(Customer, Customer.id == Order.customer_id)
        .where(*metrics.paid_in(rng)).order_by(metrics.paid_on()))).all()
    f = Figures()
    out = Booked(figures=f)
    # Phones with a real paid order before these dates: their orders here are existing customers'.
    start = rng.start
    earlier = set()
    if start is not None:
        earlier = {phone10(contact or wa) for contact, wa in (await session.execute(
            select(Order.contact_number, Customer.whatsapp_number)
            .join(Customer, Customer.id == Order.customer_id)
            .where(*metrics.real_paid(), metrics.paid_on() < start))).all()}
    seen = set(earlier)
    for o, c in found:
        f.booked += 1
        refund = Decimal(o.refund_amount or 0)
        f.booked_value += Decimal(o.total or 0) - refund
        f.refunded += refund
        f.discount += Decimal(o.discount or 0)
        f.delivery_fees += Decimal(o.delivery_fee or 0) + Decimal(o.extra_fees or 0)
        f.tax += Decimal(o.tax or 0)
        f.mrp += Decimal(o.dish_total or 0)
        f.items += int(o.item_count or 0)
        at = now_at(o)
        f.now_at[at] += 1
        key = phone10(o.contact_number or c.whatsapp_number)
        kind = "existing" if key and key in seen else "new"
        if key:
            seen.add(key)
        kept = Decimal(o.total or 0) - refund
        if kind == "new":
            f.new_customers += 1
            f.new_revenue += kept
        else:
            f.existing_customers += 1
            f.existing_revenue += kept
        paid, sent = utc(o.paid_at), utc(o.sent_to_kitchen_at)
        minutes = None
        if paid and sent:
            minutes = max(0, round((sent - paid).total_seconds() / 60))
            f.kitchen_minutes.append(minutes)
        out.orders.append({"order": o, "customer": c, "now_at": at, "type": kind,
                           "kitchen_minutes": minutes, "revenue": kept,
                           "day": rng.day_of(metrics_paid_on(o))})
        # What a person should look at.
        slot = utc(o.slot_ends_at or o.slot_starts_at)
        if at == "waiting" and paid and now - paid > KITCHEN_LATE:
            out.attention.append({"order": o, "kind": "not_sent",
                                  "text": "Paid, not sent to the kitchen yet"})
        if at in ("waiting", "kitchen", "on_the_way") and slot and now - slot > OVERDUE_AFTER:
            courier = (o.uber_delivery_status or "").strip()
            out.attention.append({"order": o, "kind": "overdue",
                                  "text": "Paid, not marked delivered after its slot"
                                  + (f" (courier: {courier})" if courier else "")})
    # Revenue: delivered in these dates, whenever paid.
    booked_ids = {o.id for o, _ in found}
    rev_rng = metrics.revenue_range(rng)
    for o, when in (await session.execute(
            select(Order, metrics.revenue_day()).where(*metrics.revenue_in(rng))
            .order_by(metrics.revenue_day()))).all():
        refund = Decimal(o.refund_amount or 0)
        kept = Decimal(o.total or 0) - refund
        f.revenue_orders += 1
        f.revenue += kept
        f.revenue_refunded += refund
        f.revenue_fees += Decimal(o.delivery_fee or 0) + Decimal(o.extra_fees or 0)
        f.revenue_tax += Decimal(o.tax or 0)
        if o.id not in booked_ids:
            f.earlier_orders += 1
            f.earlier_revenue += kept
        out.delivered.append({"order": o, "revenue": kept,
                              "day": rev_rng.day_of(when) if when is not None else None})
    # Placed in these dates and never paid.
    unpaid = (await session.execute(
        select(Order.total).where(
            Order.payment_status.not_in([str(PaymentStatus.PAID), str(PaymentStatus.REFUNDED)]),
            Order.paid_at.is_(None), Order.marked_test.is_not(True),
            *rng.where(Order.created_at)))).scalars().all()
    f.unpaid = len(unpaid)
    f.unpaid_total = sum((Decimal(t or 0) for t in unpaid), ZERO)
    # Each delivered order's cuisine: the menu tab of most of its dishes (by amount).
    ids = {str(line.get("retailer_id")) for row in out.delivered for line in (row["order"].items or [])
           if line.get("retailer_id")}
    tabs = dict((await session.execute(
        select(MenuItem.retailer_id, Cuisine.name)
        .join(Category, Category.id == MenuItem.category_id)
        .join(Cuisine, Cuisine.id == Category.cuisine_id)
        .where(MenuItem.retailer_id.in_(ids)))).all()) if ids else {}
    for row in out.delivered:
        row["cuisine"] = cuisine_of(row["order"].items or [], tabs)
    return out


def metrics_paid_on(o: Order) -> datetime | None:
    """The moment a paid order counts on (metrics.paid_on, in Python)."""
    return utc(o.paid_at or o.created_at)


def cuisine_of(lines: list, tabs: dict) -> str:
    """The cuisine (menu tab) most of an order's amount went to; "Other"
    for dishes no longer on the menu."""
    amounts: dict[str, Decimal] = {}
    for line in lines:
        tab = tabs.get(str(line.get("retailer_id") or "")) or "Other"
        try:
            amount = Decimal(str(line.get("unit_price") or 0)) * Decimal(str(line.get("quantity") or 1))
        except Exception:
            amount = ZERO
        amounts[tab] = amounts.get(tab, ZERO) + amount
    if not amounts:
        return "Other"
    return max(amounts.items(), key=lambda kv: (kv[1], kv[0] != "Other"))[0]


def combined(booked: Booked, first, last):
    """The booked orders in the shape the Dashboard's performance modules
    read (all_orders.Combined), on this business's rules: every order here is
    a paid order (booked); "completed" is delivered, "open" still on its way,
    "cancelled" cancelled or refunded after paying, new and existing as
    booked, on the day paid. Revenue, per day and per cuisine too, is the KPI
    row's: the orders delivered in the dates, on the day delivered. This
    business's time."""
    from datetime import timedelta as _td

    from app.services import all_orders

    f = booked.figures
    total = all_orders.Figures(orders=f.booked, completed=f.delivered, revenue=f.revenue,
                               discount=f.discount, delivery_fees=f.delivery_fees, tax=f.tax,
                               mrp=f.mrp, items=f.items, new_customers=f.new_customers,
                               existing_customers=f.existing_customers, new_revenue=f.new_revenue,
                               existing_revenue=f.existing_revenue, cancelled=f.now_at["cancelled"],
                               open_paid=f.not_delivered)
    cuisines: dict[str, list] = {}
    per_day: dict = {}
    for row in booked.orders:
        d = per_day.setdefault(row["day"], all_orders.Figures())
        d.orders += 1
        if row["now_at"] == "delivered":
            d.completed += 1
    for row in booked.delivered:
        c = cuisines.setdefault(row["cuisine"], [0, ZERO])
        c[0] += 1
        c[1] += row["revenue"]
        per_day.setdefault(row["day"], all_orders.Figures()).revenue += row["revenue"]
    by_cuisine = [{"cuisine": k, "orders": v[0], "revenue": v[1].quantize(Decimal("0.01"))}
                  for k, v in cuisines.items()]
    days = []
    if first is not None and last is not None:
        day = first
        while day <= last:
            if day in per_day:
                days.append({"day": day, "figures": per_day[day], "channels": {}})
            day += _td(days=1)
    else:
        days = [{"day": d, "figures": per_day[d], "channels": {}} for d in sorted(k for k in per_day if k)]
    return all_orders.Combined(channel="smo", total=total, by_channel={}, by_cuisine=by_cuisine,
                               by_day=days, repeat_customers=[], orders=f.booked)


def local(moment: datetime | None, tz: str | None = None) -> datetime | None:
    """A stored time (UTC) in this business's own time zone."""
    moment = utc(moment)
    if moment is None:
        return None
    return moment.astimezone(ZoneInfo(tz or settings.default_timezone))
