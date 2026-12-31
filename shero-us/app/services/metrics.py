"""The business's figures for a date range, worked out in one place.

The Dashboard shows them, the "Download report" spreadsheet lists them (with
the rows behind them, services/report.py), so the two can never disagree.

The meanings, once:
- Leads: the food business's leads who first messaged in the range. Shero
  Food Training enquiries that reached the shared US number (an SFT lead who
  never ordered food: services/customers.food_customer) are left out: SFT
  has its own dashboard. Conversion, funnel and cuisines are over the same
  leads ("customers").
- Orders and revenue (settings.order_basis):
  - "delivered" (SMO US): completed orders, real payments that were
    delivered, each on its delivery day (the slot it was delivered in) in
    settings.order_timezone (US Eastern), as the shero.us website's Order
    Management counts them. Paid but not delivered yet is "awaiting
    delivery"; never paid is "unpaid".
  - "paid" (SMO India): real paid orders on the day paid. Its revenue is
    still earned on delivery (settings.revenue_basis; owner, 31 Dec 2026): the
    delivered orders' money on the day delivered, whenever they were paid.
  Either way no test-page payments, and revenue is what was kept after part
  refunds. Owner, 16 Dec 2026: revenue is earned on delivery, so the
  Dashboard counts as the website does.
- Converted: customers with a real paid order (on payment, whatever the
  order basis: it measures the bot's selling). By conversion date, those who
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

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core import tenants
from app.db.models import (Category, Cuisine, Customer, LeadStage, MenuItem, Order,
                           OrderStage, PaymentStatus, SftLead)
from app.services import ad_report, ad_spend, payments
from app.services import funnel as funnel_rule
from app.services.customers import food_customer, messaged_lead, uploaded_lead
from app.sft import periods
from app.core.logging import get_logger

log = get_logger(__name__)

# Stages shown in the drop-off funnel, in flow order (spec section 2); the one
# rule for reaching each is services/funnel's.
FUNNEL = funnel_rule.FUNNEL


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


# What each lead source means, said plainly.
SOURCE_LABELS = {
    "Meta Ad": "Meta ads (first message came from an ad)",
    "WhatsApp": "WhatsApp directly (typed the number or a shared link)",
}


def paid_on():
    """The day a paid order counts on."""
    return func.coalesce(Order.paid_at, Order.created_at)


def real_paid() -> list:
    """A real paid order: one made on the test payment page charged nobody."""
    return [Order.payment_status == PaymentStatus.PAID, payments.real_payment()]


def paid_in(rng: periods.Range) -> list:
    return [*real_paid(), *rng.where(paid_on())]


def on_delivery() -> bool:
    """Orders and revenue are counted on the delivery day (settings.order_basis)."""
    return settings.order_basis == "delivered"


def delivery_day():
    """The day a delivered order counts on: the day it was delivered (owner,
    21 Dec 2026: "date function should be based on the delivered date"; a
    20 Nov slot marked delivered on 5 Dec counts on 5 Dec); with no delivered
    time, its slot. Never the day paid."""
    return func.coalesce(Order.delivered_at, Order.slot_starts_at)


def revenue_on_delivery() -> bool:
    """Revenue counts on the day delivered, whatever day the orders count on."""
    return on_delivery() or settings.revenue_basis == "delivered"


def delivered() -> list:
    """A real paid order that was delivered (whenever)."""
    return [*real_paid(), Order.stage == str(OrderStage.DELIVERED)]


def revenue_day():
    """The day an order's revenue counts on."""
    return delivery_day() if revenue_on_delivery() else paid_on()


def revenue_range(rng: periods.Range) -> periods.Range:
    """The range's days in the timezone revenue is counted in."""
    return periods.in_zone(rng, settings.order_timezone if revenue_on_delivery() else rng.tz)


def revenue_in(rng: periods.Range) -> list:
    """The orders the range's revenue counts."""
    if not revenue_on_delivery():
        return paid_in(rng)
    return [*delivered(), *revenue_range(rng).where(delivery_day())]


def order_day():
    """The day an order counts on, by this business's order basis."""
    return delivery_day() if on_delivery() else paid_on()


def order_range(rng: periods.Range) -> periods.Range:
    """The range's days in the timezone orders are counted in."""
    return periods.in_zone(rng, settings.order_timezone if on_delivery() else rng.tz)


def done() -> list:
    """An order that counts in orders and revenue (whenever): a real paid
    order, and on the delivery basis one that was delivered."""
    return delivered() if on_delivery() else real_paid()


def orders_in(rng: periods.Range) -> list:
    """The orders the range's order and revenue figures count."""
    if not on_delivery():
        return paid_in(rng)
    return [*done(), *order_range(rng).where(delivery_day())]


def awaiting_in(rng: periods.Range) -> list:
    """Paid, not delivered yet (nor cancelled or refunded): due in the range,
    or paid in it (whenever it is due)."""
    ord_rng = order_range(rng)
    still_open = Order.stage.not_in([str(OrderStage.DELIVERED), str(OrderStage.CANCELLED),
                                     str(OrderStage.REFUNDED)])
    if ord_rng.start is None and ord_rng.end is None:
        return [*real_paid(), still_open]
    return [*real_paid(), still_open,
            or_(and_(*ord_rng.where(delivery_day())), and_(*ord_rng.where(paid_on())))]


def unpaid_in(rng: periods.Range) -> list:
    """Placed in the range and never paid (link sent, expired, failed),
    cancelled ones and the team's test orders left out."""
    return [Order.payment_status.not_in([str(PaymentStatus.PAID), str(PaymentStatus.REFUNDED)]),
            Order.paid_at.is_(None), Order.stage != str(OrderStage.CANCELLED),
            Order.marked_test.is_not(True), *order_range(rng).where(Order.created_at)]


def refunded_in(rng: periods.Range) -> list:
    # A refund mirrored from Stripe before 11 Dec has no date: its paid day.
    return [Order.refund_amount > 0, payments.real_payment(),
            *rng.where(func.coalesce(Order.refunded_at, paid_on()))]


def messaged_in(rng: periods.Range) -> list:
    """Everyone who first messaged in the range, SFT enquiries included."""
    return list(rng.where(Customer.created_at))


def joined_in(rng: periods.Range) -> list:
    """The ordering bot's leads who first messaged in the range. People from
    an uploaded list are not leads: they are counted apart (uploaded_in)."""
    return [food_customer(), messaged_lead(), *rng.where(Customer.created_at)]


def uploaded_in(rng: periods.Range) -> list:
    """People added from an uploaded list in the range (food customers)."""
    return [food_customer(), uploaded_lead(), *rng.where(Customer.created_at)]


def counts_uploaded() -> bool:
    """SMO US counts everyone in Total leads, uploaded people included, and
    divides its ad spend by the Meta ad leads alone (client, 28 Dec 2026,
    replacing the 16 Dec rule there). The other businesses keep that rule:
    uploaded people apart, spend over every lead. Conversion and the funnel
    are over the people who messaged, everywhere."""
    return tenants.current().is_default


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
    # Payments: what Converted counts (the bot's selling). Orders: what the
    # order and revenue figures count (completed orders on delivery, or paid).
    paid = paid_in(rng)
    orders = orders_in(rng)
    joined = joined_in(rng)

    paid_orders = await session.scalar(select(func.count(Order.id)).where(*orders))
    revenue_orders, revenue = (await session.execute(
        select(func.count(Order.id), kept()).where(*revenue_in(rng)))).one()
    # On the day paid, whatever the order basis (the API's paid_orders).
    booked, booked_revenue = (await session.execute(
        select(func.count(Order.id), kept()).where(*paid))).one()
    refunded, refunded_orders = (await session.execute(
        select(func.coalesce(func.sum(Order.refund_amount), 0), func.count(Order.id))
        .where(*refunded_in(rng)))).one()
    # What the orders were given off: coupons and loyalty, as each order recorded it.
    discount = await session.scalar(select(func.coalesce(func.sum(Order.discount), 0)).where(*orders))
    # The same 30 local days, counted the same way, as the "Last 30 days" range.
    last_30 = periods.resolve("30", tz=settings.report_timezone)
    revenue_30d = await session.scalar(select(kept()).where(*revenue_in(last_30)))
    # Not in the figures above, so nothing is hidden: paid and waiting to be
    # delivered, and placed but never paid.
    awaiting = unpaid = None
    if on_delivery():
        awaiting = (await session.execute(
            select(func.count(Order.id), func.coalesce(func.sum(Order.total), 0))
            .where(*awaiting_in(rng)))).one()
        unpaid = (await session.execute(
            select(func.count(Order.id), func.coalesce(func.sum(Order.total), 0))
            .where(*unpaid_in(rng)))).one()
        no_slot = await session.scalar(select(func.count(Order.id)).where(
            *orders, Order.slot_starts_at.is_(None)))
        if no_slot:
            log.info("delivered_orders_without_slot", count=int(no_slot), range=rng.key)
    customers = await session.scalar(select(func.count(Customer.id)).where(*joined))
    uploaded = await session.scalar(select(func.count(Customer.id)).where(*uploaded_in(rng)))
    # Leads are the food business's own: Shero Food Training enquiries on the
    # shared US number are counted on SFT's dashboard, never here.
    leads = customers
    messaged = await session.scalar(select(func.count(Customer.id)).where(*messaged_in(rng)))
    # The food leads a Meta ad brought: what the ad spend bought, so cost per
    # lead divides by these, not by every lead.
    meta_leads = await session.scalar(
        select(func.count(Customer.id)).where(*joined, Customer.lead_source == "Meta Ad"))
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
    # The Leads card split by where each lead came from (the lead source):
    # the rows add up to Leads.
    lead_sources = [
        {"source": source or "Not known", "label": SOURCE_LABELS.get(source or "", source or "Not known"),
         "leads": int(n), "paid": int(p)}
        for source, n, p in (await session.execute(
            select(Customer.lead_source, func.count(Customer.id), func.count(Customer.id).filter(has_paid))
            .where(*joined).group_by(Customer.lead_source).order_by(func.count(Customer.id).desc()))).all()]
    converted = next(r["count"] for r in funnel if r["stage"] == str(LeadStage.CONVERTED))

    # Buyers by when they came in: those with an order counted in the range.
    # Converted's split into new and earlier leads stays on payment, as
    # Converted does.
    came_in = await buyers_by_came_in(session, rng) if by_event else []
    new_buyers = sum(r["buyers"] for r in (
        await buyers_by_came_in(session, rng, paid) if on_delivery() and by_event else came_in)
        if r["new"])

    # Repeat customers: of those with an order counted in the range, the ones
    # with two or more such orders (whenever the others were).
    repeat = int(await session.scalar(
        select(func.count(func.distinct(Order.customer_id)))
        .where(*orders, Order.customer_id.in_(regulars(order_range(rng).end)))) or 0)

    total_leads = int(leads or 0) + (int(uploaded or 0) if counts_uploaded() else 0)
    ads = costs = campaigns = None
    if with_spend:
        ads = await ad_spend.spend(await spend_from(session, rng), rng.last, fresh=fresh)
        if ads is not None and ads.error is None:
            leads_with_ads = await campaign_leads(session, rng)
            campaigns = ad_report.build(ads, await ad_spend.ad_campaigns(fresh=fresh), leads_with_ads)
            # Unknown only when some lead needed its ad matched to a campaign.
            campaigns.ad_map_missing = ad_spend.ad_map_missing() and any(
                lead.ad_id for lead in leads_with_ads)
            meta_leads = campaigns.ad_total.leads     # the table's own count, so the two agree
            costs = {
                # The spend over every lead who messaged (owner, 16 Dec 2026).
                "per_any_lead": ads.total / leads if leads else None,
                # Unknown when no lead could be matched to its campaign.
                "per_lead": ads.total / meta_leads if meta_leads and not campaigns.ad_map_missing else None,
                "per_order": ads.total / paid_orders if paid_orders else None,
                # What winning these orders cost in all: the ads plus the discounts.
                "marketing": ads.total + Decimal(discount or 0),
            }
            # The CPL card's own rule (counts_uploaded).
            costs["cpl"] = costs["per_lead"] if counts_uploaded() else costs["per_any_lead"]

    return Summary(
        rng=rng, by=by, by_event=by_event, funnel=funnel, came_in=came_in,
        new_buyers=new_buyers, cuisines_chosen=cuisines_chosen, ads=ads, costs=costs,
        campaigns=campaigns,
        stats={
            "paid_orders": int(paid_orders or 0),
            "revenue": Decimal(revenue or 0),
            # The orders that revenue is from (not paid_orders where revenue
            # counts on delivery and orders on the day paid: SMO India).
            "revenue_orders": int(revenue_orders or 0),
            "revenue_on_delivery": revenue_on_delivery(),
            # Per order counted, over those same orders' money.
            "average_order": (Decimal(revenue or 0) if on_delivery() else Decimal(booked_revenue or 0))
            / paid_orders if paid_orders else None,
            "discount": Decimal(discount or 0),
            "revenue_30d": Decimal(revenue_30d or 0),
            "refunded": Decimal(refunded or 0),
            "refunded_orders": int(refunded_orders or 0),
            "leads": int(leads or 0),
            # The Total leads card: with the uploaded people where they count.
            "total_leads": total_leads,
            "counts_uploaded": counts_uploaded(),
            "customers": int(customers or 0),
            # SFT enquiries on the shared number (not in Leads; the API names them).
            "sft_leads": int(messaged or 0) - int(customers or 0) - int(uploaded or 0),
            # Added from an uploaded list in the range (never in "leads").
            "uploaded": int(uploaded or 0),
            "converted": int(converted or 0),
            "cohort_paid": cohort_paid,
            "meta_leads": int(meta_leads or 0),
            # Meta's ad list could not be read: "from our campaigns" is not known.
            "meta_split_unknown": bool(campaigns is not None and campaigns.ad_map_missing),
            "repeat": repeat,
            "lead_sources": lead_sources,
            "booked_orders": int(booked or 0),
            "booked_revenue": Decimal(booked_revenue or 0),
            # On the delivery basis only (None otherwise): count and money.
            "order_basis": settings.order_basis,
            "order_timezone": settings.order_timezone if on_delivery() else settings.report_timezone,
            "awaiting_orders": int(awaiting[0]) if awaiting else None,
            "awaiting_total": Decimal(awaiting[1] or 0) if awaiting else None,
            "unpaid_orders": int(unpaid[0]) if unpaid else None,
            "unpaid_total": Decimal(unpaid[1] or 0) if unpaid else None,
            # Of the leads who came in during the range, the share that has
            # paid (whenever): one group of people over itself.
            "conversion_rate": round(100 * cohort_paid / customers) if customers else None,
            "items_live": int(items_live or 0),
            "cuisines": int(cuisine_count or 0),
            "categories": int(category_count or 0),
        })


async def daily(session: AsyncSession, rng: periods.Range) -> list[dict]:
    """Day by day in the range: leads (the food business's, on the
    business's own days; SFT enquiries are on SFT's dashboard), orders and
    revenue (on the order basis's day and timezone), counted as summary()
    counts them. Days with nothing still appear, so the list reads as a
    calendar. Empty for "all time" (no first day to start from)."""
    if rng.first is None:
        return []
    # paid_orders / paid_revenue: on the day paid (the business's own days),
    # whatever the order basis: what readers of the list have always had.
    # completed_orders / revenue: on the order basis (SMO US: delivered, on
    # the delivery day in US Eastern), the Dashboard's own figures. revenue is
    # on the day delivered in SMO India too (revenue_in).
    # total_leads: with the uploaded people where they count (counts_uploaded).
    days = {d: {"day": d, "leads": 0, "food_leads": 0, "total_leads": 0, "paid_orders": 0, "paid_revenue": Decimal(0),
                "completed_orders": 0, "revenue": Decimal(0)}
            for d in rng.days()}
    for (created,) in await session.execute(select(Customer.created_at).where(*joined_in(rng))):
        row = days.get(rng.day_of(created))
        if row is not None:
            row["leads"] += 1
            row["food_leads"] += 1
            row["total_leads"] += 1
    if counts_uploaded():
        for (created,) in await session.execute(select(Customer.created_at).where(*uploaded_in(rng))):
            row = days.get(rng.day_of(created))
            if row is not None:
                row["total_leads"] += 1
    ord_rng, rev_rng = order_range(rng), revenue_range(rng)
    for (when,) in await session.execute(select(order_day()).where(*orders_in(rng))):
        row = days.get(ord_rng.day_of(when))
        if row is not None:
            row["completed_orders"] += 1
    for when, total, refund in await session.execute(
            select(revenue_day(), Order.total, Order.refund_amount).where(*revenue_in(rng))):
        row = days.get(rev_rng.day_of(when))
        if row is not None:
            row["revenue"] += Decimal(total or 0) - Decimal(refund or 0)
    for when, total, refund in await session.execute(
            select(paid_on(), Order.total, Order.refund_amount).where(*paid_in(rng))):
        row = days.get(rng.day_of(when))
        if row is not None:
            row["paid_orders"] += 1
            row["paid_revenue"] += Decimal(total or 0) - Decimal(refund or 0)
    return list(days.values())


# The funnel steps the Dashboard's Day-wise performance shows per day.
DAY_STEPS = [LeadStage.DETAILS_CAPTURED, LeadStage.CART_CREATED, LeadStage.PAYMENT_LINK_SENT,
             LeadStage.CONVERTED]
# Their short column names.
STEP_LABELS = {str(LeadStage.DETAILS_CAPTURED): "Details", str(LeadStage.CART_CREATED): "Cart",
               str(LeadStage.PAYMENT_LINK_SENT): "Pay link", str(LeadStage.CONVERTED): "Converted"}


async def daily_steps(session: AsyncSession, rng: periods.Range, by_event: bool) -> dict:
    """{day: {stage: n}} for DAY_STEPS, on the business's own days, as the
    Dashboard's Count by reads them (owner, 18 Dec 2026), so each column
    adds up to the funnel's step:
    - by conversion date (by_event): a step on the day a lead reached it,
      whenever they came in; Converted on the day a customer first paid in
      the range (the funnel's Converted is the customers who paid in it);
    - by lead date: each day's new leads, and how many of them reached the
      step (so far)."""
    out: dict = {}

    def add(day, stage) -> None:
        if day is not None:
            row = out.setdefault(day, {str(s): 0 for s in DAY_STEPS})
            row[str(stage)] += 1

    if by_event:
        histories = (await session.execute(select(Customer.stage_timestamps)
                                           .where(food_customer(), messaged_lead()))).scalars().all()
        for times in histories:
            for stage in DAY_STEPS[:-1]:
                at = periods.when(funnel_rule.reached_at(str(stage), times or {}))
                if rng.has(at):
                    add(rng.day_of(at), stage)
        first_paid: dict = {}
        for cid, when in await session.execute(
                select(Order.customer_id, paid_on()).where(*paid_in(rng)).order_by(paid_on())):
            first_paid.setdefault(cid, when)
        for when in first_paid.values():
            add(rng.day_of(when), LeadStage.CONVERTED)
        return out
    paid = funnel_rule.has_real_paid_order()
    for created, times, now, has_paid in await session.execute(
            select(Customer.created_at, Customer.stage_timestamps, Customer.lead_stage, paid)
            .where(*joined_in(rng))):
        for stage in DAY_STEPS:
            if funnel_rule.reached(str(stage), times, now, bool(has_paid)):
                add(rng.day_of(created), stage)
    return out


async def sft_leads_in(session: AsyncSession, rng: periods.Range) -> int | None:
    """Shero Food Training's leads in the range, as its own page counts them:
    most write to SFT's bot only and never reach the customers list."""
    if tenants.current().key != tenants.US.key:
        return None
    from app.sft.analytics import TEST_SOURCE, uploaded_list
    sources = (await session.execute(select(SftLead.source).where(
        SftLead.source != TEST_SOURCE, *rng.where(SftLead.created_at)))).scalars().all()
    # An uploaded list is not leads, there as on SFT's own page.
    return sum(1 for source in sources if not uploaded_list(SftLead(source=source)))


async def ad_leads_by_day(session: AsyncSession, rng: periods.Range, ads) -> dict:
    """The Meta ad leads the spend in `ads` paid for, on the day each came in:
    the CPL card's own leads (ad_report), so the day-wise CPL is worked out as
    the card's is. Empty when Meta's ad list could not be read and a lead
    needed it: the CPL is then not known."""
    rows = (await session.execute(
        select(Customer.created_at, Customer.ad_id, Customer.lead_source).where(*joined_in(rng)))).all()
    ad_map = await ad_spend.ad_campaigns()
    if ad_spend.ad_map_missing() and any((ad_id or "").strip() for _, ad_id, _ in rows):
        return {}
    own = {c.name for c in ads.rows}
    out: dict = {}
    for created, ad_id, source in rows:
        lead = ad_report.Lead(ad_id=(ad_id or "").strip() or None, from_ad=source == "Meta Ad")
        if ad_report.shares_the_spend(ad_report.row_of(lead, ad_map, own)[0]):
            day = rng.day_of(created)
            out[day] = out.get(day, 0) + 1
    return out


async def campaign_leads(session: AsyncSession, rng: periods.Range) -> list[ad_report.Lead]:
    """The food leads who first messaged in the range (the Leads card), with the
    ad they came from and what they have paid so far (real payments, whenever)."""
    paid = (select(Order.customer_id.label("cid"), kept().label("kept"))
            .where(*real_paid()).group_by(Order.customer_id).subquery())
    rows = (await session.execute(
        select(Customer.ad_id, Customer.lead_source, paid.c.kept)
        .outerjoin(paid, paid.c.cid == Customer.id)
        .where(*joined_in(rng)))).all()
    return [ad_report.Lead(ad_id=(ad_id or "").strip() or None, from_ad=source == "Meta Ad",
                           paid=revenue is not None, revenue=Decimal(revenue or 0))
            for ad_id, source, revenue in rows]


def regulars(until=None):
    """Customers with two or more orders that count (real paid; on the
    delivery basis, delivered), counting only those up to `until` (the end
    of the dates looked at) when given."""
    upto = [order_day() < until] if until is not None else []
    return (select(Order.customer_id).where(*done(), *upto)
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


async def buyers_by_came_in(session: AsyncSession, rng: periods.Range,
                            counted: list | None = None) -> list[dict]:
    """This range's buyers by when they first messaged: a lead from November
    who buys in December is December's sale and November's lead. One row per
    month they came in (these dates first), with what their orders counted in
    the range kept (`counted`: orders_in by default, paid_in for Converted)."""
    buyer_rows = (await session.execute(
        select(Customer.created_at, func.sum(Order.total - func.coalesce(Order.refund_amount, 0)))
        .join(Order, Order.customer_id == Customer.id)
        .where(*(counted if counted is not None else orders_in(rng)))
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

    "Reached" is services/funnel's rule: a stage's stamp, sitting at it, or
    having gone past it (a later step, or a real paid order), so the funnel
    never goes up and the Customers page's Stage filter lists the same people.
    By date, a step skipped counts on the day they went past it.
    """
    joined = joined or []
    paid = funnel_rule.has_real_paid_order()
    if happened is not None:
        # Leads only: uploaded people are not in the funnel either.
        result = await session.execute(select(Customer.stage_timestamps)
                                       .where(food_customer(), messaged_lead()))
        histories = [row or {} for row in result.scalars()]
        counts = {
            str(stage): sum(1 for h in histories
                            if happened.has(periods.when(funnel_rule.reached_at(stage, h))))
            for stage in FUNNEL
        }
    else:
        # One pass in Python on every database (production is SQLite), with
        # the rule the Customers page's Stage filter uses in SQL.
        rows = (await session.execute(
            select(Customer.stage_timestamps, Customer.lead_stage, paid).where(*joined))).all()
        counts = {
            str(stage): sum(1 for times, now, has_paid in rows
                            if funnel_rule.reached(stage, times, now, bool(has_paid)))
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
