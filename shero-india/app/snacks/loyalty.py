"""Sweet & Snacks' own loyalty points (SNACKS_LOYALTY), off until switched on.

The same rules as Party Orders' (app/party/loyalty.py Policy): points per
rupee paid for the snacks, from a minimum, a first-order bonus; points used
on the Review Plan step, worth point_value each, up to a share of the
snacks. The ledger is the timeline: a SnackEvent of kind "loyalty" with
{"points": +n or -n}, by WhatsApp number across their plans.
"""

from __future__ import annotations

import math
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting, SnackCycle, SnackEvent, SnackSubscription
from app.party.loyalty import RUPEE_DEFAULTS, LoyaltyError, Policy, readable
from app.snacks import rules, subs

KEY = "SNACKS_LOYALTY"
KIND = "loyalty"
EARNED, USED, ADJUSTED = "earned", "used", "adjusted"
__all__ = ["LoyaltyError", "Policy"]


def default_policy() -> Policy:
    return Policy(name="Snack Rewards", **RUPEE_DEFAULTS)


async def policy(session: AsyncSession) -> Policy:
    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()
    if row is None or not row.value:
        return default_policy()
    try:
        return Policy.model_validate_json(row.value)
    except ValidationError:
        return default_policy()


async def save_policy(session: AsyncSession, data: dict, actor: str) -> Policy:
    try:
        rules_ = Policy.model_validate(data)
    except ValidationError as exc:
        raise LoyaltyError(readable(exc)) from None
    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()
    if row is None:
        row = AppSetting(key=KEY, is_secret=False)
        session.add(row)
    row.value, row.updated_by = rules_.model_dump_json(), actor
    await session.flush()
    return rules_


def _points(event: SnackEvent) -> int:
    try:
        return int((event.data or {}).get("points") or 0)
    except (TypeError, ValueError):
        return 0


async def entries(session: AsyncSession, number: str | None = None,
                  limit: int = 200) -> list[tuple[SnackEvent, SnackSubscription]]:
    query = (select(SnackEvent, SnackSubscription)
             .join(SnackSubscription, SnackSubscription.id == SnackEvent.subscription_id)
             .where(SnackEvent.kind == KIND))
    if number:
        query = query.where(SnackSubscription.whatsapp_number == subs.digits(number))
    return list((await session.execute(query.order_by(SnackEvent.at.desc()).limit(limit))).all())


async def balance(session: AsyncSession, number: str) -> int:
    return sum(_points(e) for e, _ in await entries(session, number, limit=10000))


async def balances(session: AsyncSession) -> dict[str, dict]:
    """{number: {"points", "name"}} for everyone with points."""
    found: dict[str, dict] = {}
    for event, sub in await entries(session, limit=100000):
        row = found.setdefault(sub.whatsapp_number,
                               {"points": 0, "name": sub.customer_name or sub.profile_name or ""})
        row["points"] += _points(event)
    return found


def worth(rules_: Policy, points: int) -> Decimal:
    return rules.money(Decimal(points) * rules_.point_value)


def points_for(rules_: Policy, amount: Decimal) -> int:
    return math.ceil(Decimal(str(amount)) / rules_.point_value) if amount > 0 else 0


def cap(rules_: Policy, snacks: Decimal) -> Decimal:
    most = rules.money(snacks * rules_.maximum_redeem_percent / 100)
    if rules_.maximum_redeem_amount:
        most = min(most, rules.money(rules_.maximum_redeem_amount))
    return max(most, Decimal(0))


async def points_offer(session: AsyncSession, sub: SnackSubscription,
                       snacks: Decimal) -> tuple[int, Decimal]:
    """(points, their worth) this cycle can use: none when off or too few."""
    rules_ = await policy(session)
    if not rules_.enabled:
        return 0, Decimal(0)
    have = await balance(session, sub.whatsapp_number)
    if have < rules_.minimum_redeem_points:
        return 0, Decimal(0)
    amount = min(worth(rules_, have), cap(rules_, snacks))
    if amount <= 0:
        return 0, Decimal(0)
    return min(have, points_for(rules_, amount)), amount


async def _entry(session: AsyncSession, sub: SnackSubscription, points: int, why: str,
                 detail: str, **data) -> None:
    await subs.event(session, sub, KIND, detail, data={"points": points, "why": why, **data})


async def on_paid(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle) -> None:
    """A paid cycle: the points it used are taken, the points it earned given."""
    rules_ = await policy(session)
    if cycle.points_used:
        await _entry(session, sub, -cycle.points_used, USED,
                     f"Used {cycle.points_used:,} points on cycle {cycle.seq}", cycle=cycle.seq)
    if not rules_.enabled:
        return
    snacks = rules.money(cycle.subtotal - cycle.plan_discount - cycle.discount
                         - cycle.points_value)
    if snacks < rules_.minimum_earn_subtotal:
        return
    earned = int(snacks * rules_.points_per_currency)
    paid_before = (await session.execute(
        select(func.count(SnackCycle.id)).join(
            SnackSubscription, SnackSubscription.id == SnackCycle.subscription_id)
        .where(SnackSubscription.whatsapp_number == sub.whatsapp_number,
               SnackCycle.paid_at.is_not(None), SnackCycle.id != cycle.id))).scalar()
    if not paid_before and rules_.first_order_bonus:
        earned += rules_.first_order_bonus
    if earned > 0:
        await _entry(session, sub, earned, EARNED,
                     f"Earned {earned:,} points on cycle {cycle.seq}", cycle=cycle.seq)


async def adjust(session: AsyncSession, number: str, points: int, note: str, actor: str) -> int:
    number = subs.digits(number)
    if not points:
        raise LoyaltyError("Enter the points to add (or take off, with a minus).")
    if not (note or "").strip():
        raise LoyaltyError("Say why, so the timeline shows it.")
    plans = await subs.plans_of(session, number)
    if not plans:
        raise LoyaltyError("No Sweet & Snacks customer with that WhatsApp number.")
    have = await balance(session, number)
    if have + points < 0:
        raise LoyaltyError(f"They have {have:,} points: no more than that can be taken off.")
    await _entry(session, plans[0], points, ADJUSTED,
                 f"{points:+,} points by {actor}: {note.strip()[:200]}", by=actor)
    return have + points
