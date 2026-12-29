"""Dishes switched OFF at one kitchen only (Shero USA, 22 Dec 2026).

Shero USA's system switches a dish off for one kitchen (a kitchen ran out of
an ingredient, or does not cook it) through PUT /ops/kitchens/{code}/menu/
{sku}; the dish stays on at the other kitchens. Its rules:

    R1  a dish can be ordered at a kitchen only when its own switch
        (MenuItem.is_available, PUT /ops/menu/{sku}) is ON and the kitchen
        has not switched it OFF; a kitchen-level ON never overrides a
        global OFF
    R2  it disappears for that kitchen wherever customers order: the order
        page's menu (a dish OFF at every kitchen that delivers to them),
        checkout (only a kitchen with every cart dish takes the order) and
        pricing (a dish OFF at the order's kitchen is refused)
    R3  orders already placed are not changed
    R4  the global switch never touches these rows

Only OFF is stored (KitchenDishOff); ON removes it. Shero POS mode (SMO
India) has its own per-store stock and never reads these.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Category, Cuisine, KitchenDishOff, MenuItem, Outlet


@dataclass(frozen=True)
class DishState:
    sku: str
    name: str
    global_available: bool
    # False: OFF at this kitchen. None: the kitchen follows the global switch.
    kitchen_available: bool | None

    @property
    def effective(self) -> bool:
        return self.global_available and self.kitchen_available is not False

    def as_json(self) -> dict:
        return {"sku": self.sku, "name": self.name, "global_available": self.global_available,
                "kitchen_available": self.kitchen_available, "effective": self.effective}


async def any_off(session: AsyncSession) -> bool:
    """Has any kitchen switched any dish off? Without one, nothing changes."""
    return (await session.execute(select(KitchenDishOff.id).limit(1))).first() is not None


async def set_available(session: AsyncSession, outlet: Outlet, item: MenuItem,
                        available: bool) -> bool:
    """Switch `item` on or off at `outlet` only. True when that changed something."""
    row = (await session.execute(select(KitchenDishOff).where(
        KitchenDishOff.outlet_id == outlet.id,
        KitchenDishOff.menu_item_id == item.id))).scalar_one_or_none()
    if available:
        if row is None:
            return False
        await session.delete(row)
        await session.flush()
        return True
    if row is not None:
        return False
    session.add(KitchenDishOff(outlet_id=outlet.id, menu_item_id=item.id))
    await session.flush()
    return True


async def off_at(session: AsyncSession, outlet_id) -> set[uuid.UUID]:
    """The dishes (MenuItem ids) switched off at this kitchen."""
    return set((await session.execute(select(KitchenDishOff.menu_item_id).where(
        KitchenDishOff.outlet_id == outlet_id))).scalars())


async def state(session: AsyncSession, outlet: Outlet, item: MenuItem) -> DishState:
    off = (await session.execute(select(KitchenDishOff.id).where(
        KitchenDishOff.outlet_id == outlet.id,
        KitchenDishOff.menu_item_id == item.id))).first() is not None
    return DishState(item.retailer_id, item.name, bool(item.is_available),
                     False if off else None)


async def menu_of(session: AsyncSession, outlet: Outlet) -> list[DishState]:
    """Every dish, as this kitchen offers it."""
    off = await off_at(session, outlet.id)
    items = (await session.execute(select(MenuItem).order_by(MenuItem.retailer_id))).scalars()
    return [DishState(i.retailer_id, i.name, bool(i.is_available),
                      False if i.id in off else None) for i in items]


def offered_by_any(outlet_ids):
    """services/menu.on_sale, off POS mode, with the kitchens that deliver to
    the customer: a dish not switched off at every one of them."""
    ids = list(dict.fromkeys(outlet_ids))
    off_everywhere = (select(KitchenDishOff.menu_item_id)
                      .where(KitchenDishOff.outlet_id.in_(ids))
                      .group_by(KitchenDishOff.menu_item_id)
                      .having(func.count(distinct(KitchenDishOff.outlet_id)) >= len(ids)))
    return MenuItem.id.not_in(off_everywhere)


def offered_at(outlet_id):
    """A dish not switched off at this kitchen (pricing a cart for its order)."""
    return MenuItem.id.not_in(select(KitchenDishOff.menu_item_id).where(
        KitchenDishOff.outlet_id == outlet_id))


async def off_by_kitchen(session: AsyncSession, outlet_ids,
                         retailer_ids) -> dict[uuid.UUID, set[str]]:
    """Of these dishes (retailer ids), which each kitchen has switched off."""
    wanted = list(dict.fromkeys(retailer_ids))
    found: dict[uuid.UUID, set[str]] = {}
    if not wanted or not outlet_ids:
        return found
    rows = await session.execute(
        select(KitchenDishOff.outlet_id, MenuItem.retailer_id)
        .join(MenuItem, MenuItem.id == KitchenDishOff.menu_item_id)
        .where(KitchenDishOff.outlet_id.in_(list(outlet_ids)), MenuItem.retailer_id.in_(wanted)))
    for outlet_id, retailer_id in rows:
        found.setdefault(outlet_id, set()).add(retailer_id)
    return found


async def missing_message(session: AsyncSession, dishes: list[str],
                          off_by: dict[uuid.UUID, set[str]], kitchens: int) -> str:
    """Why no kitchen that delivers to the customer can take this cart."""
    everywhere = (set.intersection(*off_by.values())
                  if off_by and len(off_by) >= kitchens else set())
    gone = [d for d in dict.fromkeys(dishes) if d in everywhere]
    if gone:
        names = dict((await session.execute(select(MenuItem.retailer_id, MenuItem.name).where(
            MenuItem.retailer_id.in_(gone)))).all())
        listed = ", ".join(names.get(d, d) for d in gone)
        return (f"Sorry, the kitchens that deliver to you don't have {listed} right now. "
                "Please remove it from your cart and try again.")
    return ("Sorry, no single kitchen that delivers to you has everything in your cart right now. "
            "Please remove a dish or two and try again.")



# --- the kitchen page's "Dishes at this kitchen" (admin, read-only) ------------------------
@dataclass(frozen=True)
class KitchenDish:
    """One dish as the kitchen page lists it."""
    sku: str
    name: str
    global_available: bool       # the dish's own switch (PUT /ops/menu/{sku})
    off_here: bool               # switched off at this kitchen (PUT /ops/kitchens/{code}/menu)
    off_since: object | None     # when it was switched off here

    @property
    def status(self) -> str:
        """off_here | off_all | on: what a customer of this kitchen gets."""
        if self.off_here:
            return "off_here"
        return "on" if self.global_available else "off_all"


async def by_section(session: AsyncSession,
                     outlet: Outlet) -> list[tuple[str, list[KitchenDish]]]:
    """Every dish, grouped "Cuisine · Section" in menu order, with this
    kitchen's switch: what Shero USA's system has sent, for the team to see."""
    off = dict((await session.execute(
        select(KitchenDishOff.menu_item_id, KitchenDishOff.created_at)
        .where(KitchenDishOff.outlet_id == outlet.id))).all())
    rows = await session.execute(
        select(MenuItem, Category.name, Cuisine.name)
        .join(Category, Category.id == MenuItem.category_id)
        .join(Cuisine, Cuisine.id == Category.cuisine_id)
        .order_by(Cuisine.position, Cuisine.name, Category.position, Category.name,
                  MenuItem.position, MenuItem.name))
    groups: dict[str, list[KitchenDish]] = {}
    for item, section, cuisine in rows:
        groups.setdefault(f"{cuisine} · {section}", []).append(KitchenDish(
            item.retailer_id, item.name, bool(item.is_available),
            item.id in off, off.get(item.id)))
    return list(groups.items())
