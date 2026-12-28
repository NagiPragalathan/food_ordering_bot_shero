"""Party Orders' own loyalty: points earned on paid party orders, spent on the
next one. Separate from SMO's loyalty (services/loyalty.py), as the owner
asked (16 Dec 2026), and OFF until an admin sets its rules and switches it on.

The rules are one setting (PARTY_LOYALTY). The points are the party orders'
own timeline: a PartyEvent of kind "loyalty" with data {"points": +n or -n,
"why": earned / used / adjusted}, so every change is on the order it belongs
to, and a customer's balance is the sum of theirs (by WhatsApp number).

Spending them: the review step lists "Use your points" with the offers, under
the code POINTS (one offer per order: points or a coupon). It takes off what
the points are worth, up to a share of the dishes and a cap. The points are
taken when the order is paid, and points are earned on what was paid for the
dishes, so nothing moves for an order that is never paid.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal

from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import AppSetting, DiscountType, PartyEvent, PartyOrder
from app.party import orders, rules
from app.party.offers import POINTS, PartyOffer, held

log = get_logger(__name__)

KEY = "PARTY_LOYALTY"
KIND = "loyalty"
EARNED, USED, ADJUSTED = "earned", "used", "adjusted"


class LoyaltyError(ValueError):
    """Rules or an adjustment the admin cannot save, worded for them."""


class Policy(BaseModel):
    enabled: bool = False
    name: str = Field("Party Rewards", min_length=1, max_length=60)
    # Earning: points per 1 (dollar / rupee) paid for the dishes, from a
    # minimum, plus a bonus on a customer's first paid party order.
    points_per_currency: Decimal = Field(Decimal("1"), ge=0, le=1000)
    minimum_earn_subtotal: Decimal = Field(Decimal("0"), ge=0, le=Decimal("100000000"))
    first_order_bonus: int = Field(0, ge=0, le=1000000)
    # Spending: what one point takes off, the fewest that can be used, and
    # the most that comes off one order (a share of the dishes, and an amount;
    # 0 = no fixed cap).
    point_value: Decimal = Field(Decimal("0.01"), gt=0, le=1000)
    minimum_redeem_points: int = Field(100, ge=1, le=100000000)
    maximum_redeem_percent: Decimal = Field(Decimal("10"), gt=0, le=100)
    maximum_redeem_amount: Decimal = Field(Decimal("0"), ge=0, le=Decimal("100000000"))

    @model_validator(mode="after")
    def _consistent(self):
        for value in (self.points_per_currency, self.minimum_earn_subtotal, self.point_value,
                      self.maximum_redeem_percent, self.maximum_redeem_amount):
            if not value.is_finite():
                raise ValueError("use a plain number")
        return self


# A rupee programme for India, about the same ~1% back as the dollar one: a
# point per Rs 10 of dishes, worth Rs 0.10.
RUPEE_DEFAULTS = {"points_per_currency": Decimal("0.1"), "point_value": Decimal("0.10"),
                  "minimum_earn_subtotal": Decimal("1000")}


def default_policy() -> Policy:
    if (settings.currency or "").upper() == "INR":
        return Policy(**RUPEE_DEFAULTS)
    return Policy(minimum_earn_subtotal=Decimal("50"))


def readable(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        where = ".".join(str(p) for p in error.get("loc", ()) if p != "__root__")
        message = str(error.get("msg", "")).removeprefix("Value error, ")
        parts.append(f"{where.replace('_', ' ')}: {message}" if where else message)
    return "; ".join(parts)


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
        select(AppSetting).where(AppSetting.key == KEY).with_for_update())).scalar_one_or_none()
    if row is None:
        row = AppSetting(key=KEY, is_secret=False)
        session.add(row)
    row.value, row.updated_by = rules_.model_dump_json(), actor
    await session.flush()
    return rules_


# --- the ledger -------------------------------------------------------------------
def _points(event: PartyEvent) -> int:
    try:
        return int((event.data or {}).get("points") or 0)
    except (TypeError, ValueError):
        return 0


async def entries(session: AsyncSession, number: str | None = None,
                  limit: int | None = None) -> list[tuple[PartyEvent, PartyOrder]]:
    """Point changes, newest first: one customer's, or everyone's."""
    query = (select(PartyEvent, PartyOrder).join(PartyOrder, PartyOrder.id == PartyEvent.party_id)
             .where(PartyEvent.kind == KIND).order_by(PartyEvent.at.desc()))
    if number:
        query = query.where(PartyOrder.whatsapp_number == orders.digits(number))
    if limit:
        query = query.limit(limit)
    return list((await session.execute(query)).all())


async def balances(session: AsyncSession) -> dict[str, dict]:
    """Every customer's points: {number: {"balance", "earned", "used"}}."""
    found: dict[str, dict] = {}
    for event, order in await entries(session):
        one = found.setdefault(order.whatsapp_number, {"balance": 0, "earned": 0, "used": 0})
        points = _points(event)
        one["balance"] += points
        if points > 0:
            one["earned"] += points
        else:
            one["used"] -= points
    return found


async def balance(session: AsyncSession, number: str) -> int:
    return sum(_points(event) for event, _ in await entries(session, number))


def worth(rules_: Policy, points: int) -> Decimal:
    return rules.money(Decimal(points) * rules_.point_value)


def points_for(rules_: Policy, amount: Decimal) -> int:
    """The points an amount off takes (a part point is a whole one)."""
    return math.ceil(Decimal(str(amount)) / rules_.point_value) if amount > 0 else 0


async def _held_elsewhere(session: AsyncSession, rules_: Policy, order: PartyOrder) -> int:
    """Points this customer's other orders are waiting to use (Pay Now open)."""
    now = datetime.now(timezone.utc)
    discounts = (await session.execute(
        select(PartyOrder.discount).where(
            PartyOrder.whatsapp_number == order.whatsapp_number, PartyOrder.id != order.id,
            PartyOrder.promo_code == POINTS, PartyOrder.discount > 0, held(now)))).scalars()
    return sum(points_for(rules_, d) for d in discounts)


async def available(session: AsyncSession, order: PartyOrder,
                    rules_: Policy | None = None) -> int:
    rules_ = rules_ or await policy(session)
    have = await balance(session, order.whatsapp_number)
    return max(0, have - await _held_elsewhere(session, rules_, order))


def cap(rules_: Policy, dish_total: Decimal) -> Decimal:
    """The most points may take off dishes worth this much."""
    most = rules.money(Decimal(str(dish_total)) * rules_.maximum_redeem_percent / 100)
    if rules_.maximum_redeem_amount > 0:
        most = min(most, rules.money(rules_.maximum_redeem_amount))
    return most


async def points_offer(session: AsyncSession, order: PartyOrder,
                       rules_: Policy | None = None) -> PartyOffer | None:
    """The customer's points as an offer for this order, or None when the
    programme is off or they have too few."""
    rules_ = rules_ or await policy(session)
    if not rules_.enabled:
        return None
    points = await available(session, order, rules_)
    if points < rules_.minimum_redeem_points:
        return None
    dishes = rules.subtotal(order)
    amount = min(worth(rules_, points), cap(rules_, dishes)) if dishes > 0 else worth(rules_,
                                                                                         points)
    # A whole number of points: what they take off is what they are worth.
    used = int((amount / rules_.point_value).to_integral_value(rounding=ROUND_FLOOR))
    amount = worth(rules_, used)
    if used < rules_.minimum_redeem_points or amount <= 0:
        return None
    # Built, not validated: POINTS is the one code an admin's offer may not have.
    return PartyOffer.model_construct(
        id=POINTS.lower(), code=POINTS, title=f"Use {used:,} {rules_.name} points",
        tag="YOUR POINTS", discount_type=DiscountType.FLAT, discount_value=amount,
        max_discount=None, min_order=Decimal("0"), usage_limit=None, per_customer_limit=None,
        first_order_only=False, starts_on=None, ends_on=None, listed=True, is_active=True,
        created_by="", created_at=None,
        description=f"You have {points:,} points; each is worth {rules.show(rules_.point_value)}.")


async def _entry(session: AsyncSession, order: PartyOrder, points: int, why: str,
                 detail: str, **data) -> None:
    await orders.event(session, order, KIND, detail,
                       data={"points": int(points), "why": why, **data})


async def _done(session: AsyncSession, order: PartyOrder, why: str) -> bool:
    found = (await session.execute(
        select(PartyEvent.data).where(PartyEvent.party_id == order.id,
                                      PartyEvent.kind == KIND))).scalars()
    return any((data or {}).get("why") == why for data in found)


async def on_paid(session: AsyncSession, order: PartyOrder) -> None:
    """The order is paid: take the points it used, and give the points it
    earned (once each, whichever way the payment arrived)."""
    rules_ = await policy(session)
    if order.promo_code == POINTS and order.discount > 0 and not await _done(session, order, USED):
        spent = min(points_for(rules_, order.discount),
                    max(0, await balance(session, order.whatsapp_number)))
        if spent:
            await _entry(session, order, -spent, USED,
                         f"{spent:,} points used: {rules.show(order.discount)} off")
    if not rules_.enabled or await _done(session, order, EARNED):
        return
    food = max(Decimal("0"), rules.money(order.dish_total) - rules.money(order.discount))
    if food < rules_.minimum_earn_subtotal:
        return
    earned = int((food * rules_.points_per_currency).to_integral_value(rounding=ROUND_FLOOR))
    first = not await session.scalar(
        select(func.count(PartyOrder.id)).where(
            PartyOrder.whatsapp_number == order.whatsapp_number,
            PartyOrder.paid_at.is_not(None), PartyOrder.id != order.id))
    bonus = rules_.first_order_bonus if first else 0
    if earned + bonus > 0:
        await _entry(session, order, earned + bonus, EARNED,
                     f"{earned + bonus:,} points earned"
                     + (f" (with a first-order bonus of {bonus:,})" if bonus else ""))
        log.info("party_points_earned", number=order.number, points=earned + bonus)


async def adjust(session: AsyncSession, number: str, points: int, note: str, actor: str) -> int:
    """An admin adds or takes points by hand: on the customer's latest party
    order's timeline. The new balance."""
    number = orders.digits(number)
    if not points:
        raise LoyaltyError("Enter the points to add (or take off, with a minus).")
    if not (note or "").strip():
        raise LoyaltyError("Say why, so the timeline shows it.")
    latest = (await session.execute(
        select(PartyOrder).where(PartyOrder.whatsapp_number == number)
        .order_by(PartyOrder.created_at.desc()).limit(1))).scalars().first()
    if latest is None:
        raise LoyaltyError("No party order from that WhatsApp number.")
    have = await balance(session, number)
    if have + points < 0:
        raise LoyaltyError(f"They have {have:,} points: no more than that can be taken off.")
    await _entry(session, latest, points, ADJUSTED,
                 f"{points:+,} points by {actor}: {note.strip()[:200]}", by=actor)
    return have + points

