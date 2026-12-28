"""A Sweet & Snacks lead or subscription: creating one, its numbers, its
timeline, its funnel stage, its cycles and deliveries, and the team's tasks."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Customer, PartyOrder, SnackCycle, SnackDelivery, SnackEvent, SnackSubscription
from app.snacks import content as c

log = get_logger(__name__)

DETAIL_MAX = 800
# The first numbers: SNS-10001 and SNS-O-2001 (the flow image's SNS-10025,
# SNS-O-2043).
FIRST_SUBSCRIPTION, FIRST_DELIVERY = 10001, 2001


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(when: datetime | None) -> datetime | None:
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def digits(number: str | None) -> str:
    return "".join(ch for ch in (number or "") if ch.isdigit())


def today(cfg) -> "datetime.date":
    return now().astimezone(cfg.tz).date()


async def _next_seq(session: AsyncSession, column, first: int) -> int:
    top = (await session.execute(select(func.max(column)))).scalar()
    return max(int(top or 0) + 1, first)


async def current(session: AsyncSession, number: str) -> SnackSubscription | None:
    """The lead or plan this number is working on: an active or paused plan
    first, else their newest open lead."""
    number = digits(number)
    if not number:
        return None
    rows = (await session.execute(
        select(SnackSubscription).where(SnackSubscription.whatsapp_number == number,
                                        SnackSubscription.closed_at.is_(None))
        .order_by(SnackSubscription.created_at.desc()).limit(10))).scalars().all()
    for status in ("active", "paused", "lead"):
        found = next((s for s in rows if s.status == status), None)
        if found is not None:
            return found
    return None


async def plans_of(session: AsyncSession, number: str) -> list[SnackSubscription]:
    return list((await session.execute(
        select(SnackSubscription).where(SnackSubscription.whatsapp_number == digits(number))
        .order_by(SnackSubscription.created_at.desc()))).scalars())


async def by_token(session: AsyncSession, token: str, *,
                   lock: bool = False) -> SnackSubscription | None:
    if not token or len(token) > 40:
        return None
    query = select(SnackSubscription).where(SnackSubscription.token == token)
    if lock:
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


async def by_number(session: AsyncSession, number: str) -> SnackSubscription | None:
    return (await session.execute(select(SnackSubscription).where(
        SnackSubscription.number == (number or "").strip().upper()))).scalar_one_or_none()


async def create(session: AsyncSession, number: str, *, profile_name: str | None = None,
                 entry: str = "keyword", source: str = "WhatsApp") -> SnackSubscription:
    """A new lead. A name we already have for this number is carried over."""
    number = digits(number)
    name, email = await _known(session, number)
    for _ in range(5):
        seq = await _next_seq(session, SnackSubscription.seq, FIRST_SUBSCRIPTION)
        sub = SnackSubscription(
            seq=seq, number=f"SNS-{seq}", token=secrets.token_urlsafe(18)[:24],
            whatsapp_number=number, customer_name=name, email=email,
            profile_name=" ".join((profile_name or "").split())[:120] or None,
            source=source[:60], entry_source=entry[:30], stage=c.START, step=c.IDLE,
            stage_times={c.START: now().isoformat()}, status="lead",
            currency=settings.currency.upper(), items=[], interests={}, weeks=[],
            last_activity_at=now())
        try:
            async with session.begin_nested():
                session.add(sub)
                await session.flush()
            break
        except IntegrityError:
            continue                     # two leads at once took the same number: retry
    else:
        raise RuntimeError("could not number a new Sweet & Snacks lead")
    await event(session, sub, "stage", f"New lead from {source} ({entry})",
                data={"to": c.START, "entry": entry})
    log.info("snacks_lead_created", number=sub.number, number_tail=number[-4:])
    return sub


async def _known(session: AsyncSession, number: str) -> tuple[str | None, str | None]:
    for model in (SnackSubscription, PartyOrder):
        earlier = (await session.execute(
            select(model).where(model.whatsapp_number == number,
                                model.customer_name.is_not(None))
            .order_by(model.created_at.desc()).limit(1))).scalars().first()
        if earlier is not None:
            return earlier.customer_name, earlier.email
    customer = (await session.execute(
        select(Customer).where(Customer.whatsapp_number == number))).scalars().first()
    if customer is not None and customer.name:
        return customer.name, customer.email
    return None, None


_last_stamp: list[datetime] = []


def _stamp() -> datetime:
    at = now()
    if _last_stamp and at <= _last_stamp[0] and _last_stamp[0] - at < timedelta(seconds=5):
        at = _last_stamp[0] + timedelta(microseconds=1)
    _last_stamp[:] = [at]
    return at


async def event(session: AsyncSession, sub: SnackSubscription, kind: str, detail: str = "", *,
                data: dict | None = None) -> SnackEvent:
    row = SnackEvent(subscription_id=sub.id, at=_stamp(), kind=kind, stage=sub.stage,
                     detail=(detail or "")[:DETAIL_MAX], data=data or {})
    session.add(row)
    return row


async def timeline(session: AsyncSession, sub: SnackSubscription,
                   limit: int = 200) -> list[SnackEvent]:
    return list((await session.execute(
        select(SnackEvent).where(SnackEvent.subscription_id == sub.id)
        .order_by(SnackEvent.at.desc()).limit(limit))).scalars())


def touch(sub: SnackSubscription) -> None:
    sub.last_activity_at = now()


async def move(session: AsyncSession, sub: SnackSubscription, stage: str, why: str = "", *,
               forward_only: bool = True) -> bool:
    """Put the lead in `stage` of the funnel; False when nothing changed.
    By default only forward: the funnel counts how far each lead got."""
    if sub.stage == stage:
        return False
    if forward_only and c.FUNNEL.index(stage) < c.FUNNEL.index(sub.stage):
        return False
    before = sub.stage
    sub.stage = stage
    times = dict(sub.stage_times or {})
    times.setdefault(stage, now().isoformat())
    sub.stage_times = times
    await event(session, sub, "stage",
                f"{c.stage_name(before)} → {c.stage_name(stage)}" + (f": {why}" if why else ""),
                data={"from": before, "to": stage})
    return True


async def need_team(session: AsyncSession, sub: SnackSubscription, reason: str) -> bool:
    if sub.needs_team:
        return False
    sub.needs_team = True
    sub.team_reason = reason[:300]
    sub.team_since = now()
    await event(session, sub, "team", f"For the team: {reason}", data={"task": True})
    return True


async def resolve(session: AsyncSession, sub: SnackSubscription, outcome: str, *, by: str) -> None:
    if not sub.needs_team:
        return
    sub.needs_team = False
    sub.team_reason = None
    sub.team_since = None
    await event(session, sub, "team", f"Task closed by {by}: {outcome}")


async def close(session: AsyncSession, sub: SnackSubscription, reason: str, *,
                by: str = "the bot") -> None:
    if sub.closed_at is not None:
        return
    sub.closed_at = now()
    sub.closed_reason = reason[:120]
    if sub.status == "lead":
        sub.status = "closed"
    sub.step = c.DONE
    sub.needs_team = False
    sub.with_team = False
    await event(session, sub, "closed", f"Closed by {by}: {reason}")


def first(sub: SnackSubscription) -> str:
    return c.first_name(sub.customer_name or sub.profile_name)


def label(sub: SnackSubscription) -> str:
    return (f"{sub.customer_name or sub.profile_name or 'Unknown'} "
            f"(***{sub.whatsapp_number[-4:]})")


def place(sub: SnackSubscription) -> str:
    """"Chennai, Tamil Nadu 600001"."""
    town = ", ".join(p for p in (sub.city, sub.state) if p)
    return " ".join(p for p in (town, sub.postal_code or "") if p)


def plan_text(sub: SnackSubscription) -> str:
    """"Monthly (3 deliveries)", "Every 15 Days (2 deliveries)", "One-time order"."""
    if sub.kind == c.ONE_TIME:
        return "One-time order"
    if not sub.plan:
        return "Not chosen yet"
    name = "Monthly" if sub.plan == c.MONTHLY else c.PLANS.get(sub.plan, sub.plan)
    n = sub.deliveries_per_cycle or 0
    return f"{name} ({n} deliveries)" if n else name


async def note_interest(session: AsyncSession, sub: SnackSubscription, *,
                        category: str | None = None, product: str | None = None) -> None:
    """CRM "Category Interest" and "Product Viewed"."""
    seen = dict(sub.interests or {})
    changed = False
    for key, value in (("categories", category), ("viewed", product)):
        if value:
            values = list(seen.get(key) or [])
            if value not in values:
                values.append(value)
                seen[key] = values[-30:]
                changed = True
    if changed:
        sub.interests = seen


# --- cycles and deliveries -----------------------------------------------------------
async def cycles(session: AsyncSession, sub: SnackSubscription) -> list[SnackCycle]:
    return list((await session.execute(
        select(SnackCycle).where(SnackCycle.subscription_id == sub.id)
        .order_by(SnackCycle.seq))).scalars())


async def open_cycle(session: AsyncSession, sub: SnackSubscription) -> SnackCycle | None:
    """The cycle still to be paid for (draft, review or confirmed), if any."""
    return (await session.execute(
        select(SnackCycle).where(SnackCycle.subscription_id == sub.id,
                                 SnackCycle.status.in_(("draft", "review", "confirmed")))
        .order_by(SnackCycle.seq.desc()).limit(1))).scalars().first()


async def last_cycle(session: AsyncSession, sub: SnackSubscription) -> SnackCycle | None:
    return (await session.execute(
        select(SnackCycle).where(SnackCycle.subscription_id == sub.id)
        .order_by(SnackCycle.seq.desc()).limit(1))).scalars().first()


async def cycle_by_link(session: AsyncSession, link_id: str) -> SnackCycle | None:
    if not link_id:
        return None
    return (await session.execute(
        select(SnackCycle).where(SnackCycle.payment_link_id == link_id))).scalars().first()


async def deliveries(session: AsyncSession, sub: SnackSubscription, *,
                     cycle: SnackCycle | None = None) -> list[SnackDelivery]:
    query = select(SnackDelivery).where(SnackDelivery.subscription_id == sub.id)
    if cycle is not None:
        query = query.where(SnackDelivery.cycle_id == cycle.id)
    return list((await session.execute(query.order_by(SnackDelivery.deliver_on))).scalars())


async def new_delivery_seq(session: AsyncSession) -> int:
    return await _next_seq(session, SnackDelivery.seq, FIRST_DELIVERY)
