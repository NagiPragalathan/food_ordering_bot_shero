"""The business's figures for a date range, worked out in one place.

The Dashboard shows them, the "Download report" spreadsheet lists them (with
the rows behind them, services/report.py), so the two can never disagree.

The meanings, once:
- Leads: everyone who first messaged in the range, as the team counts them.
  Some are Shero Food Training enquiries that reached the shared US number
  (an SFT lead who never ordered food: services/customers.food_customer):
  they are counted and named apart ("sft_leads"), and the food figures
  (conversion, funnel, cuisines) are over the food leads ("customers").
- Paid orders and revenue: real payments (no test-page payments), on the day
  paid; revenue is what was kept after part refunds.
- Converted: customers with a real paid order. By conversion date, those who
  paid in the range (whenever they came in); by lead date, the range's leads
  who have paid (whenever).
- Lead conversion: of the range's leads, the share that has paid so far.
- Refunded: money given back on real payments, on the day it went back.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core import tenants
from app.db.models import (Category, Cuisine, Customer, LeadStage, MenuItem, Order,
                           PaymentStatus, SftLead)
from app.services import ad_report, ad_spend, payments
from app.services.customers import food_customer
from app.sft import periods

# Stages shown in the drop-off funnel, in flow order (spec section 2).
FUNNEL = [
    LeadStage.NEW_ENQUIRY,
    LeadStage.DETAILS_CAPTURED,
    LeadStage.CUISINE_SELECTED,
    LeadStage.CART_CREATED,
    LeadStage.OUTLET_SELECTED,
    LeadStage.SLOT_SELECTED,
    LeadStage.PAYMENT_LINK_SENT,
    LeadStage.CONVERTED,
]


@dataclass
class Summary:
    rng: periods.Range
    by: str
    by_event: bool
    stats: dict
    funnel: list[dict]
    came_in: list[dict] = field(default_factory=list)
    new_buyers: int = 0
    cuisines_chosen: list[dict] = field(default_factory=list)
    ads: object | None = None          # ad_spend result, admins only
    costs: dict | None = None
    campaigns: object | None = None    # ad_report.Table: Meta ads by campaign, admins only


def paid_on():
    """The day a paid order counts on."""
    return func.coalesce(Order.paid_at, Order.created_at)


def real_paid() -> list:
    """A real paid order: one made on the test payment page charged nobody."""
    return [Order.payment_status == PaymentStatus.PAID, payments.real_payment()]


def paid_in(rng: periods.Range) -> list:
    return [*real_paid(), *rng.where(paid_on())]


def refunded_in(rng: periods.Range) -> list:
    # A refund mirrored from Stripe before 11 Dec has no date: its paid day.
    return [Order.refund_amount > 0, payments.real_payment(),
            *rng.where(func.coalesce(Order.refunded_at, paid_on()))]


def messaged_in(rng: periods.Range) -> list:
    """Everyone who first messaged in the range, SFT enquiries included."""
    return list(rng.where(Customer.created_at))


def joined_in(rng: periods.Range) -> list:
    """The ordering bot's leads who first messaged in the range."""
    return [food_customer(), *rng.where(Customer.created_at)]


def kept():
    """Revenue: what was kept (a part refund comes off its order; a full refund
    leaves the order Refunded, so it is not counted at all)."""
    return func.coalesce(func.sum(Order.total - func.coalesce(Order.refund_amount, 0)), 0)


def counts_by_event(rng: periods.Range, by: str) -> bool:
    return by == periods.CONVERTED and (rng.start is not None or rng.end is not None)


async def summary(session: AsyncSession, rng: periods.Range, by: str, *,
                  with_spend: bool = False, fresh: bool = False) -> Summary:
    """Every figure for the range. `with_spend` reads ad spend live from Meta
    (admins only: spend stays internal); `fresh` asks Meta again now."""
    by_event = counts_by_event(rng, by)
    paid = paid_in(rng)
    joined = joined_in(rng)

    paid_orders = await session.scalar(select(func.count(Order.id)).where(*paid))
    revenue = await session.scalar(select(kept()).where(*paid))
    refunded, refunded_orders = (await session.execute(
        select(func.coalesce(func.sum(Order.refund_amount), 0), func.count(Order.id))
        .where(*refunded_in(rng)))).one()
    # What the paid orders were given off: coupons and loyalty, as each order recorded it.
    discount = await session.scalar(select(func.coalesce(func.sum(Order.discount), 0)).where(*paid))
    # The same 30 local days, counted the same way, as the "Last 30 days" range.
    last_30 = periods.resolve("30", tz=settings.report_timezone)
    revenue_30d = await session.scalar(select(kept()).where(*paid_in(last_30)))
    customers = await session.scalar(select(func.count(Customer.id)).where(*joined))
    # Everyone who messaged, SFT enquiries on the shared number included.
    leads = await session.scalar(select(func.count(Customer.id)).where(*messaged_in(rng)))
    # The leads a Meta ad brought (whatever they asked about): what the ad
    # spend bought, so cost per lead divides by these, not by every lead.
    meta_leads = await session.scalar(
        select(func.count(Customer.id)).where(*messaged_in(rng), Customer.lead_source == "Meta Ad"))
    sft_all = await sft_leads_in(session, rng)
    items_live = await session.scalar(
        select(func.count(MenuItem.id)).where(MenuItem.is_available.is_(True)))
    cuisine_count = await session.scalar(
        select(func.count(Cuisine.id)).where(Cuisine.is_active.is_(True)))
    category_count = await session.scalar(select(func.count(Category.id)))

    # Converted is taken from the paid orders, so it never moves: a stage stamp
    # is rewritten when a customer orders again, a paid order is not.
    has_paid = select(Order.id).where(Order.customer_id == Customer.id, *real_paid()).exists()
    cohort_paid = int(await session.scalar(
        select(func.count(Customer.id)).where(*joined, has_paid)) or 0)
    paying = int(await session.scalar(
        select(func.count(func.distinct(Order.customer_id))).where(*paid)) or 0) \
        if by_event else cohort_paid
    funnel = await funnel_counts(session, joined, rng if by_event else None, converted=paying)
    cuisines_chosen = await _cuisines_chosen(session, joined, has_paid)
    converted = next(r["count"] for r in funnel if r["stage"] == str(LeadStage.CONVERTED))

    came_in = await buyers_by_came_in(session, rng) if by_event else []
    new_buyers = sum(r["buyers"] for r in came_in if r["new"])

    # Repeat customers: of those who paid in the range, the ones with two or
    # more real paid orders (whenever the others were).
    repeat = int(await session.scalar(
        select(func.count(func.distinct(Order.customer_id)))
        .where(*paid, Order.customer_id.in_(regulars()))) or 0)

    ads = costs = campaigns = None
    if with_spend:
        ads = await ad_spend.spend(await spend_from(session, rng), rng.last, fresh=fresh)
        if ads is not None and ads.error is None:
            campaigns = ad_report.build(ads, await ad_spend.ad_campaigns(fresh=fresh),
                                        await campaign_leads(session, rng))
            meta_leads = campaigns.ad_total.leads     # the table's own count, so the two agree
            costs = {
                "per_lead": ads.total / meta_leads if meta_leads else None,
                "per_order": ads.total / paid_orders if paid_orders else None,
                # What winning these orders cost in all: the ads plus the discounts.
                "marketing": ads.total + Decimal(discount or 0),
            }

    return Summary(
        rng=rng, by=by, by_event=by_event, funnel=funnel, came_in=came_in,
        new_buyers=new_buyers, cuisines_chosen=cuisines_chosen, ads=ads, costs=costs,
        campaigns=campaigns,
        stats={
            "paid_orders": int(paid_orders or 0),
            "revenue": Decimal(revenue or 0),
            "discount": Decimal(discount or 0),
            "revenue_30d": Decimal(revenue_30d or 0),
            "refunded": Decimal(refunded or 0),
            "refunded_orders": int(refunded_orders or 0),
            "leads": int(leads or 0),
            "customers": int(customers or 0),
            "sft_leads": int(leads or 0) - int(customers or 0),
            # Every Shero Food Training lead in the range, as the SFT page
            # counts them (None outside SMO US, which SFT does not run in).
            "sft_all": sft_all,
            "converted": int(converted or 0),
            "cohort_paid": cohort_paid,
            "meta_leads": int(meta_leads or 0),
            "repeat": repeat,
            # Of the leads who came in during the range, the share that has
            # paid (whenever): one group of people over itself.
            "conversion_rate": round(100 * cohort_paid / customers) if customers else None,
            "items_live": int(items_live or 0),
            "cuisines": int(cuisine_count or 0),
            "categories": int(category_count or 0),
        })


async def daily(session: AsyncSession, rng: periods.Range) -> list[dict]:
    """Day by day in the range (the business's own days): leads (everyone who
    messaged), food leads, paid orders and revenue, counted as summary() counts
    them. Days with nothing still appear, so the list reads as a calendar.
    Empty for "all time" (no first day to start from)."""
    if rng.first is None:
        return []
    days = {d: {"day": d, "leads": 0, "food_leads": 0, "paid_orders": 0, "revenue": Decimal(0)}
            for d in rng.days()}
    food = set((await session.execute(select(Customer.id).where(*joined_in(rng)))).scalars())
    for cid, created in await session.execute(
            select(Customer.id, Customer.created_at).where(*messaged_in(rng))):
        row = days.get(rng.day_of(created))
        if row is not None:
            row["leads"] += 1
            row["food_leads"] += cid in food
    for when, total, refund in await session.execute(
            select(paid_on(), Order.total, Order.refund_amount).where(*paid_in(rng))):
        row = days.get(rng.day_of(when))
        if row is not None:
            row["paid_orders"] += 1
            row["revenue"] += Decimal(total or 0) - Decimal(refund or 0)
    return list(days.values())


async def sft_leads_in(session: AsyncSession, rng: periods.Range) -> int | None:
    """Shero Food Training's leads in the range, as its own page counts them:
    most write to SFT's bot only and never reach the customers list."""
    if tenants.current().key != tenants.US.key:
        return None
    from app.sft.analytics import TEST_SOURCE
    return int(await session.scalar(select(func.count(SftLead.id)).where(
        SftLead.source != TEST_SOURCE, *rng.where(SftLead.created_at))) or 0)


async def campaign_leads(session: AsyncSession, rng: periods.Range) -> list[ad_report.Lead]:
    """Everyone who first messaged in the range (the Leads card), with the ad
    they came from and what they have paid so far (real payments, whenever)."""
    paid = (select(Order.customer_id.label("cid"), kept().label("kept"))
            .where(*real_paid()).group_by(Order.customer_id).subquery())
    rows = (await session.execute(
        select(Customer.ad_id, Customer.lead_source, paid.c.kept)
        .outerjoin(paid, paid.c.cid == Customer.id)
        .where(*messaged_in(rng)))).all()
    return [ad_report.Lead(ad_id=(ad_id or "").strip() or None, from_ad=source == "Meta Ad",
                           paid=revenue is not None, revenue=Decimal(revenue or 0))
            for ad_id, source, revenue in rows]


def regulars():
    """Customers with two or more real paid orders."""
    return (select(Order.customer_id).where(*real_paid())
            .group_by(Order.customer_id).having(func.count(Order.id) >= 2))


async def spend_from(session: AsyncSession, rng: periods.Range):
    """The first day ad spend is read from. "All time" means since this bot's
    first customer: Meta's lifetime spend reaches back to campaigns run before
    the bot existed."""
    if rng.first is not None:
        return rng.first
    started = await session.scalar(select(func.min(Customer.created_at)))
    if started is None:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return started.astimezone(ZoneInfo(settings.report_timezone)).date()


def came_in_month(created, rng: periods.Range) -> tuple[tuple, str]:
    """(sort key, label) for when a buyer first messaged: "These dates", or the month."""
    if rng.has(created):
        return (9999, 12), "These dates"
    local = (created if created.tzinfo else created.replace(tzinfo=timezone.utc)).astimezone(
        ZoneInfo(settings.report_timezone))
    return (local.year, local.month), local.strftime("%b %Y")


async def buyers_by_came_in(session: AsyncSession, rng: periods.Range) -> list[dict]:
    """This range's buyers by when they first messaged: a lead from November
    who pays in December is December's sale and November's lead. One row per
    month they came in (these dates first), with what they paid in the range."""
    buyer_rows = (await session.execute(
        select(Customer.created_at, func.sum(Order.total - func.coalesce(Order.refund_amount, 0)))
        .join(Order, Order.customer_id == Customer.id).where(*paid_in(rng))
        .group_by(Customer.id, Customer.created_at))).all()
    months: dict = {}
    for created, spent in buyer_rows:
        key, label = came_in_month(created, rng)
        row = months.setdefault(key, {"label": label, "buyers": 0, "revenue": Decimal(0),
                                      "new": key == (9999, 12)})
        row["buyers"] += 1
        row["revenue"] += Decimal(spent or 0)
    return [months[k] for k in sorted(months, reverse=True)]


async def _cuisines_chosen(session: AsyncSession, joined: list, has_paid) -> list[dict]:
    """The cuisine each customer chose, among those who first messaged in the
    range: how many chose it and how many of them have paid.

    `cuisine_preference` is the latest choice, so a customer counts once, under
    the cuisine they last picked. Those who never picked one come last.
    """
    rows = (await session.execute(
        select(
            Customer.cuisine_preference,
            func.count(Customer.id),
            func.count(Customer.id).filter(has_paid),
        ).where(*joined).group_by(Customer.cuisine_preference)
    )).all()
    names = dict((await session.execute(select(Cuisine.slug, Cuisine.name))).all())
    chosen = [
        {"slug": slug, "name": names.get(slug) or slug.replace("-", " ").title(),
         "count": int(n), "paid": int(p)}
        for slug, n, p in rows if slug
    ]
    chosen.sort(key=lambda r: (-r["count"], r["name"]))
    top = max((r["count"] for r in chosen), default=0)
    for r in chosen:
        r["bar"] = round(r["count"] / top * 100) if top else 0
    unchosen = sum(int(n) for slug, n, _ in rows if not slug)
    if unchosen:
        chosen.append({"slug": None, "name": "Not chosen yet", "count": unchosen,
                       "paid": sum(int(p) for slug, _, p in rows if not slug), "bar": 0})
    return chosen


async def funnel_counts(session: AsyncSession, joined: list | None = None,
                        happened: periods.Range | None = None,
                        converted: int | None = None) -> list[dict]:
    """Customers who reached *at least* each stage (spec section 2), among
    those who first messaged inside the range (`joined`).

    With `happened` (the "Converted" count-by), each stage instead counts the
    customers who reached it inside that range, whenever they came in - so a
    lead from last month who paid today is today's conversion. `converted`
    is then the Converted step's count, from the paid orders themselves.

    `stage_timestamps` records every stage a customer passed through, so a key
    check is more honest than comparing only their current stage.

    The JSONB key operator is Postgres-only, so SQLite (used by the tests)
    falls back to counting in Python.
    """
    joined = joined or []
    if happened is not None:
        result = await session.execute(select(Customer.stage_timestamps).where(food_customer()))
        histories = [row or {} for row in result.scalars()]
        counts = {
            str(stage): sum(1 for h in histories if happened.has(periods.when(h.get(str(stage)))))
            for stage in FUNNEL
        }
    elif session.bind is not None and session.bind.dialect.name == "postgresql":
        counts = {}
        for stage in FUNNEL:
            counts[str(stage)] = int(await session.scalar(
                select(func.count(Customer.id)).where(
                    Customer.stage_timestamps.has_key(str(stage)),  # noqa: W601
                    *joined,
                )
            ) or 0)
    else:
        result = await session.execute(select(Customer.stage_timestamps).where(*joined))
        histories = [row or {} for row in result.scalars()]
        counts = {
            str(stage): sum(1 for h in histories if str(stage) in h)
            for stage in FUNNEL
        }

    if converted is not None:
        counts[str(LeadStage.CONVERTED)] = converted
    funnel = [{"stage": str(s), "count": counts[str(s)]} for s in FUNNEL]
    top = funnel[0]["count"] if funnel else 0
    for row in funnel:
        # Counted by when each step happened, a later step can outnumber the
        # first: then there is no honest percentage, and the bar stops at full.
        share = row["count"] / top * 100 if top else None
        # By conversion date the steps are not one group of people, so a
        # "% of the first step" would read as a conversion rate: counts only.
        row["percent"] = round(share) if share is not None and share <= 100 \
            and happened is None else None
        row["bar"] = min(round(share), 100) if share is not None else (100 if row["count"] else 0)
    return funnel
