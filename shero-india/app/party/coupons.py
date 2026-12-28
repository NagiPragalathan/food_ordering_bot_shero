"""Offers and coupon codes on a party order.

The codes are Party Orders' own (app/party/offers.py, the party dashboard's
Offers page): a party code works on a party order only, and SMO's codes do not
work here (the owner's ask, 16 Dec 2026: Party Orders is a business of its
own). The customer's loyalty points are one more "offer", under the code
POINTS (app/party/loyalty.py): one offer per order, points or a code.

The customer applies a code on the party page's review step, or picks one of
the offers listed there. It is kept on the order (promo_code) and checked
again at Analyse and at Confirm, where the discount is worked out from the
cart as it then stands. An executive's quote carries its own discount, which
starts at what the coupon would give.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.party import config, loyalty, rules
from app.party import offers as party_offers
from app.party.offers import POINTS, PartyOffer
from app.services import promotions
from app.services.promotions import PromoError

log = get_logger(__name__)

__all__ = ["PromoError", "apply", "current", "find", "forget", "keep", "offers", "resolve",
           "view"]


async def find(session: AsyncSession, order: PartyOrder,
               code: str | None = None) -> PartyOffer | None:
    """The offer behind a code (the order's own when none is given), not
    checked: the customer's points for POINTS."""
    cleaned = promotions.normalize_code(order.promo_code if code is None else code)
    if cleaned == POINTS:
        return await loyalty.points_offer(session, order)
    return await party_offers.find(session, cleaned)


async def resolve(session: AsyncSession, order: PartyOrder, code: str, *,
                  lock: bool = False) -> PartyOffer:
    """The offer behind a typed code, checked for this order; PromoError
    (with words for the customer) when it cannot be used."""
    cleaned = promotions.normalize_code(code)
    if not cleaned:
        raise PromoError("Enter a coupon code.")
    if cleaned == POINTS:
        offer = await loyalty.points_offer(session, order)
        if offer is None:
            raise PromoError("You do not have enough points to use on this order yet.")
        return offer
    offer = await party_offers.find(session, cleaned)
    if offer is None:
        raise PromoError(f"{cleaned} is not a valid code. Check it and try again.")
    cfg = await config.load(session)
    await party_offers.check(session, offer, order, rules.today(cfg))
    return offer


async def apply(session: AsyncSession, order: PartyOrder, code: str) -> PartyOffer:
    """Keep a code on the order. A cart too small for it yet still keeps it:
    it starts working once the cart qualifies."""
    promotion = await resolve(session, order, code)
    order.promo_code = promotion.code
    log.info("party_coupon_applied", number=order.number, code=promotion.code)
    return promotion


def forget(order: PartyOrder) -> None:
    order.promo_code, order.promo_title, order.promotion_id = None, None, None


async def current(session: AsyncSession, order: PartyOrder, *,
                  lock: bool = False) -> tuple[PartyOffer | None, str | None]:
    """The order's applied code, checked again now: (promotion, None), or
    (None, why) when it stopped working since - it is then dropped, so the
    customer is told once."""
    code = promotions.normalize_code(order.promo_code)
    if not code:
        return None, None
    try:
        return await resolve(session, order, code, lock=lock), None
    except PromoError as exc:
        forget(order)
        log.info("party_coupon_dropped", number=order.number, code=code, reason=str(exc))
        return None, f"{exc} It has been removed."


async def offers(session: AsyncSession, order: PartyOrder) -> list[dict]:
    """The offers this customer could use on this order, as the page lists
    them: their points first, then the listed codes they can use."""
    dishes = rules.subtotal(order)
    found = []
    points = await loyalty.points_offer(session, order)
    if points is not None:
        found.append(party_offers.public(points, dishes))
    today = rules.today(await config.load(session))
    for offer in await party_offers.load(session):
        if not offer.listed:
            continue
        try:
            await party_offers.check(session, offer, order, today)
        except PromoError:
            continue
        found.append(party_offers.public(offer, dishes))
    return found


def keep(order: PartyOrder, promotion: PartyOffer | None, bill: rules.Totals) -> None:
    """At Confirm: the code that took something off stays on the order (and
    so counts as a use); one that took nothing off does not."""
    # promotion_id is for SMO's codes (older party orders): a party code is
    # counted by its code (offers.usage).
    order.promotion_id = None
    if promotion is not None and bill.discount > 0:
        order.promo_code, order.promo_title = promotion.code, promotion.title
    else:
        order.promo_title = None
        if promotion is None:
            order.promo_code = None


def view(promotion: PartyOffer | None, bill: rules.Totals) -> dict | None:
    """The applied coupon as the review shows it: what it took off, or why
    it has not yet."""
    if promotion is None:
        return None
    return {"code": promotion.code, "title": promotion.title,
            "headline": promotions.headline(promotion),
            "tag": promotion.tag or promotions.default_tag(promotion),
            "applied": bill.discount > 0, "saving": float(bill.discount),
            "message": bill.promo_problem}
