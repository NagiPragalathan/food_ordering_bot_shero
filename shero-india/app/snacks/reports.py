"""Sweet & Snacks' figures for the admin page: the dashboard cards, the
drop-off funnel (flow image, G), upcoming deliveries, customers, kitchens and
payouts. Test payments are left out of money figures."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Outlet, SnackCycle, SnackDelivery, SnackSubscription
from app.snacks import content as c
from app.snacks import rules


def _start(day: date, tz) -> datetime:
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc)


async def cards(session: AsyncSession, first: date, last: date, tz) -> dict:
    """The dashboard's numbers for the chosen days (leads and money), and
    how things stand now (plans, deliveries)."""
    since, until = _start(first, tz), _start(last + timedelta(days=1), tz)
    statuses = dict((await session.execute(
        select(SnackSubscription.status, func.count(SnackSubscription.id))
        .group_by(SnackSubscription.status))).all())
    leads = (await session.execute(
        select(func.count(SnackSubscription.id)).where(
            SnackSubscription.created_at >= since, SnackSubscription.created_at < until))).scalar()
    paid = (await session.execute(
        select(func.count(SnackCycle.id), func.coalesce(func.sum(SnackCycle.amount_paid), 0))
        .where(SnackCycle.paid_at >= since, SnackCycle.paid_at < until,
               SnackCycle.test_payment.is_(False)))).one()
    waiting = (await session.execute(
        select(func.count(SnackCycle.id), func.coalesce(func.sum(SnackCycle.total), 0))
        .where(SnackCycle.status == "confirmed", SnackCycle.paid_at.is_(None)))).one()
    today = datetime.now(tz).date()
    upcoming = (await session.execute(
        select(func.count(SnackDelivery.id)).where(
            SnackDelivery.deliver_on >= today, SnackDelivery.deliver_on <= today + timedelta(days=7),
            SnackDelivery.status.in_(("confirmed", "preparing", "out"))))).scalar()
    team = (await session.execute(
        select(func.count(SnackSubscription.id)).where(
            SnackSubscription.needs_team.is_(True),
            SnackSubscription.closed_at.is_(None)))).scalar()
    return {"active": statuses.get("active", 0), "paused": statuses.get("paused", 0),
            "cancelled": statuses.get("cancelled", 0), "signing_up": statuses.get("lead", 0),
            "leads": int(leads or 0), "paid_cycles": int(paid[0] or 0),
            "revenue": rules.money(paid[1] or 0), "waiting": int(waiting[0] or 0),
            "waiting_amount": rules.money(waiting[1] or 0), "upcoming": int(upcoming or 0),
            "team": int(team or 0)}


async def funnel(session: AsyncSession, first: date, last: date, tz) -> list[dict]:
    """G. Drop-off tracking: of the leads that came in on these days, how many
    reached each stage, and how many stopped there."""
    since, until = _start(first, tz), _start(last + timedelta(days=1), tz)
    rows = (await session.execute(
        select(SnackSubscription.stage_times, SnackSubscription.stage).where(
            SnackSubscription.created_at >= since, SnackSubscription.created_at < until))).all()
    reached: Counter = Counter()
    stopped: Counter = Counter()
    for times, stage in rows:
        for key in (times or {}):
            reached[key] += 1
        stopped[stage] += 1
    total = len(rows)
    found = []
    for index, (key, (name, what)) in enumerate(c.STAGES.items(), start=1):
        count = reached.get(key, 0)
        found.append({"step": index, "key": key, "name": name, "what": what, "reached": count,
                      "share": round(100 * count / total) if total else 0,
                      "dropped": stopped.get(key, 0) if key != c.ACTIVE else 0})
    return found


async def upcoming(session: AsyncSession, tz, days: int = 7) -> list[tuple]:
    today = datetime.now(tz).date()
    return list((await session.execute(
        select(SnackDelivery, SnackSubscription)
        .join(SnackSubscription, SnackSubscription.id == SnackDelivery.subscription_id)
        .where(SnackDelivery.deliver_on >= today,
               SnackDelivery.deliver_on <= today + timedelta(days=days),
               SnackDelivery.status != "cancelled")
        .order_by(SnackDelivery.deliver_on, SnackDelivery.time_slot).limit(100))).all())


async def customers(session: AsyncSession, q: str = "") -> list[dict]:
    """Everyone who started Sweet & Snacks, one row per WhatsApp number."""
    query = select(SnackSubscription).order_by(SnackSubscription.created_at.desc())
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(SnackSubscription.customer_name.ilike(like),
                                SnackSubscription.whatsapp_number.ilike(like),
                                SnackSubscription.number.ilike(like.upper())))
    rows = (await session.execute(query.limit(2000))).scalars().all()
    paid = dict((await session.execute(
        select(SnackSubscription.whatsapp_number, func.coalesce(func.sum(SnackCycle.amount_paid), 0))
        .join(SnackCycle, SnackCycle.subscription_id == SnackSubscription.id)
        .where(SnackCycle.paid_at.is_not(None), SnackCycle.test_payment.is_(False))
        .group_by(SnackSubscription.whatsapp_number))).all())
    people: dict[str, dict] = {}
    for sub in rows:
        person = people.setdefault(sub.whatsapp_number, {
            "number": sub.whatsapp_number, "name": sub.customer_name or sub.profile_name or "",
            "email": sub.email or "", "plans": 0, "latest": sub, "statuses": [],
            "consent": False, "paid": rules.money(paid.get(sub.whatsapp_number, 0)),
            "first_seen": sub.created_at})
        person["plans"] += 1
        person["statuses"].append(sub.status)
        person["consent"] = person["consent"] or sub.consent
        person["first_seen"] = min(person["first_seen"], sub.created_at)
    return list(people.values())


async def kitchens(session: AsyncSession, tz) -> list[dict]:
    """Each kitchen and its snack deliveries: due this week, delivered, and
    the subscriptions it serves."""
    today = datetime.now(tz).date()
    outlets = (await session.execute(select(Outlet).order_by(Outlet.name))).scalars().all()
    due = dict((await session.execute(
        select(SnackDelivery.outlet_id, func.count(SnackDelivery.id)).where(
            SnackDelivery.deliver_on >= today, SnackDelivery.deliver_on <= today + timedelta(days=7),
            SnackDelivery.status.in_(("confirmed", "preparing", "out")))
        .group_by(SnackDelivery.outlet_id))).all())
    delivered = dict((await session.execute(
        select(SnackDelivery.outlet_id, func.count(SnackDelivery.id))
        .where(SnackDelivery.status == "delivered").group_by(SnackDelivery.outlet_id))).all())
    plans = dict((await session.execute(
        select(SnackSubscription.outlet_id, func.count(SnackSubscription.id))
        .where(SnackSubscription.status.in_(("active", "paused")))
        .group_by(SnackSubscription.outlet_id))).all())
    found = []
    for outlet in outlets:
        if getattr(outlet, "deleted_at", None) is not None:
            continue
        found.append({"kitchen": outlet, "due": int(due.get(outlet.id, 0)),
                      "delivered": int(delivered.get(outlet.id, 0)),
                      "plans": int(plans.get(outlet.id, 0))})
    found.sort(key=lambda r: (not r["kitchen"].is_active, -r["plans"], -r["due"]))
    return found


async def payouts(session: AsyncSession, first: date, last: date) -> list[dict]:
    """What each kitchen is owed for delivered snack boxes (the packs' PPP)
    whose delivery day is in the range; test orders left out."""
    rows = (await session.execute(
        select(SnackDelivery).where(SnackDelivery.status == "delivered",
                                    SnackDelivery.deliver_on >= first,
                                    SnackDelivery.deliver_on <= last,
                                    SnackDelivery.test.is_(False))
        .order_by(SnackDelivery.deliver_on))).scalars().all()
    by: dict = defaultdict(lambda: {"name": "", "count": 0, "sales": Decimal(0),
                                    "owed": Decimal(0), "deliveries": []})
    for d in rows:
        row = by[d.outlet_id]
        row["name"] = d.outlet_name or "No kitchen"
        row["count"] += 1
        row["sales"] += d.amount or 0
        row["owed"] += d.kitchen_amount or 0
        row["deliveries"].append(d)
    return sorted(({**v, "outlet_id": k, "sales": rules.money(v["sales"]),
                    "owed": rules.money(v["owed"])} for k, v in by.items()),
                  key=lambda r: -r["owed"])
