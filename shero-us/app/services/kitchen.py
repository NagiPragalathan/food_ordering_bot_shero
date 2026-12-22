"""Kitchens and their delivery areas (spec steps 6a, 9, 10).

Any number of kitchens can be set up on the admin Kitchens page. An address
is served when at least one active kitchen covers it, and the order is then
cooked at the nearest kitchen that does: that kitchen is stored on the
customer (preferred_outlet_id) when the address is checked, and copied onto
the order, so its slots, its Uber pickup and its alert all follow.

Each kitchen's area is decided by its `service_area_mode`:

    radius  distance <= delivery_radius_km (the admin enters miles)
    zips    the postal code is in the kitchen's list
    both    inside the radius AND in the list
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import Customer, Outlet
from app.integrations.geo.distance import haversine_km, round_km
from app.integrations.geo.geocoder import GeoPoint, geocode_postal_code, reverse_geocode

log = get_logger(__name__)

KM_PER_MILE = 1.609344


@dataclass(frozen=True)
class ServiceCheck:
    is_serviceable: bool
    distance_km: float | None
    reason: str
    kitchen_name: str = ""
    # The kitchen that will cook the order: the nearest one covering the
    # address. None when nothing covers it.
    kitchen: Outlet | None = field(default=None, compare=False, repr=False)
    # The nearest kitchen's delivery radius, when nothing covers the address
    # (so the customer can be told "delivers within 10 miles").
    range_km: float | None = None

    @property
    def distance_display(self) -> str:
        return f"{self.distance_km} km" if self.distance_km is not None else ""


async def active_kitchens(session: AsyncSession) -> list[Outlet]:
    """Every kitchen taking orders, primary first, then oldest."""
    result = await session.execute(
        select(Outlet)
        .where(Outlet.is_active.is_(True))
        .order_by(Outlet.is_primary.desc(), Outlet.created_at)
    )
    return list(result.scalars())


async def taking_kitchens(session: AsyncSession) -> list[Outlet]:
    """The kitchens customers are matched to: the active ones. SMO India with the
    Kitchens page's "Use POS kitchens only" on: only those the Shero POS has
    sent and not closed (app/pos/stores.py)."""
    from app.pos import stores as pos_stores
    query = select(Outlet).where(Outlet.is_active.is_(True))
    if pos_stores.pos_only():
        query = query.where(pos_stores.open_clause())
    result = await session.execute(query.order_by(Outlet.is_primary.desc(), Outlet.created_at))
    return list(result.scalars())


async def get_kitchen(session: AsyncSession) -> Outlet | None:
    """The default kitchen: the primary one, else the oldest active one.

    Used only where no address has been checked yet (the menu page header,
    an old conversation); orders use the kitchen picked for the address.
    """
    kitchens = await taking_kitchens(session)
    return kitchens[0] if kitchens else None


async def kitchen_for(session: AsyncSession, customer: Customer,
                      outlet_id: str | uuid.UUID | None = None) -> Outlet | None:
    """The kitchen picked for this customer's address.

    `outlet_id` (a conversation's stored choice) wins, then the customer's
    preferred kitchen. A kitchen switched off since then is not used; the
    default kitchen is the last resort.
    """
    for candidate in (outlet_id, customer.preferred_outlet_id):
        if not candidate:
            continue
        try:
            found = await session.get(Outlet, uuid.UUID(str(candidate)))
        except ValueError:
            log.warning("kitchen_id_invalid", value=str(candidate))
            continue
        if found is not None and ((found.is_active and await _pos_allows(session, found))
                                  or await _pos_open(session, found)):
            return found
    return await get_kitchen(session)


async def kitchens_for(session: AsyncSession, point: GeoPoint,
                       postal_code: str | None = None) -> list[Outlet]:
    """The kitchens taking orders that deliver to this place, measured as
    checkout measures it (coverage)."""
    zip_code = postal_code or point.postal_code or ""
    return [c.kitchen for c in coverage(await taking_kitchens(session), point, zip_code)
            if c.is_serviceable]


async def _pos_allows(session: AsyncSession, outlet: Outlet) -> bool:
    """With "Use POS kitchens only" on, a kitchen the POS has sent and not closed."""
    from app.pos import stores as pos_stores
    return await pos_stores.allows(session, outlet)


async def _pos_open(session: AsyncSession, outlet: Outlet) -> bool:
    """In Shero POS mode a kitchen takes orders when its POS store is open and
    it is not paused here (app/pos/live.py)."""
    from app.pos import live as pos_live
    return pos_live.enabled() and await pos_live.takes_orders(session, outlet)


async def resolve_location(
    *,
    latitude: float | None = None,
    longitude: float | None = None,
    postal_code: str | None = None,
) -> GeoPoint | None:
    """Turn a shared pin or a typed ZIP into coordinates.

    A pin wins over a ZIP because it is exact. A pin shared without a ZIP
    gets the real ZIP, city and state at that spot, so the delivery address
    Uber is sent later is the customer's own, never a guessed town. Returns
    None when neither can be resolved, which is the spec's "re-ask if
    location can't be read" path.
    """
    if latitude is not None and longitude is not None:
        zip_code = (postal_code or "").strip()
        there = None if zip_code else await reverse_geocode(float(latitude), float(longitude))
        return GeoPoint(latitude=float(latitude), longitude=float(longitude),
                        postal_code=zip_code or (there.postal_code if there else ""),
                        city=there.city if there else "", state=there.state if there else "",
                        state_code=there.state_code if there else "", source="pin")
    if postal_code:
        return await geocode_postal_code(postal_code)
    return None


async def check_service(session: AsyncSession, point: GeoPoint | None, *,
                        postal_code: str | None = None,
                        require_capacity: bool = False,
                        dishes: list[str] | None = None) -> ServiceCheck:
    """Find a covering kitchen, optionally requiring a bookable delivery slot.

    Geographic-only callers retain the coverage check. Customer ordering and
    the admin address checker pass require_capacity=True for live allocation.

    In Shero POS mode (SMO India) the kitchens are the POS's open stores, and
    with `dishes` (the cart's retailer ids) only one that has every dish in
    stock can take the order (app/pos/live.py). Otherwise, with `dishes`, only
    a kitchen that has switched none of them off (services/kitchen_dishes).
    """
    from app.pos import live as pos_live
    pos_mode = pos_live.enabled()
    kitchens = await (pos_live.serving_kitchens(session) if pos_mode else taking_kitchens(session))
    if not kitchens:
        from app.pos import stores as pos_stores
        if pos_mode or pos_stores.pos_only():
            log.warning("pos_no_store_open", pos_mode=pos_mode)
            return ServiceCheck(False, None, "Our kitchens are not taking orders right now. "
                                             "Please try again a little later.")
        log.error("no_kitchen_configured")
        return ServiceCheck(False, None,
                            "No kitchen has been set up yet in the admin dashboard.")

    zip_code = postal_code or (point.postal_code if point else "") or ""
    checks = coverage(kitchens, point, zip_code)
    serving = [c for c in checks if c.is_serviceable]
    wanted = [d for d in dict.fromkeys(dishes or []) if d]
    if pos_mode and wanted and serving:
        stocked = await pos_live.stocked(session, [c.kitchen.id for c in serving], wanted)
        full = [c for c in serving if set(wanted) <= stocked.get(c.kitchen.id, set())]
        if not full:
            # Not an area problem: no kitchen name, so no out-of-area message.
            return ServiceCheck(False, None, await pos_live.missing_message(session, wanted, stocked))
        serving = full
    elif wanted and serving:
        from app.services import kitchen_dishes
        off = await kitchen_dishes.off_by_kitchen(session, [c.kitchen.id for c in serving], wanted)
        if off:
            full = [c for c in serving if not off.get(c.kitchen.id)]
            if not full:
                return ServiceCheck(False, None, await kitchen_dishes.missing_message(
                    session, wanted, off, len(serving)))
            serving = full
    # Nearest first; a kitchen with no distance (ZIP-only match) goes last.
    # sorted() is stable, so equal distances keep the primary kitchen first.
    if require_capacity and serving:
        from app.services.slots import list_available_slots

        # Rank before probing slots; keep stable primary/oldest tie breaking.
        for candidate in sorted(serving, key=lambda c: (c.distance_km is None,
                                                        c.distance_km or 0)):
            if await list_available_slots(session, candidate.kitchen, limit=1):
                log.info("kitchen_auto_allocated", outlet=candidate.kitchen.code,
                         distance_km=candidate.distance_km)
                return candidate
        # Coverage is distinct from temporary unavailability. Leave the kitchen
        # name empty so callers do not send an out-of-area notification.
        return ServiceCheck(False, None,
                            "Kitchens serving your address have no available delivery slots. "
                            "Please try again later.")
    pool = serving or checks
    best = sorted(pool, key=lambda c: (c.distance_km is None, c.distance_km or 0))[0]

    log.info("service_check", serviceable=best.is_serviceable,
             kitchen=best.kitchen.code if best.kitchen else None,
             distance=best.distance_km, kitchens=len(kitchens), covering=len(serving),
             zip=zip_code or None)
    if not best.is_serviceable:
        # Nothing covers it: report the nearest kitchen's reason, but do not
        # hand back a kitchen the order must not be placed with.
        nearest = best.kitchen
        in_radius = nearest is not None and (nearest.service_area_mode or "radius") != "zips"
        return ServiceCheck(False, best.distance_km, best.reason,
                            kitchen_name=best.kitchen_name,
                            range_km=reach_km(nearest) if in_radius else None)
    return best


def coverage(kitchens: list[Outlet], point: GeoPoint | None,
             zip_code: str) -> list[ServiceCheck]:
    """How each kitchen stands against one customer location."""
    return [_evaluate(kitchen, point, zip_code) for kitchen in kitchens]


def _evaluate(kitchen: Outlet, point: GeoPoint | None, zip_code: str) -> ServiceCheck:
    """Does this one kitchen cover the address?"""
    distance = None
    if point is not None:
        distance = round_km(haversine_km(
            point.latitude, point.longitude, kitchen.latitude, kitchen.longitude
        ))

    mode = (kitchen.service_area_mode or "radius").lower()
    reach = reach_km(kitchen)
    radius_ok = distance is not None and distance <= reach
    zip_ok = kitchen.serves_postal_code(zip_code)

    if mode == "zips":
        from app.core import locale

        ok, reason = zip_ok, (f"in the delivery {locale.postal_short()} list" if zip_ok
                              else f"outside the delivery {locale.postal_short()} list")
    elif mode == "both":
        ok = radius_ok and zip_ok
        reason = _both_reason(radius_ok, zip_ok)
    elif distance is None:
        # Radius mode with no coordinates cannot decide; fail closed.
        ok, reason = False, "could not work out how far away that is"
    else:
        ok = radius_ok
        reason = (f"{distance} km from the kitchen" if ok
                  else f"{distance} km away, beyond the {reach:g} km delivery range")
    return ServiceCheck(ok, distance, reason, kitchen_name=kitchen.name, kitchen=kitchen)


# Uber Direct's own limit: "Max Radius: 10.00 miles", in a straight line from
# the pickup. The admin setting may go lower, never higher.
UBER_MAX_MILES = 10.0


def max_km() -> float:
    """The furthest any kitchen delivers: DELIVERY_MAX_MILES (Settings page or
    .env), and never more than Uber's 10 miles whatever is stored.

    A business whose own staff deliver (DST India) has no Uber limit: its
    cap is OWN_DELIVERY_MAX_KM from its own Settings page."""
    from app.core.config import settings

    if settings.delivery_provider == "own":
        return float(settings.own_delivery_max_km or 10.0)
    miles = settings.delivery_max_miles
    if not miles or miles <= 0 or miles > UBER_MAX_MILES:
        miles = UBER_MAX_MILES
    return km(miles)


def reach_km(kitchen: Outlet) -> float:
    """How far this kitchen really delivers: its own radius, never beyond the
    cap. A kitchen set to 20 miles took an order 23.7 miles out that Uber,
    limited to 10, then refused."""
    return min(kitchen.delivery_radius_km or 0, max_km())


def _both_reason(radius_ok: bool, zip_ok: bool) -> str:
    if radius_ok and zip_ok:
        return "inside the delivery area"
    from app.core import locale

    code = locale.postal_short()
    if not radius_ok and not zip_ok:
        return f"outside the delivery range and not in the {code} list"
    if not radius_ok:
        return "beyond the delivery range"
    return f"not in the delivery {code} list"


def miles(km: float | None) -> float | None:
    """A stored km radius as the miles the admin page shows."""
    return None if km is None else round(km / KM_PER_MILE, 2)


def km(miles_value: float) -> float:
    return round(miles_value * KM_PER_MILE, 3)
