"""The Dashboard's Menu section: live dishes per cuisine, and each cuisine's
most ordered dishes in the dashboard's dates.

    load(session, rng)  -> Overview

Live dishes: menu items switched on, under an active cuisine (the bot's menu).
Most ordered: the dish lines of real paid orders paid in the dates (the same
orders as the dashboard's revenue: test payments and orders marked test are
out), counted in portions; a dish is put under the cuisine it is on the menu
under now, and a dish no longer on the menu goes under NOT_ON_MENU. Every row
carries `bar`, its width in % of the biggest in its chart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Category, Cuisine, MenuItem, Order
from app.services import metrics
from app.sft import periods

TOP = 5
NOT_ON_MENU = "Not on the menu now"


@dataclass
class Dish:
    name: str
    portions: int
    orders: int
    bar: int = 0
    revenue: Decimal = Decimal(0)      # the dish lines' amount (unit price x portions), before discounts
    cuisine: str = ""
    slug: str = ""
    cuisine_share: float = 0.0         # % of its cuisine's portions
    revenue_share: float = 0.0         # % of every dish's revenue in the dates

    @property
    def per_portion(self) -> Decimal | None:
        return (self.revenue / self.portions).quantize(Decimal("0.01")) if self.portions else None


@dataclass
class CuisineRow:
    name: str
    slug: str
    live: int
    bar: int = 0
    portions: int = 0                  # every dish of it ordered in the dates
    top: list[Dish] = field(default_factory=list)
    revenue: Decimal = Decimal(0)
    ranked: list[Dish] = field(default_factory=list)   # every dish of it, most sold first (paged on the page)


@dataclass
class Overview:
    live: int                          # live dishes in all
    cuisines: int                      # active cuisines
    categories: int
    rows: list[CuisineRow]             # active cuisines, most live dishes first
    ordered: list[CuisineRow]          # cuisines with orders in the dates, most portions first
    top_all: list[Dish] = field(default_factory=list)   # the most ordered dishes, every cuisine
    ranked_all: list[Dish] = field(default_factory=list)  # every dish sold, every cuisine, most first
    revenue: Decimal = Decimal(0)      # every dish line's amount in the dates


def _bars(values: list[int]) -> list[int]:
    top = max(values, default=0)
    return [round(100 * v / top) if top else 0 for v in values]


async def load(session: AsyncSession, rng: periods.Range, top: int = TOP, top_all: int = 10) -> Overview:
    cuisines = list((await session.execute(
        select(Cuisine).where(Cuisine.is_active.is_(True))
        .order_by(Cuisine.position, Cuisine.name))).scalars())
    live = dict((await session.execute(
        select(Category.cuisine_id, func.count(MenuItem.id))
        .join(MenuItem, MenuItem.category_id == Category.id)
        .where(MenuItem.is_available.is_(True))
        .group_by(Category.cuisine_id))).all())
    rows = [CuisineRow(c.name, c.slug, int(live.get(c.id, 0))) for c in cuisines]
    rows.sort(key=lambda r: (-r.live, r.name.lower()))
    for row, bar in zip(rows, _bars([r.live for r in rows])):
        row.bar = bar
    categories = int(await session.scalar(
        select(func.count(Category.id)).join(Cuisine, Cuisine.id == Category.cuisine_id)
        .where(Cuisine.is_active.is_(True))) or 0)

    # Which cuisine each dish is on the menu under now (switched off ones too:
    # a dish sold last week and off today is still that cuisine's).
    home = {rid: (name, slug) for rid, name, slug in (await session.execute(
        select(MenuItem.retailer_id, Cuisine.name, Cuisine.slug)
        .join(Category, Category.id == MenuItem.category_id)
        .join(Cuisine, Cuisine.id == Category.cuisine_id))).all()}
    sold: dict[tuple[str, str], dict[str, list]] = {}
    for (items,) in (await session.execute(
            select(Order.items).where(*metrics.paid_in(rng)))).all():
        seen: set[tuple] = set()
        for line in items or []:
            if not isinstance(line, dict):
                continue
            name = str(line.get("name") or "").strip() or "?"
            cuisine = home.get(str(line.get("retailer_id") or ""), (NOT_ON_MENU, ""))
            try:
                qty = max(int(line.get("quantity") or 1), 0)
            except (TypeError, ValueError):
                qty = 1
            try:
                price = Decimal(str(line.get("unit_price") or 0))
            except Exception:
                price = Decimal(0)
            tally = sold.setdefault(cuisine, {}).setdefault(name, [0, 0, Decimal(0)])
            tally[0] += qty
            tally[2] += price * qty
            if (cuisine, name) not in seen:     # orders: once per order
                tally[1] += 1
                seen.add((cuisine, name))
    total_revenue = sum((r for dishes in sold.values() for _, _, r in dishes.values()), Decimal(0))
    ordered = []
    every: list[Dish] = []
    for (cname, slug), dishes in sold.items():
        portions = sum(p for p, _, _ in dishes.values())

        def dish(n, p, o, r):
            return Dish(n, p, o, revenue=r.quantize(Decimal("0.01")), cuisine=cname, slug=slug,
                        cuisine_share=round(100 * p / portions, 1) if portions else 0.0,
                        revenue_share=round(float(100 * r / total_revenue), 1) if total_revenue else 0.0)
        ranked = sorted(dishes.items(), key=lambda kv: (-kv[1][0], -kv[1][1], kv[0].lower()))
        row = CuisineRow(cname, slug, int(live.get(next(
            (c.id for c in cuisines if c.slug == slug), None), 0)),
            portions=portions, revenue=sum((r for _, _, r in dishes.values()), Decimal(0)).quantize(Decimal("0.01")),
            top=[dish(n, p, o, r) for n, (p, o, r) in ranked[:top]])
        for d, bar in zip(row.top, _bars([d.portions for d in row.top])):
            d.bar = bar
        row.ranked = [dish(n, p, o, r) for n, (p, o, r) in ranked]
        for d, bar in zip(row.ranked, _bars([d.portions for d in row.ranked])):
            d.bar = bar
        every.extend(dish(n, p, o, r) for n, (p, o, r) in ranked)
        ordered.append(row)
    every.sort(key=lambda d: (-d.portions, -d.orders, d.name.lower()))
    for d, bar in zip(every, _bars([d.portions for d in every])):
        d.bar = bar
    best_all = every[:top_all]
    ordered.sort(key=lambda r: (r.name == NOT_ON_MENU, -r.portions, r.name.lower()))
    for row, bar in zip(ordered, _bars([r.portions for r in ordered])):
        row.bar = bar
    return Overview(live=sum(r.live for r in rows), cuisines=len(rows),
                    categories=categories, rows=rows, ordered=ordered, top_all=best_all, ranked_all=every,
                    revenue=total_revenue.quantize(Decimal("0.01")))
