"""Offers and coupon codes on a party order.

The codes are the business's own, made on the admin Offers page
(services/promotions.py): the same code works in everyday ordering and on a
party order, under the same rules - its dates, its kitchen, its minimum
order, its limits - and a party order counts as one use of it (a paid one,
or one whose Pay Now is still open), on the Offers page's numbers too.

The customer applies a code on the party page's review step, or picks one of
the offers listed there. It is kept on the order (promo_code) and checked
again at Analyse and at Confirm, where the discount is worked out from the
cart as it then stands. An executive's quote carries its own discount, which
starts at what the coupon would give.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import Customer, Outlet, PartyOrder, Promotion
from app.party import rules
from app.services import promotions
from app.services.promotions import PromoError

log = get_logger(__name__)

__all__ = ["PromoError", "apply", "current", "forget", "keep", "offers", "resolve", "view"]


async def _who(session: AsyncSession, order: PartyOrder):
    """Whom the Offers rules are checked for: the ordering bot's own record
    of this number when it has one (so their everyday orders count towards
    "first order only" and "once per customer"), else just the number."""
    customer = (await session.execute(
        select(Customer).where(Customer.whatsapp_number == order.whatsapp_number))
    ).scalars().first()
    return customer or SimpleNamespace(id=uuid.uuid4(), whatsapp_number=order.whatsapp_number)


async def _kitchen(session: AsyncSession, order: PartyOrder) -> Outlet | None:
    return await session.get(Outlet, order.outlet_id) if order.outlet_id else None


async def resolve(session: AsyncSession, order: PartyOrder, code: str, *,
                  lock: bool = False) -> Promotion:
    """The promotion behind a typed code, checked for this order; PromoError
    (with words for the customer) when it cannot be used."""
    return await promotions.resolve(session, code, customer=await _who(session, order),
                                    outlet=await _kitchen(session, order), lock=lock)


async def apply(session: AsyncSession, order: PartyOrder, code: str) -> Promotion:
    """Keep a code on the order. A cart too small for it yet still keeps it:
    it starts working once the cart qualifies."""
    promotion = await resolve(session, order, code)
    order.promo_code = promotion.code
    log.info("party_coupon_applied", number=order.number, code=promotion.code)
    return promotion


def forget(order: PartyOrder) -> None:
    order.promo_code, order.promo_title, order.promotion_id = None, None, None


async def current(session: AsyncSession, order: PartyOrder, *,
                  lock: bool = False) -> tuple[Promotion | None, str | None]:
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
    """The offers this customer could use on this order, as the page lists them."""
    return await promotions.offers_for(session, await _who(session, order),
                                       outlet=await _kitchen(session, order),
                                       dish_total=rules.subtotal(order))


def keep(order: PartyOrder, promotion: Promotion | None, bill: rules.Totals) -> None:
    """At Confirm: the code that took something off stays on the order (and
    so counts as a use); one that took nothing off does not."""
    if promotion is not None and bill.discount > 0:
        order.promotion_id = promotion.id
        order.promo_code, order.promo_title = promotion.code, promotion.title
    else:
        order.promotion_id, order.promo_title = None, None
        if promotion is None:
            order.promo_code = None


def view(promotion: Promotion | None, bill: rules.Totals) -> dict | None:
    """The applied coupon as the review shows it: what it took off, or why
    it has not yet."""
    if promotion is None:
        return None
    return {"code": promotion.code, "title": promotion.title,
            "headline": promotions.headline(promotion),
            "tag": promotion.tag or promotions.default_tag(promotion),
            "applied": bill.discount > 0, "saving": float(bill.discount),
            "message": bill.promo_problem}
