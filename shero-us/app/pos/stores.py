"""Which of our kitchens a POS store is, and kitchens that open and close with it.

The store code. The POS knows each SMO India kitchen by its Shero id, the end
of the kitchen's name ("Shero Home Food-Chettinad SKID-IND-1 A"), written short:
"1A". So a store code (restId, restaurant.id, storeId) names a kitchen when it
is our kitchen code (SHERO-HOME-FOOD-CHETTINAD-SKID-I) or that Shero id, in any
spelling: "1A", "1 a", "SKID-IND-1 A", "SKID-IND-1A". Our code is tried first;
an id that two kitchens share names neither.

Kitchens follow the POS (Settings page, POS_KITCHEN_SYNC on): a store opened or
closed on the POS switches its kitchen on or off here, exactly as the Kitchens
page's switch does, and the kitchen takes the store's opening hours for its
delivery times (live.hours_for), while our own menu and prices stay as they are
(POS mode can stay off). Our own Pause and Resume still work: the last one to
switch, here or on the POS, wins. Off, a store's toggle is only recorded and
the kitchen's own hours stand again.

POS kitchens only (Kitchens page, POS_KITCHENS_ONLY on): customers are matched
only to the kitchens the POS has sent (any call naming the store), active here
and not closed on the POS; the Kitchens page lists only those. Off: every
active kitchen, as before.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Outlet
from app.db.models.pos import PosStore, PosStoreItem

log = get_logger(__name__)

_SHERO_ID = re.compile(r"SKID-IND-(\d+)\s*([A-Z])\s*$", re.IGNORECASE)
_SHORT = re.compile(r"(\d+)([A-Z])")


def shero_id(name: str | None) -> str:
    """A kitchen's Shero id from its name, short: "...SKID-IND-1 A" -> "1A"."""
    found = _SHERO_ID.search((name or "").strip())
    return f"{int(found.group(1))}{found.group(2).upper()}" if found else ""


def short_code(code: str | None) -> str:
    """A store code read as a Shero id: "1A", "1 a", "SKID-IND-1 A" -> "1A"; else ""."""
    plain = re.sub(r"[^0-9A-Z]", "", (code or "").upper()).removeprefix("SKIDIND")
    found = _SHORT.fullmatch(plain)
    return f"{int(found.group(1))}{found.group(2)}" if found else ""


async def outlet_for(session: AsyncSession, code: str) -> Outlet | None:
    """The kitchen a store code names: our kitchen code, else its Shero id."""
    code = (code or "").strip()
    if not code:
        return None
    exact = (await session.execute(select(Outlet).where(
        func.upper(Outlet.code) == code.upper()))).scalar_one_or_none()
    if exact is not None:
        return exact
    short = short_code(code)
    if not short:
        return None
    candidates = (await session.execute(select(Outlet).where(
        Outlet.name.ilike(f"%SKID-IND-%{short[:-1]}%")))).scalars()
    found = [outlet for outlet in candidates if shero_id(outlet.name) == short]
    if len(found) > 1:
        log.warning("pos_store_code_ambiguous", code=code, kitchens=[o.code for o in found])
        return None
    return found[0] if found else None


def names(outlet: Outlet, code: str) -> bool:
    """This store code is this kitchen's (its code or its Shero id)."""
    code = (code or "").strip()
    if code.upper() == (outlet.code or "").upper():
        return True
    short = short_code(code)
    return bool(short) and shero_id(outlet.name) == short


# --- POS kitchens only --------------------------------------------------------------------
def pos_only() -> bool:
    """SMO India matches customers only to the kitchens the POS has sent."""
    return tenants.current() == tenants.DST and settings.pos_kitchens_only_on


def sent_clause():
    """A kitchen the POS has sent: it has a store for it."""
    return Outlet.id.in_(select(PosStore.outlet_id))


def open_clause():
    """A kitchen the POS has sent and not closed (no toggle yet counts as open)."""
    return Outlet.id.in_(select(PosStore.outlet_id).where(
        or_(PosStore.ordering_enabled.is_(None), PosStore.ordering_enabled.is_(True))))


async def allows(session: AsyncSession, outlet: Outlet) -> bool:
    """This kitchen may take orders as far as the POS-only switch goes."""
    if not pos_only():
        return True
    return bool((await session.execute(
        select(Outlet.id).where(Outlet.id == outlet.id, open_clause()))).first())


# --- kitchens that open and close with the POS ----------------------------------------------
async def follow_store(session: AsyncSession, outlet: Outlet, open_: bool) -> str:
    """The store was opened or closed on the POS: the kitchen follows, as the
    Kitchens page's switch would. Says what happened, for the sync log."""
    from app.services import kitchen_admin

    if bool(outlet.is_active) is open_:
        return "kitchen already on" if open_ else "kitchen already off"
    await kitchen_admin.set_active(session, outlet, open_)
    log.info("pos_kitchen_followed", outlet=outlet.code, active=open_)
    return "kitchen switched on" if open_ else "kitchen switched off"


async def follow_all(session: AsyncSession) -> dict[str, int]:
    """Switched on: every kitchen takes the last state its store sent."""
    counts = {"on": 0, "off": 0, "same": 0}
    rows = await session.execute(
        select(Outlet, PosStore.ordering_enabled)
        .join(PosStore, PosStore.outlet_id == Outlet.id)
        .where(PosStore.ordering_enabled.is_not(None)))
    for outlet, open_ in rows.all():
        what = await follow_store(session, outlet, bool(open_))
        counts["same" if "already" in what else ("on" if open_ else "off")] += 1
    return counts


# --- what the dashboard shows of each POS kitchen -------------------------------------------
@dataclass(frozen=True)
class KitchenPos:
    """One kitchen as the POS has it, for the Kitchens page."""

    store_id: uuid.UUID
    store_code: str
    open: bool | None             # the POS's own toggle; None until it says
    menu_sent: bool
    dishes: int                   # on its menu (offered)
    in_stock: int                 # of those, in stock now
    hours: dict | None            # the POS's hours, when they are the ones in use


async def by_kitchen(session: AsyncSession) -> dict[uuid.UUID, KitchenPos]:
    """Every kitchen the POS has named, by our kitchen id."""
    from app.pos import live

    counts = (select(PosStoreItem.store_id,
                     func.count().label("dishes"),
                     func.sum(case((PosStoreItem.in_stock, 1), else_=0)).label("in_stock"))
              .where(PosStoreItem.offered.is_(True))
              .group_by(PosStoreItem.store_id).subquery())
    rows = await session.execute(
        select(PosStore, counts.c.dishes, counts.c.in_stock)
        .outerjoin(counts, counts.c.store_id == PosStore.id))
    pos_hours = live.uses_pos_hours()
    return {store.outlet_id: KitchenPos(
                store_id=store.id, store_code=store.store_code, open=store.ordering_enabled,
                menu_sent=store.menu_pushed_at is not None, dishes=int(dishes or 0),
                in_stock=int(in_stock or 0),
                hours=store.operating_hours if pos_hours and store.operating_hours is not None
                else None)
            for store, dishes, in_stock in rows.all()}
