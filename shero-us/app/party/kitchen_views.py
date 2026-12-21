"""The Party Orders Kitchens tab, laid out like SMO's Kitchens page
(admin/kitchens.html, app/admin/routes/kitchens.py).

The kitchens are SMO's own (one list serves both), so the tab shows the same
things the Kitchens page does: whether each takes orders and is open now, its
delivery area, today's hours and phone, with a search, a status filter, the
delivery-area map and an address check. On top of that it has what only
Party Orders knows: the party orders each kitchen has had, open, paid, sales
and (admins) the PPP owed.

The address check answers the way the party page places an order
(app/party/web.py): the nearest kitchen taking orders whose area covers the
address. An event needs no free delivery slot, so none is asked for.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import listing
from app.core import locale
from app.core.config import settings
from app.db.models import Outlet
from app.integrations.geo.geocoder import geocode_address
from app.party import reports, rules
from app.services import kitchen_admin
from app.services import kitchen as kitchen_service

# The list's Show filter (the keys are the URL's ?status= values): SMO's, and
# the kitchens that have had a party order.
FILTERS = {"active": "Taking orders", "paused": "Paused", "open": "Open now",
           "party": "With party orders"}


@dataclass
class Totals:
    orders: int = 0
    open: int = 0
    paid: int = 0
    sales: Decimal = Decimal("0")
    ppp: Decimal = Decimal("0")
    missing_ppp: int = 0


async def _pos_facts(session: AsyncSession, outlets: list[Outlet]) -> dict | None:
    """SMO India's Shero POS facts for these kitchens (the Kitchens page's
    own: which the POS sent and closed); None anywhere else."""
    from app.admin.routes import kitchens as smo_kitchens

    return await smo_kitchens._pos_kitchens(session, outlets)


def _words(text: str) -> list[str]:
    return [w for w in (text or "").lower().split() if w]


def find_text(k: Outlet) -> str:
    """What the search looks in: name, code, street, city, state and ZIP/PIN."""
    return " ".join(str(v) for v in (k.name, k.code, k.address_line1, k.city, k.state,
                                     k.postal_code) if v).lower()


async def context(session: AsyncSession, *, find: str = "", status: str | None = None,
                  q: str = "") -> dict:
    outlets = list((await session.execute(
        select(Outlet).order_by(Outlet.is_primary.desc(), Outlet.created_at))).scalars())
    pos = await _pos_facts(session, outlets)
    closed = pos["closed_ids"] if pos and pos["on"] else set()
    at_pos = pos["kitchens"] if pos else {}
    now = datetime.now(timezone.utc)
    states = {k.id: kitchen_admin.open_state(k, now, at_pos[k.id].hours if k.id in at_pos else None)
              for k in outlets}

    lines = await reports.kitchens(session)
    ids = {k.id for k in outlets}
    party = {line.outlet_id: line for line in lines if line.outlet_id in ids}
    # Orders with no kitchen yet (outside every area, or not checked), and
    # those of a kitchen since removed: shown after the kitchens.
    others = [line for line in lines if line.outlet_id not in ids and line.orders]

    def taking(k: Outlet) -> bool:
        return k.is_active and k.id not in closed

    def orders_of(k: Outlet) -> int:
        return party[k.id].orders if k.id in party else 0

    # The default kitchen first, then those taking orders, the busiest with
    # party orders first; otherwise the Kitchens page's order (oldest first).
    ordered = sorted(outlets, key=lambda k: (not k.is_primary, not taking(k), -orders_of(k)))
    chosen = listing.choice(status, FILTERS, "")
    wanted = _words(find)

    def shown(k: Outlet) -> bool:
        text = find_text(k)
        if any(w not in text for w in wanted):
            return False
        return {"active": taking(k), "paused": not taking(k),
                "open": taking(k) and states[k.id].open_now,
                "party": orders_of(k) > 0}.get(chosen, True)

    totals = Totals(
        orders=sum(line.orders for line in lines), open=sum(line.open for line in lines),
        paid=sum(line.paid for line in lines),
        sales=rules.money(sum((line.sales for line in lines), Decimal("0"))),
        ppp=rules.money(sum((line.ppp for line in lines), Decimal("0"))),
        missing_ppp=sum(line.missing_ppp for line in lines))
    return {
        "kitchens": ordered,
        "shown": [k for k in ordered if shown(k)],
        "taking": [k for k in ordered if taking(k)],
        "states": states,
        "party": party,
        "others": others,
        "party_totals": totals,
        "stats": {
            "total": len(outlets),
            "active": sum(1 for k in outlets if taking(k)),
            "paused": sum(1 for k in outlets if not taking(k)),
            "open": sum(1 for k in outlets if taking(k) and states[k.id].open_now),
            "with_party": sum(1 for k in outlets if orders_of(k)),
        },
        "pos": pos,
        "pos_closed": closed,
        "status": chosen,
        "status_options": FILTERS,
        "find": find,
        "maps_browser_key": settings.google_maps_browser_key,
        # Distances in the business's own unit (miles, or km for India).
        "miles": locale.from_km,
        "reach": kitchen_service.reach_km,
        "kitchen_check": await address_check(session, q) if q.strip() else None,
        "q": q,
    }


async def _pool(session: AsyncSession) -> list[Outlet]:
    """The kitchens a party order can be given: those check_service matches
    (the Shero POS's open stores in POS mode)."""
    from app.pos import live as pos_live

    if pos_live.enabled():
        return await pos_live.serving_kitchens(session)
    return await kitchen_service.taking_kitchens(session)


async def address_check(session: AsyncSession, query: str) -> dict:
    """Which kitchen a party order for this address would go to, and why."""
    point = await geocode_address(query)
    if point is None:
        return {"error": "Could not find that address on the map."}
    result = await kitchen_service.check_service(session, point, postal_code=point.postal_code)
    rows = sorted(kitchen_service.coverage(await _pool(session), point, point.postal_code or ""),
                  key=lambda c: (c.distance_km is None, c.distance_km or 0))
    return {
        "point": point,
        "result": result,
        "rows": [{"kitchen": c.kitchen, "serves": c.is_serviceable,
                  "miles": locale.from_km(c.distance_km), "reason": c.reason}
                 for c in rows],
    }
