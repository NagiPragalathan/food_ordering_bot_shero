"""Party Orders' Customers, Kitchens and Payouts pages: read from the party
orders themselves, so they show Party Orders' business and nothing of SMO's.

    Customers   everyone who started a party order, by WhatsApp number: their
                orders, how many were paid and for how much, their points
    Kitchens    the business's kitchens (shared with SMO: a party order goes
                to the kitchen that delivers to its address) and the party
                orders each has had, with what is owed for them
    Payouts     what each kitchen is owed for its paid party orders: the PPP
                of the dishes (the party menu's price to Shero), by dates
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Outlet, PartyOrder
from app.party import orders, rules

ZERO = Decimal("0.00")
NO_KITCHEN = "No kitchen yet"


# --- Customers -------------------------------------------------------------------
def _who(q: str) -> list:
    q = (q or "").strip()
    if not q:
        return []
    return [or_(PartyOrder.customer_name.ilike(f"%{q}%"),
                PartyOrder.profile_name.ilike(f"%{q}%"),
                PartyOrder.whatsapp_number.like(f"%{orders.digits(q) or q}%"))]


async def customer_count(session: AsyncSession, q: str = "") -> int:
    return int(await session.scalar(
        select(func.count(func.distinct(PartyOrder.whatsapp_number))).where(*_who(q))) or 0)


async def customers(session: AsyncSession, *, q: str = "", offset: int = 0,
                    limit: int = 50) -> list[dict]:
    """One page of party customers, the latest active first."""
    paid = PartyOrder.paid_at.is_not(None)
    real = paid & PartyOrder.test_payment.is_(False)
    where = _who(q)
    last = func.max(func.coalesce(PartyOrder.last_activity_at, PartyOrder.created_at))
    rows = (await session.execute(
        select(PartyOrder.whatsapp_number, func.count(PartyOrder.id),
               func.coalesce(func.sum(case((paid, 1), else_=0)), 0),
               func.coalesce(func.sum(case((real, PartyOrder.amount_paid), else_=0)), 0),
               last, func.min(PartyOrder.created_at),
               func.coalesce(func.sum(case((real, 1), else_=0)), 0))
        .where(*where).group_by(PartyOrder.whatsapp_number)
        .order_by(last.desc()).offset(offset).limit(limit))).all()
    numbers = [row[0] for row in rows]
    latest: dict[str, PartyOrder] = {}
    if numbers:
        for order in (await session.execute(
                select(PartyOrder).where(PartyOrder.whatsapp_number.in_(numbers))
                .order_by(PartyOrder.created_at))).scalars():
            latest[order.whatsapp_number] = order
    found = []
    for number, count, paid_count, spent, last_at, first_at, real_paid in rows:
        order = latest.get(number)
        found.append({"number": number, "orders": int(count), "paid": int(paid_count or 0),
                      # Paid for real (not a test payment): such a number can't be deleted.
                      "real_paid": int(real_paid or 0),
                      "spent": rules.money(spent or 0), "last_at": last_at,
                      "first_at": first_at,
                      "name": (order.customer_name or order.profile_name or "") if order else "",
                      "email": (order.email or "") if order else "",
                      # The name they gave (not WhatsApp's), for the edit form.
                      "customer_name": (order.customer_name or "") if order else "",
                      "latest": order.number if order else "",
                      "stage": order.stage if order else ""})
    return found


# --- Kitchens and Payouts -----------------------------------------------------------
@dataclass
class KitchenLine:
    outlet_id: object
    name: str
    code: str = ""
    city: str = ""
    active: bool = True
    orders: int = 0            # every party order sent to it
    open: int = 0              # still open, not paid
    paid: int = 0              # paid (test payments left out)
    sales: Decimal = ZERO      # what those customers paid
    food: Decimal = ZERO       # their dishes, at the menu price
    discount: Decimal = ZERO
    ppp: Decimal = ZERO        # what the kitchen is owed: the dishes at the PPP
    missing_ppp: int = 0       # paid orders with a dish that has no PPP
    rows: list = field(default_factory=list)


def _owed(order: PartyOrder) -> Decimal | None:
    return rules.ppp_total(order)


def _add(line: KitchenLine, order: PartyOrder) -> None:
    line.paid += 1
    line.sales = rules.money(line.sales + (order.amount_paid or order.total or 0))
    line.food = rules.money(line.food + (order.dish_total or 0))
    line.discount = rules.money(line.discount + (order.discount or 0))
    owed = _owed(order)
    every_line_priced = owed is not None and all(
        item["line_ppp"] is not None for item in rules.lines(order))
    if owed is not None:
        line.ppp = rules.money(line.ppp + owed)
    if not every_line_priced:
        line.missing_ppp += 1
    line.rows.append({"order": order, "ppp": owed, "complete": every_line_priced})


async def kitchens(session: AsyncSession) -> list[KitchenLine]:
    """Every kitchen with its party orders (and one line for orders that have
    no kitchen yet, when there are any)."""
    lines: dict[object, KitchenLine] = {}
    for outlet in (await session.execute(
            select(Outlet).order_by(Outlet.is_active.desc(), Outlet.name))).scalars():
        lines[outlet.id] = KitchenLine(outlet.id, outlet.name, outlet.code, outlet.city,
                                       outlet.is_active)
    for order in (await session.execute(select(PartyOrder))).scalars():
        line = lines.get(order.outlet_id)
        if line is None:
            key = order.outlet_id or None
            line = lines.setdefault(key, KitchenLine(
                key, order.outlet_name or NO_KITCHEN, active=key is not None))
        line.orders += 1
        if order.paid_at is None and order.closed_at is None:
            line.open += 1
        if order.paid_at is not None and not order.test_payment:
            _add(line, order)
    return list(lines.values())


PAYOUT_BY = {"paid": "Paid date", "event": "Event date"}


async def payouts(session: AsyncSession, between: list, *,
                  with_tests: bool = False) -> list[KitchenLine]:
    """What each kitchen is owed for the paid party orders in the dates."""
    where = [PartyOrder.paid_at.is_not(None), *between]
    if not with_tests:
        where.append(PartyOrder.test_payment.is_(False))
    names = {o.id: o for o in (await session.execute(select(Outlet))).scalars()}
    lines: dict[object, KitchenLine] = {}
    for order in (await session.execute(
            select(PartyOrder).where(*where)
            .order_by(PartyOrder.event_date, PartyOrder.paid_at))).scalars():
        outlet = names.get(order.outlet_id)
        key = order.outlet_id or None
        line = lines.get(key)
        if line is None:
            line = lines[key] = KitchenLine(
                key, outlet.name if outlet else (order.outlet_name or NO_KITCHEN),
                outlet.code if outlet else "", outlet.city if outlet else "")
        line.orders += 1
        _add(line, order)
    return sorted(lines.values(), key=lambda line: (-line.ppp, line.name))


def payout_totals(lines: list[KitchenLine]) -> dict:
    return {"orders": sum(line.paid for line in lines),
            "sales": rules.money(sum((line.sales for line in lines), ZERO)),
            "food": rules.money(sum((line.food for line in lines), ZERO)),
            "ppp": rules.money(sum((line.ppp for line in lines), ZERO)),
            "missing": sum(line.missing_ppp for line in lines)}


def day(value: date | None) -> str:
    return value.isoformat() if value else ""
