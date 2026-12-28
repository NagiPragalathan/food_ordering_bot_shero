"""Sweet & Snacks' own coupon codes (SNACKS_OFFERS).

The same offer as Party Orders' (app/party/offers.py PartyOffer: percent,
flat or free delivery; a minimum; dates; an overall and a per-customer
limit; first order only), kept apart: a snacks code works on snacks only.
It takes its discount off a cycle's snacks after the subscription discount.

A use is counted from cycles: a paid one with the code, or an unpaid one
whose payment link is still open.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting, DiscountType, SnackCycle, SnackSubscription
from app.party.offers import OfferError, PartyOffer, readable
from app.services import promotions
from app.snacks import rules

KEY = "SNACKS_OFFERS"
TYPES = {DiscountType.PERCENT: "Percent off the snacks", DiscountType.FLAT: "Amount off the snacks",
         DiscountType.FREE_DELIVERY: "Free delivery"}
__all__ = ["OfferError", "PartyOffer"]


async def _row(session: AsyncSession) -> AppSetting | None:
    return (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()


def parse(raw: str | None) -> list[PartyOffer]:
    try:
        items = json.loads(raw) if (raw or "").strip() else []
    except ValueError:
        return []
    found = []
    for item in items if isinstance(items, list) else []:
        try:
            found.append(PartyOffer.model_validate(item))
        except ValidationError:
            continue
    return found


async def load(session: AsyncSession) -> list[PartyOffer]:
    row = await _row(session)
    return parse(row.value if row else None)


async def _store(session: AsyncSession, offers: list[PartyOffer], actor: str) -> None:
    row = await _row(session)
    if row is None:
        row = AppSetting(key=KEY, is_secret=False)
        session.add(row)
    row.value = json.dumps([o.model_dump(mode="json") for o in offers])
    row.updated_by = actor
    await session.flush()


async def save(session: AsyncSession, data: dict, actor: str, offer_id: str = "") -> PartyOffer:
    offers = await load(session)
    old = next((o for o in offers if o.id == offer_id), None) if offer_id else None
    if offer_id and old is None:
        raise OfferError("That offer is no longer there.")
    try:
        offer = PartyOffer.model_validate({
            **data, "id": old.id if old else uuid.uuid4().hex[:12],
            "created_by": old.created_by if old else actor,
            "created_at": old.created_at if old else datetime.now(timezone.utc)})
    except ValidationError as exc:
        raise OfferError(readable(exc)) from None
    if any(o.code == offer.code and o.id != offer.id for o in offers):
        raise OfferError(f"Another snacks offer already has the code {offer.code}.")
    offers = [offer if o.id == offer.id else o for o in offers] if old else [*offers, offer]
    await _store(session, offers, actor)
    return offer


async def set_active(session: AsyncSession, offer_id: str, active: bool, actor: str) -> PartyOffer:
    offers = await load(session)
    offer = next((o for o in offers if o.id == offer_id), None)
    if offer is None:
        raise OfferError("That offer is no longer there.")
    offer.is_active = active
    await _store(session, offers, actor)
    return offer


async def delete(session: AsyncSession, offer_id: str, actor: str) -> PartyOffer:
    offers = await load(session)
    offer = next((o for o in offers if o.id == offer_id), None)
    if offer is None:
        raise OfferError("That offer is no longer there.")
    await _store(session, [o for o in offers if o.id != offer_id], actor)
    return offer


async def find(session: AsyncSession, code: str | None) -> PartyOffer | None:
    cleaned = promotions.normalize_code(code)
    if not cleaned:
        return None
    return next((o for o in await load(session) if o.code == cleaned), None)


# --- uses and the discount ------------------------------------------------------------
def _held():
    now = datetime.now(timezone.utc)
    return or_(SnackCycle.paid_at.is_not(None),
               and_(SnackCycle.payment_status == "link_sent",
                    SnackCycle.payment_link_expires_at > now))


async def used(session: AsyncSession, code: str, *, number: str | None = None,
               leave_out=None) -> int:
    query = select(func.count(SnackCycle.id)).where(SnackCycle.promo_code == code, _held())
    if number:
        query = query.join(SnackSubscription,
                           SnackSubscription.id == SnackCycle.subscription_id).where(
            SnackSubscription.whatsapp_number == number)
    if leave_out is not None:
        query = query.where(SnackCycle.id != leave_out)
    return int((await session.execute(query)).scalar() or 0)


async def usage(session: AsyncSession) -> dict[str, dict]:
    """{code: {"uses": n, "discount": total}} from paid cycles."""
    rows = (await session.execute(
        select(SnackCycle.promo_code, func.count(SnackCycle.id), func.sum(SnackCycle.discount))
        .where(SnackCycle.promo_code.is_not(None), SnackCycle.paid_at.is_not(None))
        .group_by(SnackCycle.promo_code))).all()
    return {code: {"uses": int(n or 0), "discount": rules.money(total or 0)}
            for code, n, total in rows}


async def check(session: AsyncSession, offer: PartyOffer, sub: SnackSubscription,
                snacks_total: Decimal, *, cycle: SnackCycle | None = None) -> str | None:
    """Why this code doesn't apply now, or None when it does."""
    today = date.today()
    if not offer.is_active:
        return "This code is paused."
    if offer.starts_on and today < offer.starts_on:
        return f"This code starts on {offer.starts_on:%d %b}."
    if offer.ends_on and today > offer.ends_on:
        return "This code has ended."
    if offer.min_order and snacks_total < offer.min_order:
        return f"This code needs {rules.show(offer.min_order)} of snacks."
    leave = cycle.id if cycle is not None and cycle.id else None
    if offer.usage_limit and await used(session, offer.code, leave_out=leave) >= offer.usage_limit:
        return "This code has been fully used."
    if offer.per_customer_limit and await used(
            session, offer.code, number=sub.whatsapp_number,
            leave_out=leave) >= offer.per_customer_limit:
        return "You've already used this code."
    if offer.first_order_only:
        paid = (await session.execute(
            select(func.count(SnackCycle.id)).join(
                SnackSubscription, SnackSubscription.id == SnackCycle.subscription_id)
            .where(SnackSubscription.whatsapp_number == sub.whatsapp_number,
                   SnackCycle.paid_at.is_not(None)))).scalar()
        if paid:
            return "This code is for a first order only."
    return None


def discount(offer: PartyOffer, snacks_total: Decimal) -> tuple[Decimal, bool]:
    """(the amount off the snacks, free delivery?)."""
    if offer.discount_type == DiscountType.FREE_DELIVERY:
        return Decimal(0), True
    value = rules.money(offer.discount_value)
    if offer.discount_type == DiscountType.PERCENT:
        off = rules.money(snacks_total * value / 100)
        if offer.max_discount:
            off = min(off, rules.money(offer.max_discount))
    else:
        off = value
    return min(off, rules.money(snacks_total)), False


def headline(offer: PartyOffer) -> str:
    return promotions.headline(offer)


def status(offer: PartyOffer, today: date, uses: int = 0) -> str:
    return promotions.status(offer, today=today, used=uses)
