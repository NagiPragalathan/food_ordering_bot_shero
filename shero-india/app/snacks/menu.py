"""The Sweet & Snacks menu: categories, and each product with its pack sizes
(200 g, 400 g...), each pack's price and the kitchen's PPP (what the kitchen
is paid for it, for Payouts; admins only).

Kept as one setting (SNACKS_MENU) and edited on the admin page's Menu tab.
Until the team saves a menu of its own, a sample menu stands in (`sample`
is True), so the shop page can be tried; the admin page says so.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from decimal import Decimal

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.db.models import AppSetting

KEY = "SNACKS_MENU"
CACHE_SECONDS = 30
NAME_MAX, DESCRIPTION_MAX, PACKS_MAX = 80, 300, 6
# The flow image's categories (6. Browse Categories), and Gift Boxes for the
# one-time and gift menus (20, 21).
DEFAULT_CATEGORIES = [("sweets", "Sweets"), ("savoury", "Savoury Snacks"),
                      ("festival", "Festival Specials"), ("combos", "Family Combos"),
                      ("gift", "Gift Boxes")]
ICONS = {"sweets": "🍬", "savoury": "🥨", "festival": "🪔", "combos": "👨‍👩‍👧", "gift": "🎁"}


class MenuError(ValueError):
    pass


class Pack(BaseModel):
    id: str = Field(min_length=1, max_length=20)
    label: str = Field(min_length=1, max_length=20)
    price: Decimal = Field(ge=0, le=Decimal("1000000"))
    ppp: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("1000000"))


class Category(BaseModel):
    slug: str = Field(min_length=1, max_length=30)
    name: str = Field(min_length=1, max_length=40)


class Product(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
    name: str = Field(min_length=1, max_length=NAME_MAX)
    description: str = Field(default="", max_length=DESCRIPTION_MAX)
    category: str = Field(min_length=1, max_length=30)
    picture: str = Field(default="", max_length=500)
    veg: bool = True
    on_menu: bool = True
    packs: list[Pack] = Field(min_length=1, max_length=PACKS_MAX)

    @field_validator("name", "description", mode="before")
    @classmethod
    def _tidy(cls, value):
        return " ".join(str(value or "").split())

    def pack(self, pack_id: str) -> Pack | None:
        return next((p for p in self.packs if p.id == pack_id), None)

    @property
    def from_price(self) -> Decimal:
        return min(p.price for p in self.packs)


class SnackMenu(BaseModel):
    categories: list[Category] = Field(default_factory=lambda: [
        Category(slug=s, name=n) for s, n in DEFAULT_CATEGORIES])
    products: list[Product] = Field(default_factory=list)
    # Not saved: True while the sample menu stands in.
    sample: bool = Field(default=False, exclude=True)

    def product(self, product_id: str) -> Product | None:
        return next((p for p in self.products if p.id == product_id), None)

    def category_name(self, slug: str) -> str:
        return next((c.name for c in self.categories if c.slug == slug), slug)

    def on_menu(self, category: str | None = None) -> list[Product]:
        return [p for p in self.products
                if p.on_menu and (not category or category == "all" or p.category == category)]


def _pack(label: str, price: str, ppp: str) -> Pack:
    return Pack(id=slug(label), label=label, price=Decimal(price), ppp=Decimal(ppp))


def sample_menu() -> SnackMenu:
    """A few products to try the shop with: the team replaces them."""
    rows = [
        ("mysore-pak", "Mysore Pak", "sweets", "Ghee-rich, melt-in-the-mouth Mysore Pak.",
         [("200g", "180", "120"), ("400g", "340", "230")]),
        ("kaju-katli", "Kaju Katli", "sweets", "Classic cashew fudge with a silver finish.",
         [("200g", "260", "180"), ("400g", "500", "350")]),
        ("besan-ladoo", "Besan Ladoo", "sweets", "Roasted gram flour ladoos with cardamom.",
         [("200g", "160", "105"), ("400g", "300", "200")]),
        ("thenkuzhal-murukku", "Thenkuzhal Murukku", "savoury",
         "Crisp rice-flour murukku, made the traditional way.",
         [("200g", "120", "75"), ("400g", "220", "140")]),
        ("ribbon-pakoda", "Ribbon Pakoda", "savoury", "Crunchy ribbon pakoda with a hint of spice.",
         [("200g", "110", "70"), ("400g", "200", "130")]),
        ("madras-mixture", "Madras Mixture", "savoury",
         "A spicy mix of sev, boondi, peanuts and curry leaves.",
         [("200g", "100", "65"), ("400g", "190", "120")]),
        ("adhirasam", "Adhirasam", "festival", "Jaggery and rice festive sweet, fried in ghee.",
         [("6 pcs", "180", "115"), ("12 pcs", "340", "220")]),
        ("festive-assorted", "Festive Assorted Sweets", "festival",
         "A box of the season's favourite sweets.", [("500g", "450", "300")]),
        ("family-combo", "Family Snack Combo", "combos",
         "Mysore Pak, Murukku and Mixture: 200 g each, for the family.",
         [("600g", "380", "250")]),
        ("tea-time-combo", "Tea-Time Combo", "combos",
         "Ribbon Pakoda, Mixture and Besan Ladoo for evening tea.", [("600g", "360", "235")]),
        ("diwali-gift-box", "Festival Gift Box", "gift",
         "Six sweets and snacks in a festive gift box.", [("1 box", "799", "520")]),
        ("premium-gift-box", "Premium Gift Box", "gift",
         "Kaju Katli, Mysore Pak and dry-fruit ladoos in a keepsake box.",
         [("1 box", "1299", "850")]),
    ]
    products = [Product(id=pid, name=name, category=cat, description=text,
                        packs=[_pack(*p) for p in packs]) for pid, name, cat, text, packs in rows]
    return SnackMenu(products=products, sample=True)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:20] or "pack"


_cache: tenants.PerTenant[list] = tenants.PerTenant(lambda: [0.0, None])


def parse(raw: str | None) -> SnackMenu:
    if not (raw or "").strip():
        return sample_menu()
    try:
        data = json.loads(raw)
        return SnackMenu.model_validate(data if isinstance(data, dict) else {})
    except (ValueError, ValidationError):
        return sample_menu()


async def load(session: AsyncSession, *, fresh: bool = False) -> SnackMenu:
    cached = _cache.get()
    if cached[1] is not None and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()
    menu = parse(row.value if row else None)
    _cache.set([time.monotonic(), menu])
    return menu


async def save(session: AsyncSession, menu: SnackMenu, actor: str) -> SnackMenu:
    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()
    if row is None:
        row = AppSetting(key=KEY, is_secret=False)
        session.add(row)
    menu = SnackMenu.model_validate(menu.model_dump())       # sample no more
    row.value = menu.model_dump_json()
    row.updated_by = actor
    await session.flush()
    clear_cache()
    return menu


def clear_cache() -> None:
    _cache.clear()


def readable(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        where = ".".join(str(p) for p in error.get("loc", ()) if p != "__root__")
        message = str(error.get("msg", "")).removeprefix("Value error, ")
        parts.append(f"{where.replace('_', ' ')}: {message}" if where else message)
    return "; ".join(parts)


def packs_from_form(labels: list[str], prices: list[str], ppps: list[str]) -> list[Pack]:
    """The admin form's pack rows ("200g", "180", "120") as packs; blank rows
    are skipped. Raises MenuError."""
    packs: list[Pack] = []
    for index, label in enumerate(labels):
        label = " ".join(str(label or "").split())
        price = str(prices[index] if index < len(prices) else "").strip()
        ppp = str(ppps[index] if index < len(ppps) else "").strip()
        if not label and not price:
            continue
        if not label or not price:
            raise MenuError(f"Pack {index + 1}: give its size and its price.")
        try:
            pack = Pack(id=slug(label), label=label[:20], price=Decimal(price),
                        ppp=Decimal(ppp or "0"))
        except (ValidationError, ArithmeticError, ValueError):
            raise MenuError(f"Pack {label}: the price and PPP must be amounts, such as 180.")
        if any(p.id == pack.id for p in packs):
            raise MenuError(f"Two packs are called {label}.")
        packs.append(pack)
    if not packs:
        raise MenuError("Give at least one pack size with its price.")
    return packs


async def put_product(session: AsyncSession, data: dict, actor: str) -> Product:
    """Add a product, or change one (data["id"] names it)."""
    menu = await load(session, fresh=True)
    products = list(menu.products)
    try:
        product = Product.model_validate(data)
    except ValidationError as exc:
        raise MenuError(readable(exc)) from None
    if not any(c.slug == product.category for c in menu.categories):
        raise MenuError("Choose one of the menu's categories.")
    at = next((i for i, p in enumerate(products) if p.id == product.id), None)
    if at is None:
        products.append(product)
    else:
        products[at] = product
    await save(session, SnackMenu(categories=menu.categories, products=products), actor)
    return product


async def remove_product(session: AsyncSession, product_id: str, actor: str) -> Product:
    menu = await load(session, fresh=True)
    found = menu.product(product_id)
    if found is None:
        raise MenuError("That product is no longer on the menu.")
    await save(session, SnackMenu(categories=menu.categories,
                                  products=[p for p in menu.products if p.id != product_id]),
               actor)
    return found


async def set_on_menu(session: AsyncSession, product_id: str, on: bool, actor: str) -> Product:
    menu = await load(session, fresh=True)
    found = menu.product(product_id)
    if found is None:
        raise MenuError("That product is no longer on the menu.")
    found = found.model_copy(update={"on_menu": on})
    await save(session, SnackMenu(categories=menu.categories,
                                  products=[found if p.id == product_id else p
                                            for p in menu.products]), actor)
    return found


async def put_categories(session: AsyncSession, names: dict[str, str], new: str,
                         actor: str) -> SnackMenu:
    """Rename categories ({slug: name}) and add one (`new`, by its name)."""
    menu = await load(session, fresh=True)
    categories = [Category(slug=c.slug, name=" ".join(str(names.get(c.slug) or c.name).split())[:40]
                           or c.name) for c in menu.categories]
    new = " ".join((new or "").split())[:40]
    if new:
        code = slug(new)
        if any(c.slug == code for c in categories):
            raise MenuError(f"There is already a category called {new}.")
        categories.append(Category(slug=code, name=new))
    return await save(session, SnackMenu(categories=categories, products=menu.products), actor)
