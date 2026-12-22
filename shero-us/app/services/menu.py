"""Reading the menu for the bot.

The menu now lives in this database (managed through the admin dashboard and
imported from the client's sheet), not in the Meta catalogue.

Everything here returns plain dataclasses rather than ORM rows, so a handler
can stash them in the conversation context without dragging a session around.

Navigation exists because WhatsApp caps a list message at 10 rows and the menu
has 287 items: cuisine -> category (paged) -> items.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Category, Cuisine, MenuItem

log = get_logger(__name__)

# One row of a WhatsApp list is reserved for "More" when paging.
PAGE_SIZE = 9


@dataclass(frozen=True)
class CuisineOption:
    slug: str
    name: str
    item_count: int


@dataclass(frozen=True)
class CategoryOption:
    slug: str
    name: str
    item_count: int


@dataclass(frozen=True)
class ItemOption:
    retailer_id: str
    name: str
    price: Decimal
    currency: str
    pack_size: str | None
    serves: str | None
    # Empty for every row in the client's sheet today; the web storefront
    # draws a placeholder rather than a broken image.
    image_url: str | None = None
    description: str | None = None

    @property
    def price_display(self) -> str:
        symbol = {"USD": "$", "INR": "₹", "EUR": "€",
                  "GBP": "£"}.get(self.currency.upper(), "")
        return f"{symbol}{self.price:.2f}"

    @property
    def subtitle(self) -> str:
        """Short line under the name in a list row."""
        parts = [self.price_display]
        if self.pack_size:
            parts.append(self.pack_size)
        if self.serves:
            parts.append(self.serves)
        return " · ".join(parts)



def on_sale(outlet_ids=None):
    """A dish customers can order: switched on. For a business that requires
    a price (PRICE_REQUIRED: DST India, whose ERP rows can have no Mrp) also
    priced above zero, so nothing is sold at nothing even if switched on by
    mistake. Shero US sells every switched-on dish, as it always has.

    In Shero POS mode (SMO India, Settings page) the POS decides instead: a
    dish is on sale when an open store has it in stock (app/pos/live.py);
    with `outlet_ids` (the kitchens that deliver to the customer), only one of
    those.

    Off POS mode, `outlet_ids` leaves out a dish switched off at every one of
    those kitchens (Shero USA's per-kitchen switch, services/kitchen_dishes)."""
    from app.pos import live as pos_live
    if pos_live.enabled():
        return pos_live.on_sale_clause(outlet_ids)
    available = MenuItem.is_available.is_(True)
    if outlet_ids:
        from app.services import kitchen_dishes
        available = available & kitchen_dishes.offered_by_any(outlet_ids)
    return available & (MenuItem.price > 0) if settings.price_required else available

async def list_cuisines(session: AsyncSession, *, outlet_ids=None) -> list[CuisineOption]:
    """Active cuisines that actually have something available to order
    (`outlet_ids`: from these kitchens, in POS mode - see on_sale)."""
    rows = await session.execute(
        select(Cuisine, func.count(MenuItem.id))
        .join(Category, Category.cuisine_id == Cuisine.id)
        .join(MenuItem, MenuItem.category_id == Category.id)
        .where(Cuisine.is_active.is_(True),
               Category.is_active.is_(True),
               on_sale(outlet_ids))
        .group_by(Cuisine.id)
        .order_by(Cuisine.position, Cuisine.name)
    )
    return [
        CuisineOption(slug=cuisine.slug, name=cuisine.name, item_count=int(count))
        for cuisine, count in rows.all()
    ]


async def list_categories(session: AsyncSession, cuisine_slug: str, *,
                          outlet_ids=None) -> list[CategoryOption]:
    """Categories in a cuisine that have available items."""
    rows = await session.execute(
        select(Category, func.count(MenuItem.id))
        .join(Cuisine, Category.cuisine_id == Cuisine.id)
        .join(MenuItem, MenuItem.category_id == Category.id)
        .where(Cuisine.slug == cuisine_slug,
               Cuisine.is_active.is_(True),
               Category.is_active.is_(True),
               on_sale(outlet_ids))
        .group_by(Category.id)
        .order_by(Category.position, Category.name)
    )
    return [
        CategoryOption(slug=category.slug, name=category.name,
                       item_count=int(count))
        for category, count in rows.all()
    ]


async def list_items(session: AsyncSession, cuisine_slug: str,
                     category_slug: str, *, outlet_ids=None) -> list[ItemOption]:
    rows = await session.execute(
        select(MenuItem)
        .join(Category, MenuItem.category_id == Category.id)
        .join(Cuisine, Category.cuisine_id == Cuisine.id)
        .where(Cuisine.slug == cuisine_slug,
               Category.slug == category_slug,
               on_sale(outlet_ids))
        .order_by(MenuItem.position, MenuItem.name)
    )
    return await _options(session, list(rows.scalars()), outlet_ids=outlet_ids)


async def _options(session: AsyncSession, items: list[MenuItem], *,
                   outlet=None, outlet_ids=None) -> list[ItemOption]:
    """Dishes as options, at our price - or, in Shero POS mode, at the POS's:
    the chosen kitchen's when there is one (dishes it does not sell now are
    left out), else the lowest of the open stores (of `outlet_ids`, if given)."""
    from app.pos import live as pos_live
    if not pos_live.enabled():
        return [_to_option(item) for item in items]
    price = await pos_live.prices(session, [item.id for item in items],
                                  outlet_id=outlet.id if outlet is not None else None,
                                  outlet_ids=outlet_ids)
    return [_to_option(item, price[item.id]) for item in items if item.id in price]


async def cuisine_slug_for(session: AsyncSession, retailer_id: str) -> str | None:
    """The cuisine a dish belongs to, as Customer.cuisine_preference keeps it."""
    return (await session.execute(
        select(Cuisine.slug)
        .join(Category, Category.cuisine_id == Cuisine.id)
        .join(MenuItem, MenuItem.category_id == Category.id)
        .where(MenuItem.retailer_id == retailer_id)
    )).scalar_one_or_none()


async def get_by_retailer_ids(session: AsyncSession, retailer_ids: list[str], *,
                              outlet=None) -> dict[str, ItemOption]:
    """Look up cart lines. Unavailable items are deliberately excluded.

    `outlet`: the kitchen the order goes to. In Shero POS mode its prices, and
    only what it sells now; otherwise only what it has not switched off
    (services/kitchen_dishes)."""
    if not retailer_ids:
        return {}
    from app.pos import live as pos_live
    from app.services import kitchen_dishes
    query = select(MenuItem).where(MenuItem.retailer_id.in_(retailer_ids), on_sale())
    if outlet is not None and not pos_live.enabled():
        query = query.where(kitchen_dishes.offered_at(outlet.id))
    rows = await session.execute(query)
    options = await _options(session, list(rows.scalars()), outlet=outlet)
    return {option.retailer_id: option for option in options}


async def names_for(session: AsyncSession,
                     retailer_ids: list[str]) -> dict[str, str]:
    """Names for ids regardless of availability.

    Used only for error messages: telling a customer "Beans Sambar is no
    longer available" beats showing them a slug.
    """
    if not retailer_ids:
        return {}
    rows = await session.execute(
        select(MenuItem.retailer_id, MenuItem.name)
        .where(MenuItem.retailer_id.in_(retailer_ids))
    )
    return {retailer_id: name for retailer_id, name in rows.all()}


async def search_items(session: AsyncSession, term: str, *,
                       cuisine_slug: str | None = None,
                       limit: int = 9) -> list[ItemOption]:
    """Free-text dish search, so a customer can type 'biryani' and find it."""
    cleaned = (term or "").strip().lower()
    if len(cleaned) < 3:
        return []

    query = (
        select(MenuItem)
        .join(Category, MenuItem.category_id == Category.id)
        .join(Cuisine, Category.cuisine_id == Cuisine.id)
        .where(on_sale(),
               Cuisine.is_active.is_(True),
               func.lower(MenuItem.name).like(f"%{cleaned}%"))
    )
    if cuisine_slug:
        query = query.where(Cuisine.slug == cuisine_slug)

    rows = await session.execute(query.order_by(MenuItem.name).limit(limit))
    return await _options(session, list(rows.scalars()))


def paginate(options: list, page: int) -> tuple[list, bool]:
    """Slice a list for one WhatsApp page. Returns (rows, has_more)."""
    page = max(page, 0)
    start = page * PAGE_SIZE
    window = options[start:start + PAGE_SIZE]
    return window, len(options) > start + PAGE_SIZE


def _to_option(item: MenuItem, price: Decimal | None = None) -> ItemOption:
    return ItemOption(
        retailer_id=item.retailer_id,
        name=item.name,
        price=Decimal(item.price if price is None else price),
        currency=item.currency,
        pack_size=item.pack_size,
        serves=item.serves,
        image_url=item.image_url,
        description=item.description,
    )


async def needs_price(session: AsyncSession) -> int:
    """Dishes on the menu with no price yet (an ERP row without an Mrp)."""
    rows = await session.execute(select(MenuItem.id).where(MenuItem.price <= 0))
    return len(rows.all())
