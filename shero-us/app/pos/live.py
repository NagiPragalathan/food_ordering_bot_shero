"""POS mode: the Shero POS runs SMO India's live ordering.

Switched on and off on the Settings page (Shero POS card, POS_SYNC). On, what
the POS has told us (models/pos.py) decides, in place of our own records:

    dishes on sale   those an open store has in stock: on the order page,
                     only the stores that deliver to the
                     customer's address                       on_sale_clause(), kitchens_for()
    prices           the store's price: the chosen store's on an order, the
                     lowest open store's on the menu page     prices()
    kitchens         the stores that sent a menu and are not closed, whose
                     kitchen is not paused here either, with every dish of
                     the cart in stock                        serving_kitchens(), stocked()
    hours            the store's hours, once it has sent them hours_for()
    tax and charges  each dish's GST and packaging charges    bill_for() (services/pricing.py)
    new dishes       a dish the POS sells that we do not have joins our menu,
                     hidden from our own menu                 adopt()

and the kitchen's statuses act on the order (app/pos/web.py), while paid
orders and their later steps go to the POS (app/pos/outbound.py).

Off: none of this. The menu, stock, prices, kitchens and hours are our own
database's, exactly as before, and the POS's calls are only recorded; except
that with the Settings page's "Kitchens open and close with the POS" on, a
kitchen also takes its store's hours (hours_for, app/pos/stores.py).
"""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Category, Cuisine, MenuItem, Outlet
from app.db.models.pos import PosStore, PosStoreItem

log = get_logger(__name__)

# Where a dish the POS sells goes in our menu when its store sent no cuisine.
FALLBACK_CUISINE = "Shero Kitchen"
ZERO = Decimal("0.00")

_from_pos: ContextVar[bool] = ContextVar("pos_from_pos", default=False)


def enabled() -> bool:
    """POS mode: SMO India, with the Settings page's Shero POS switch on."""
    return tenants.current() == tenants.DST and settings.pos_sync_on


@contextmanager
def from_pos():
    """While the POS's own status is applied: what it told us is not sent back."""
    token = _from_pos.set(True)
    try:
        yield
    finally:
        _from_pos.reset(token)


def applying_pos_status() -> bool:
    return _from_pos.get()


# --- which stores and dishes ------------------------------------------------------------------
def open_store():
    """A store taking orders: it sent its menu, has not closed (no store toggle
    yet counts as open), and its kitchen is not paused here. The POS's toggle
    and the Kitchens page's Pause both count: either one stops it."""
    return and_(PosStore.menu_pushed_at.is_not(None),
                or_(PosStore.ordering_enabled.is_(None), PosStore.ordering_enabled.is_(True)),
                PosStore.outlet_id.in_(select(Outlet.id).where(Outlet.is_active.is_(True))))


def sellable():
    """A store's dish that can be ordered: offered, in stock, one of our dishes."""
    clause = and_(PosStoreItem.offered.is_(True), PosStoreItem.in_stock.is_(True),
                  PosStoreItem.menu_item_id.is_not(None))
    return and_(clause, PosStoreItem.price > 0) if settings.price_required else clause


def on_sale_clause(outlet_ids=None):
    """services/menu.on_sale in POS mode: a dish an open store sells right now.

    `outlet_ids`: only these kitchens' dishes (kitchens_for: the ones that
    deliver to the customer). None is every open store; empty is nothing."""
    sold = (select(PosStoreItem.menu_item_id)
            .join(PosStore, PosStore.id == PosStoreItem.store_id)
            .where(sellable(), open_store()))
    if outlet_ids is not None:
        sold = sold.where(PosStore.outlet_id.in_(list(outlet_ids)))
    return MenuItem.id.in_(sold)


async def prices(session: AsyncSession, menu_item_ids, *,
                 outlet_id: uuid.UUID | None = None,
                 outlet_ids=None) -> dict[uuid.UUID, Decimal]:
    """The POS price of each dish: at that kitchen when one is given (only the
    dishes it sells now), else the lowest among the open stores (only these,
    with `outlet_ids`)."""
    ids = list(dict.fromkeys(menu_item_ids))
    found: dict[uuid.UUID, Decimal] = {}
    for start in range(0, len(ids), 400):
        query = (select(PosStoreItem.menu_item_id, func.min(PosStoreItem.price))
                 .join(PosStore, PosStore.id == PosStoreItem.store_id)
                 .where(PosStoreItem.menu_item_id.in_(ids[start:start + 400]), sellable())
                 .group_by(PosStoreItem.menu_item_id))
        query = (query.where(PosStore.outlet_id == outlet_id) if outlet_id
                 else query.where(open_store()))
        if outlet_ids is not None and not outlet_id:
            query = query.where(PosStore.outlet_id.in_(list(outlet_ids)))
        found.update({item_id: Decimal(price) for item_id, price in await session.execute(query)})
    return found


async def store_of(session: AsyncSession, outlet_id) -> PosStore | None:
    if not outlet_id:
        return None
    return (await session.execute(select(PosStore).where(
        PosStore.outlet_id == outlet_id))).scalar_one_or_none()


async def serving_kitchens(session: AsyncSession) -> list[Outlet]:
    """The kitchens taking orders in POS mode: the open stores, not paused here."""
    return list((await session.execute(
        select(Outlet).join(PosStore, PosStore.outlet_id == Outlet.id).where(open_store())
        .order_by(Outlet.is_primary.desc(), Outlet.created_at))).scalars())


async def kitchens_for(session: AsyncSession, point, postal_code: str | None = None
                       ) -> list[Outlet]:
    """The open stores that deliver to this place, measured as checkout does
    (services/kitchen.coverage): the kitchens whose dishes a customer there
    can order, so the only ones their menu shows."""
    from app.services.kitchen import coverage

    zip_code = postal_code or (point.postal_code if point else "") or ""
    return [c.kitchen for c in coverage(await serving_kitchens(session), point, zip_code)
            if c.is_serviceable]


async def takes_orders(session: AsyncSession, outlet: Outlet) -> bool:
    return bool((await session.execute(select(PosStore.id).where(
        PosStore.outlet_id == outlet.id, open_store()))).first())


async def stocked(session: AsyncSession, outlet_ids, retailer_ids) -> dict[uuid.UUID, set[str]]:
    """Of these dishes (our retailer ids), which each kitchen sells now."""
    wanted = list(dict.fromkeys(retailer_ids))
    found: dict[uuid.UUID, set[str]] = {}
    if not wanted or not outlet_ids:
        return found
    rows = await session.execute(
        select(PosStore.outlet_id, MenuItem.retailer_id)
        .join(PosStoreItem, PosStoreItem.store_id == PosStore.id)
        .join(MenuItem, MenuItem.id == PosStoreItem.menu_item_id)
        .where(PosStore.outlet_id.in_(list(outlet_ids)), MenuItem.retailer_id.in_(wanted),
               sellable()))
    for outlet_id, retailer_id in rows:
        found.setdefault(outlet_id, set()).add(retailer_id)
    return found


async def missing_message(session: AsyncSession, dishes: list[str],
                          stocked_by: dict[uuid.UUID, set[str]]) -> str:
    """Why no kitchen near the customer can take this cart, for the customer."""
    anywhere = set().union(*stocked_by.values()) if stocked_by else set()
    gone = [d for d in dict.fromkeys(dishes) if d not in anywhere]
    if gone:
        names = dict((await session.execute(select(MenuItem.retailer_id, MenuItem.name).where(
            MenuItem.retailer_id.in_(gone)))).all())
        listed = ", ".join(names.get(d, d) for d in gone)
        return (f"Sorry, the kitchens that deliver to you don't have {listed} right now. "
                "Please remove it from your cart and try again.")
    return ("Sorry, no single kitchen that delivers to you has everything in your cart right now. "
            "Please remove a dish or two and try again.")


def uses_pos_hours() -> bool:
    """The POS's hours stand in for a kitchen's own: SMO India, in POS mode or
    with kitchens following their store (Settings page)."""
    return tenants.current() == tenants.DST and (settings.pos_sync_on
                                                 or settings.pos_kitchen_sync_on)


async def hours_for(session: AsyncSession, outlet: Outlet) -> dict | None:
    """The week a POS kitchen's delivery times are made from and checked
    against (services/slots.py): its store's hours from the POS while they
    stand in for ours (uses_pos_hours) and once it sent them, otherwise the
    kitchen's own. Its own are given too, not None, so that the times made
    under the POS's hours stop being offered as soon as that is switched off.
    None for a kitchen the POS never named: its own hours, as always."""
    if tenants.current() != tenants.DST:
        return None
    store = await store_of(session, outlet.id)
    if store is None:
        return None
    if uses_pos_hours() and store.operating_hours is not None:
        return store.operating_hours
    return outlet.operating_hours or {}


# --- tax and charges ------------------------------------------------------------------------
@dataclass
class Bill:
    """A store's GST rate and packaging per unit for each dish (our retailer ids)."""

    rates: dict[str, Decimal] = field(default_factory=dict)          # percent
    charges: dict[str, Decimal] = field(default_factory=dict)        # per unit, INR
    charge_tax: dict[str, Decimal] = field(default_factory=dict)     # GST on that, per unit
    tax_names: dict[str, str] = field(default_factory=dict)


def _amount(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return ZERO


async def bill_for(session: AsyncSession, outlet: Outlet | None, retailer_ids) -> Bill | None:
    """The chosen store's tax and charges for these dishes, from its menu push.
    None outside POS mode or for a kitchen that is not a POS store."""
    if not enabled() or outlet is None:
        return None
    store = await store_of(session, outlet.id)
    if store is None or store.menu_pushed_at is None:
        return None
    parts = store.bill_components or {}
    taxes = {t["id"]: _amount(t.get("value")) for t in parts.get("taxes") or [] if t.get("id")}
    tax_name = {t["id"]: str(t.get("name") or t["id"]) for t in parts.get("taxes") or [] if t.get("id")}
    charges = {c["id"]: c for c in parts.get("charges") or [] if c.get("id")}
    bill = Bill()
    rows = await session.execute(
        select(MenuItem.retailer_id, PosStoreItem.tax_ids, PosStoreItem.charge_ids)
        .join(PosStoreItem, PosStoreItem.menu_item_id == MenuItem.id)
        .where(PosStoreItem.store_id == store.id, MenuItem.retailer_id.in_(list(retailer_ids))))
    for retailer_id, tax_ids, charge_ids in rows:
        bill.rates[retailer_id] = sum((taxes.get(t, ZERO) for t in tax_ids or []), ZERO)
        bill.tax_names[retailer_id] = " + ".join(tax_name.get(t, t) for t in tax_ids or []) or "GST 0%"
        per_unit, its_tax = ZERO, ZERO
        for charge_id in charge_ids or []:
            charge = charges.get(charge_id) or {}
            value = _amount(charge.get("value"))
            per_unit += value
            rate = sum((taxes.get(t, ZERO) for t in charge.get("taxes") or []), ZERO)
            its_tax += value * rate / Decimal("100")
        bill.charges[retailer_id], bill.charge_tax[retailer_id] = per_unit, its_tax
    return bill


# --- a dish the POS sells that we do not have -----------------------------------------------
def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:80] or "dishes"


async def _cuisine(session: AsyncSession, name: str | None) -> Cuisine:
    title = (name or "").strip() or FALLBACK_CUISINE
    slug = _slug(title)
    found = (await session.execute(select(Cuisine).where(
        or_(func.lower(Cuisine.name) == title.lower(), Cuisine.slug == slug)))).scalars().first()
    if found is None:
        position = int(await session.scalar(select(func.coalesce(func.max(Cuisine.position), 0))) or 0)
        found = Cuisine(name=title[:80], slug=slug, position=position + 1, is_active=True)
        session.add(found)
        await session.flush()
    return found


async def _category(session: AsyncSession, cuisine: Cuisine, name: str) -> Category:
    title = (name or "").strip() or "Dishes"
    slug = _slug(title)
    found = (await session.execute(select(Category).where(
        Category.cuisine_id == cuisine.id, Category.slug == slug))).scalars().first()
    if found is None:
        position = int(await session.scalar(select(func.coalesce(func.max(Category.position), 0))
                                            .where(Category.cuisine_id == cuisine.id)) or 0)
        found = Category(cuisine_id=cuisine.id, name=title[:120], slug=slug,
                         position=position + 1, is_active=True)
        session.add(found)
        await session.flush()
    return found


async def adopt(session: AsyncSession, store: PosStore | None = None) -> int:
    """Add to our menu each dish the POS sells (offered) that we do not have:
    under the store's cuisine and the POS section, at the POS price, with its
    name, description and photo. Hidden from our own menu (not available), so
    with POS mode off nothing changes for customers. Returns how many."""
    query = (select(PosStoreItem, PosStore).join(PosStore, PosStore.id == PosStoreItem.store_id)
             .where(PosStoreItem.menu_item_id.is_(None), PosStoreItem.offered.is_(True)))
    if store is not None:
        query = query.where(PosStoreItem.store_id == store.id)
    added = 0
    for item, its_store in (await session.execute(query)).all():
        dish = (await session.execute(select(MenuItem).where(
            func.lower(MenuItem.retailer_id) == item.code_key))).scalars().first()
        if dish is None:
            sections = {str(c.get("id")): c.get("name") for c in its_store.categories or []}
            category = await _category(session, await _cuisine(session, its_store.cuisine),
                                       sections.get(item.category_id or "", "") or "Dishes")
            dish = MenuItem(category_id=category.id, retailer_id=item.code_key[:120],
                            name=item.name, description=item.description, image_url=item.image_url,
                            price=item.price, position=item.sort_order, is_available=False)
            session.add(dish)
            await session.flush()
            added += 1
        item.menu_item_id = dish.id
    if added:
        log.info("pos_dishes_added", added=added)
    await session.flush()
    return added


# --- the restaurant cancels -----------------------------------------------------------------
async def cancel_by_restaurant(session: AsyncSession, order, reason: str | None) -> str:
    """RESTAURANT_CANCELLED in POS mode: as the Ops API's cancel does - the
    order cancelled, any rider released, the customer told and refunded in
    full. What happened, for the sync log."""
    from app.core.exceptions import PaymentError
    from app.db.models import Customer, OrderStage, PaymentStatus
    from app.integrations.gallabox import templates as tpl
    from app.integrations.gallabox.client import gallabox
    from app.services import crm_sync, orders, payments, shiprocket_booking, slots

    from app.services import order_edit
    customer = await session.get(Customer, order.customer_id)
    orders.set_stage(order, OrderStage.CANCELLED)
    # The kitchen's reason, on the order (owner, 19 Dec 2026: "why refunded
    # this": DST-261218-WZR09 showed Refunded with no word that the kitchen
    # cancelled it as a test order).
    why = ("Cancelled by the kitchen (POS)" + (f": {reason.strip()}" if (reason or "").strip() else ""))[:300]
    order.cancel_reason = why
    order_edit.record(order, "Kitchen POS", why)
    await session.flush()
    done = ["cancelled"]
    if shiprocket_booking.can_cancel(order):
        released = await shiprocket_booking.cancel_booking(session, order)
        done.append("rider released" if released.ok else f"rider not released: {released.message}")
    if customer is not None:
        try:
            await gallabox.send_template(customer.whatsapp_number, tpl.ORDER_CANCELLED,
                                         order.order_number)
            done.append("customer told")
        except Exception as exc:  # noqa: BLE001 - the cancel stands
            log.error("pos_cancel_message_failed", order_number=order.order_number, error=str(exc))
    if (order.payment_status == PaymentStatus.PAID and order.stripe_payment_intent_id
            and customer is not None):
        try:
            await payments.refund_order(session, order, customer, reason=why)
            done.append("refunded in full")
        except PaymentError as exc:
            log.error("pos_cancel_refund_failed", order_number=order.order_number, error=str(exc))
            done.append(f"refund failed, to be done by hand: {exc}"[:150])
    else:
        await slots.release_holds_for_order(session, order.id, reason="cancelled")
        done.append("no payment to refund (test order)")
    await crm_sync.push_order_stage(order, OrderStage(order.stage))
    log.info("pos_restaurant_cancelled", order_number=order.order_number, reason=reason,
             outcome="; ".join(done))
    return "; ".join(done)
