"""Party Orders' own offers: coupon codes for party orders only.

The owner's ask (16 Dec 2026): Party Orders is a business of its own, with its
own Offers page, so its codes are its own too. A party code is not an SMO code:
it works on a party order and nowhere else, and an SMO code does not work on a
party order. They are kept as one setting (PARTY_OFFERS), so no table changes.

An offer has the same fields and the same money rules as an SMO promotion
(services/promotions.py): percent (capped or not), flat, or free delivery;
a minimum order; dates; an overall limit and a per-customer one; first order
only. promotions.discount_for / amount_problem / headline read an offer as
they read a promotion, so the bill is worked out the same way.

A use is counted from party orders, never from a counter: a paid order that
took something off with the code, plus an unpaid one whose Pay Now is still
open (so the last use of a limited code cannot go to two people at once).
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting, DiscountType, PartyOrder
from app.party import rules
from app.services import promotions
from app.services.promotions import PromoError

KEY = "PARTY_OFFERS"
# The code the customer's loyalty points go under (app/party/loyalty.py): no
# offer may take it.
POINTS = "POINTS"
TYPES = {DiscountType.PERCENT: "Percent off the dishes", DiscountType.FLAT: "Amount off the dishes",
         DiscountType.FREE_DELIVERY: "Free delivery"}


class OfferError(ValueError):
    """An offer the admin cannot save, worded for them."""


class PartyOffer(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    code: str
    title: str = Field(min_length=1, max_length=120)
    tag: str = Field("", max_length=40)
    description: str = Field("", max_length=400)
    discount_type: DiscountType = DiscountType.PERCENT
    discount_value: Decimal = Field(Decimal("0"), ge=0, le=Decimal("1000000"))
    max_discount: Decimal | None = Field(None, ge=0, le=Decimal("1000000"))
    min_order: Decimal = Field(Decimal("0"), ge=0, le=Decimal("100000000"))
    usage_limit: int | None = Field(None, ge=1, le=1000000)
    per_customer_limit: int | None = Field(None, ge=1, le=1000)
    first_order_only: bool = False
    starts_on: date | None = None
    ends_on: date | None = None
    # Listed on the party page's review step; an unlisted code still works
    # when typed (for codes handed out privately).
    listed: bool = True
    is_active: bool = True
    created_by: str = ""
    created_at: datetime | None = None

    # promotions.check() and the SMO helpers read these from a promotion.
    @property
    def outlet_id(self):
        return None

    @property
    def placement(self) -> str:
        return "checkout" if self.listed else "hidden"

    @field_validator("code", mode="before")
    @classmethod
    def _code(cls, value):
        code = promotions.normalize_code(value)
        if not promotions.CODE_PATTERN.match(code):
            raise ValueError("a code is 3 to 32 letters or digits (A-Z, 0-9, - and _), "
                             "starting with a letter or digit")
        if code == POINTS:
            raise ValueError(f"{POINTS} is kept for the customers' loyalty points")
        return code

    @field_validator("title", "tag", "description", mode="before")
    @classmethod
    def _text(cls, value):
        return " ".join(str(value or "").split())

    @model_validator(mode="after")
    def _consistent(self):
        value = self.discount_value
        if self.discount_type == DiscountType.PERCENT and not 0 < value <= 100:
            raise ValueError("a percent off is more than 0 and at most 100")
        if self.discount_type == DiscountType.FLAT and value <= 0:
            raise ValueError("enter the amount the code takes off")
        if self.discount_type == DiscountType.FREE_DELIVERY:
            self.discount_value, self.max_discount = Decimal("0"), None
        if self.discount_type == DiscountType.FLAT:
            self.max_discount = None
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            raise ValueError("the offer ends before it starts")
        return self


def readable(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        where = ".".join(str(p) for p in error.get("loc", ()) if p != "__root__")
        message = str(error.get("msg", "")).removeprefix("Value error, ")
        parts.append(f"{where.replace('_', ' ')}: {message}" if where else message)
    return "; ".join(parts)


# --- stored as one setting ---------------------------------------------------------
async def _row(session: AsyncSession, *, lock: bool = False) -> AppSetting | None:
    query = select(AppSetting).where(AppSetting.key == KEY)
    if lock:
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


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
    row = await _row(session, lock=True)
    if row is None:
        row = AppSetting(key=KEY, is_secret=False)
        session.add(row)
    row.value = json.dumps([o.model_dump(mode="json") for o in offers])
    row.updated_by = actor
    await session.flush()


async def save(session: AsyncSession, data: dict, actor: str,
               offer_id: str = "") -> PartyOffer:
    """Add an offer, or change the one with `offer_id`."""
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
        raise OfferError(f"Another party offer already has the code {offer.code}.")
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
    """Take an offer off for good. Orders that used it keep their code and
    discount; only the offer itself goes."""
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


# --- uses ---------------------------------------------------------------------
def held(now: datetime):
    """A party order with Pay Now open: it holds one use of its code."""
    return and_(PartyOrder.paid_at.is_(None), PartyOrder.closed_at.is_(None),
                PartyOrder.payment_status == "link_sent",
                PartyOrder.payment_link_expires_at > now)


def _used_with(code: str):
    return [PartyOrder.promo_code == code, PartyOrder.discount > 0]


async def usage(session: AsyncSession, codes: list[str]) -> dict[str, promotions.Usage]:
    """Uses per code: paid ones (with the discount given and what was paid)
    and those held by an open Pay Now."""
    found = {code: promotions.Usage() for code in codes}
    if not codes:
        return found
    now = datetime.now(timezone.utc)
    rows = (await session.execute(
        select(PartyOrder.promo_code, PartyOrder.paid_at, PartyOrder.discount,
               PartyOrder.amount_paid, PartyOrder.total)
        .where(PartyOrder.promo_code.in_(codes), PartyOrder.discount > 0,
               or_(PartyOrder.paid_at.is_not(None), held(now))))).all()
    for code, paid_at, discount, amount_paid, total in rows:
        one = found[code]
        if paid_at is None:
            one.held += 1
            continue
        # As SMO's Offers page counts: every paid order, a test payment too.
        one.paid += 1
        one.discount_given = rules.money(one.discount_given + (discount or 0))
        one.revenue = rules.money(one.revenue + (amount_paid or total or 0))
    return found


async def _count(session: AsyncSession, *where) -> int:
    from sqlalchemy import func
    return int(await session.scalar(select(func.count(PartyOrder.id)).where(*where)) or 0)


async def check(session: AsyncSession, offer: PartyOffer, order: PartyOrder,
                today: date) -> None:
    """Raise PromoError (words for the customer) when this order cannot use the code."""
    if not offer.is_active:
        raise PromoError(f"{offer.code} is not active right now.")
    if offer.starts_on and today < offer.starts_on:
        raise PromoError(f"{offer.code} starts on {promotions.short_date(offer.starts_on)}.")
    if offer.ends_on and today > offer.ends_on:
        raise PromoError(f"{offer.code} has expired.")
    number = order.whatsapp_number
    if offer.usage_limit is not None:
        now = datetime.now(timezone.utc)
        # This customer's own unpaid orders are left out: they are replaced,
        # not added to.
        others = await _count(session, *_used_with(offer.code), PartyOrder.id != order.id,
                              or_(PartyOrder.paid_at.is_not(None),
                                  and_(held(now), PartyOrder.whatsapp_number != number)))
        if others >= offer.usage_limit:
            raise PromoError(f"{offer.code} has been fully claimed. "
                             "Keep an eye out for the next offer!")
    if offer.first_order_only and await _count(
            session, PartyOrder.whatsapp_number == number, PartyOrder.paid_at.is_not(None),
            PartyOrder.id != order.id):
        raise PromoError(f"{offer.code} is for your first party order only.")
    if offer.per_customer_limit is not None:
        used = await _count(session, *_used_with(offer.code), PartyOrder.id != order.id,
                            PartyOrder.whatsapp_number == number,
                            PartyOrder.paid_at.is_not(None))
        if used >= offer.per_customer_limit:
            raise PromoError(
                f"You have already used {offer.code}." if offer.per_customer_limit == 1
                else f"You have used {offer.code} the maximum "
                     f"{offer.per_customer_limit} times.")


def status(offer: PartyOffer, today: date, used: int = 0) -> str:
    return promotions.status(offer, today=today, used=used)


def public(offer: PartyOffer, dish_total: Decimal | None) -> dict:
    """An offer as the party page lists it (the shape SMO's offers have)."""
    found = promotions.public(offer, dish_total=dish_total)
    found["type"] = str(offer.discount_type)
    found["placement"] = offer.placement
    return found
