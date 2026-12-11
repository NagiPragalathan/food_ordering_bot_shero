"""Admin dashboard: the numbers worth seeing on arrival."""

from __future__ import annotations

from datetime import timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.deps import render, require_admin
from app.core import locale
from app.core.config import settings
from app.db.models import (
    AdminUser,
    Category,
    Cuisine,
    Customer,
    LeadStage,
    MenuItem,
    Order,
    OrderStage,
    PaymentStatus,
)
from app.db.session import get_session
from app.services import ad_spend, payments
from app.services.customers import food_customer
from app.sft import periods

router = APIRouter(tags=["admin"])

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

ACTIVE_ORDER_STAGES = [
    OrderStage.PAID_SLOT_BOOKED,
    OrderStage.SENT_TO_KITCHEN,
    OrderStage.OUT_FOR_DELIVERY,
]


@router.get("/", name="admin_dashboard")
async def dashboard(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    # The header's date range (?range=, or ?range=custom&from=&to=), in this
    # business's timezone. "All time" by default, so the page opens as before.
    rng = dashboard_range(request)
    # What the range counts by (?by=): "converted" (default) counts each funnel
    # step and each conversion on the day it happened; "lead" counts the
    # customers who first messaged in the range, as before. All time is the
    # same either way.
    by = periods.basis(request.query_params.get("by"))
    by_event = by == periods.CONVERTED and (rng.start is not None or rng.end is not None)
    # A paid order counts on the day it was paid; new customers on the day they
    # first messaged.
    paid_on = func.coalesce(Order.paid_at, Order.created_at)
    # Real payments only: one made on the test payment page (Settings: Test
    # payments) charged nobody, so it is no order, revenue or conversion.
    paid = [Order.payment_status == PaymentStatus.PAID, payments.real_payment(),
            *rng.where(paid_on)]
    # The ordering bot's customers only: Shero Food Training's leads who reached
    # it on the shared WhatsApp number are SFT's (services/customers.food_customer).
    joined = [food_customer(), *rng.where(Customer.created_at)]

    paid_orders = await session.scalar(select(func.count(Order.id)).where(*paid))
    # Revenue is what was kept: a part refund comes off its order (a full
    # refund leaves the order Refunded, so it is not counted at all).
    kept = func.coalesce(func.sum(Order.total - func.coalesce(Order.refund_amount, 0)), 0)
    revenue = await session.scalar(select(kept).where(*paid))
    # Refunded: the money given back on real payments, on the day it went back
    # (a refund mirrored from Stripe before 11 Dec has no date: its paid day).
    refunded_on = func.coalesce(Order.refunded_at, paid_on)
    refunded, refunded_orders = (await session.execute(
        select(func.coalesce(func.sum(Order.refund_amount), 0), func.count(Order.id))
        .where(Order.refund_amount > 0, payments.real_payment(), *rng.where(refunded_on))
    )).one()
    # What the paid orders were given off: coupons (SHERO30, SHEROFD...) and
    # loyalty, as each order recorded it.
    discount = await session.scalar(
        select(func.coalesce(func.sum(Order.discount), 0)).where(*paid)
    )
    # The same 30 local days, counted the same way, as the "Last 30 days" range.
    last_30 = periods.resolve("30", tz=settings.report_timezone)
    revenue_30d = await session.scalar(
        select(kept).where(
            Order.payment_status == PaymentStatus.PAID, payments.real_payment(),
            *last_30.where(paid_on)
        )
    )
    customers = await session.scalar(select(func.count(Customer.id)).where(*joined))
    # The leads a Meta ad brought (customers.py tags them "Meta Ad"): what the
    # ad spend bought, so cost per lead divides by these, not by every lead.
    meta_leads = await session.scalar(
        select(func.count(Customer.id)).where(*joined, Customer.lead_source == "Meta Ad"))
    items_live = await session.scalar(
        select(func.count(MenuItem.id)).where(MenuItem.is_available.is_(True))
    )
    cuisine_count = await session.scalar(
        select(func.count(Cuisine.id)).where(Cuisine.is_active.is_(True))
    )
    category_count = await session.scalar(select(func.count(Category.id)))

    # Counted by conversion: the customers with a paid order in the range,
    # whenever they came in. Taken from the orders, so the figure never moves:
    # a stage stamp is rewritten when a customer orders again, a paid order is not.
    # "Converted" is one thing on every page: a customer with a real paid
    # order. (Not the stage stamp: a refunded customer keeps the stamp, and a
    # customer marked paid by hand may have none.)
    real_paid = [Order.payment_status == PaymentStatus.PAID, payments.real_payment()]
    # ...of the customers who came in during the range, how many have paid (whenever).
    has_paid = select(Order.id).where(Order.customer_id == Customer.id, *real_paid).exists()
    cohort_paid = int(await session.scalar(
        select(func.count(Customer.id)).where(*joined, has_paid)) or 0)
    paying = int(await session.scalar(
        select(func.count(func.distinct(Order.customer_id))).where(*paid)) or 0) \
        if by_event else cohort_paid
    funnel = await _funnel_counts(session, joined, rng if by_event else None, converted=paying)
    cuisines_chosen = await _cuisines_chosen(session, joined, has_paid)
    # The card and the funnel's last step are one number. (Not is_converted:
    # a Zoho sync sets that too.)
    converted = next(r["count"] for r in funnel if r["stage"] == str(LeadStage.CONVERTED))
    # This range's buyers by when they first messaged: a lead from November
    # who pays in December is December's sale and November's lead. One row per
    # month they came in (these dates first), with what they paid in the range.
    came_in = []
    if by_event:
        buyer_rows = (await session.execute(
            select(Customer.created_at, func.sum(Order.total - func.coalesce(Order.refund_amount, 0)))
            .join(Order, Order.customer_id == Customer.id).where(*paid)
            .group_by(Customer.id, Customer.created_at))).all()
        zone = ZoneInfo(settings.report_timezone)
        months: dict = {}
        for created, spent in buyer_rows:
            if rng.has(created):
                key, label = (9999, 12), "These dates"
            else:
                local = (created if created.tzinfo else created.replace(tzinfo=timezone.utc)).astimezone(zone)
                key, label = (local.year, local.month), local.strftime("%b %Y")
            row = months.setdefault(key, {"label": label, "buyers": 0, "revenue": Decimal(0),
                                          "new": key == (9999, 12)})
            row["buyers"] += 1
            row["revenue"] += Decimal(spent or 0)
        came_in = [months[k] for k in sorted(months, reverse=True)]
    new_buyers = sum(r["buyers"] for r in came_in if r["new"])
    # Repeat customers: of those who paid in the range, the ones with two or
    # more real paid orders (whenever the others were).
    regulars = (select(Order.customer_id).where(*real_paid)
                .group_by(Order.customer_id).having(func.count(Order.id) >= 2))
    repeat = int(await session.scalar(
        select(func.count(func.distinct(Order.customer_id)))
        .where(*paid, Order.customer_id.in_(regulars))) or 0)

    # "Needs attention" is what is open right now, whatever the range.
    active = await session.execute(
        select(Order)
        .where(Order.stage.in_([str(s) for s in ACTIVE_ORDER_STAGES]))
        .order_by(Order.created_at.desc())
        .limit(8)
    )
    recent = await session.execute(
        select(Order).where(*rng.where(Order.created_at))
        .order_by(Order.created_at.desc()).limit(8)
    )

    # Ad spend, and what a lead and a paid order cost: admins only (spend stays
    # internal). Read live from Meta; None when this business has not set it up.
    # "All time" means since this bot's first customer: Meta's lifetime spend
    # reaches back to campaigns run before the bot existed (SMO India: April),
    # which counted months of spend against a few weeks of customers.
    ads = None
    if current_user.is_admin:
        first = rng.first
        if first is None:
            started = await session.scalar(select(func.min(Customer.created_at)))
            if started is not None:
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                first = started.astimezone(ZoneInfo(settings.report_timezone)).date()
        ads = await ad_spend.spend(first, rng.last)
    costs = None
    if ads is not None and ads.error is None:
        costs = {
            "per_lead": ads.total / meta_leads if meta_leads else None,
            "per_order": ads.total / paid_orders if paid_orders else None,
            # What winning these orders cost in all: the ads plus the discounts
            # the paid orders were given (both for the same dates).
            "marketing": ads.total + Decimal(discount or 0),
        }

    return render(request, "admin/dashboard.html", {
        "current_user": current_user,
        "ads": ads,
        "costs": costs,
        "stats": {
            "paid_orders": int(paid_orders or 0),
            "revenue": Decimal(revenue or 0),
            "discount": Decimal(discount or 0),
            "revenue_30d": Decimal(revenue_30d or 0),
            "refunded": Decimal(refunded or 0),
            "refunded_orders": int(refunded_orders or 0),
            "customers": int(customers or 0),
            "converted": int(converted or 0),
            "cohort_paid": cohort_paid,
            "meta_leads": int(meta_leads or 0),
            "repeat": repeat,
            # Of the leads who came in during the range, the share that has
            # paid (whenever): one group of people over itself, never this
            # range's payers over this range's leads.
            "conversion_rate": round(100 * cohort_paid / customers) if customers else None,
            "items_live": int(items_live or 0),
            "cuisines": int(cuisine_count or 0),
            "categories": int(category_count or 0),
        },
        "funnel": funnel,
        "came_in": came_in,
        "new_buyers": new_buyers,
        "cuisines_chosen": cuisines_chosen,
        "active_orders": list(active.scalars()),
        "recent_orders": list(recent.scalars()),
        "rng": rng,
        "presets": periods.PRESETS,
        "by": by,
        "by_event": by_event,
        "bases": periods.BASES,
        "missing_credentials": settings.missing_credentials(),
        "channel": _channel(),
    })


def _channel() -> dict:
    """This business's WhatsApp number and Gallabox channel, for the banner."""
    digits = "".join(ch for ch in settings.whatsapp_business_number if ch.isdigit())
    return {
        "number": locale.phone_display(digits),
        "chat_url": f"https://wa.me/{digits}" if digits else "",
        "channel_id": settings.gallabox_channel_id.strip(),
    }


def dashboard_range(request: Request) -> periods.Range:
    """The dashboard's date range from the URL, in this business's timezone."""
    q = request.query_params
    return periods.resolve(q.get("range"), q.get("from"), q.get("to"),
                           tz=settings.report_timezone, default="all")


async def _cuisines_chosen(session: AsyncSession, joined: list, has_paid) -> list[dict]:
    """The cuisine each customer chose, among those who first messaged in the
    dashboard's range: how many chose it and how many of them have paid.

    `cuisine_preference` is the latest choice, from the bot's cuisine list or
    the dishes added on the web menu, so a customer counts once, under the
    cuisine they last picked. Those who never picked one come last.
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


async def _funnel_counts(session: AsyncSession, joined: list | None = None,
                         happened: periods.Range | None = None,
                         converted: int | None = None) -> list[dict]:
    """Customers who reached *at least* each stage (spec section 2), among
    those who first messaged inside the dashboard's range (`joined`).

    With `happened` (the "Converted" count-by), each stage instead counts the
    customers who reached it inside that range, whenever they came in - so a
    lead from last month who paid today is today's conversion. `converted`
    is then the Converted step's count, from the paid orders themselves.

    `stage_timestamps` records every stage a customer passed through, so a key
    check is more honest than comparing only their current stage - somebody
    who paid still counts as having reached "Cart Created".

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
        # first (earlier leads converting now, or nobody new that day): then
        # there is no honest percentage to show, and the bar stops at full width.
        share = row["count"] / top * 100 if top else None
        # By conversion date the steps are not one group of people (this
        # month's payers mostly came in earlier), so a "% of the first step"
        # would read as a conversion rate that it is not: counts only.
        row["percent"] = round(share) if share is not None and share <= 100 \
            and happened is None else None
        row["bar"] = min(round(share), 100) if share is not None else (100 if row["count"] else 0)
    return funnel
