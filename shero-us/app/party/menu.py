"""Party Orders' own menu: dishes sold by the tray (or by the piece), each
size with its price and its PPP.

    price   what the customer pays for one of that size: the party page, the
            bill, the payment
    PPP     what that size costs Shero (the partner's price): for the team on
            the admin page (admins only), never shown to a customer

Saved as one setting (PARTY_MENU) and uploaded on the admin page's Menu tab as
a CSV, one row per dish and size:

    Code, Category, Dish, Description, Size, Price, PPP, Picture, On menu

A dish's rows share its code, and its name, category, description and picture
are read from its first row. One dish can also be added, changed or taken off
on the Menu tab itself (with_dish, without_dish): the same checks as a row. A size is sold under the dish's code and the
size ("P01-small-tray"): that is what a cart keeps. With no party menu saved,
or none of it on the menu, the party page shows the everyday menu as before
(the Cuisines setting).
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import csv_safe, tenants
from app.db.models import AppSetting

KEY = "PARTY_MENU"
CACHE_SECONDS = 30
MAX_BYTES = 2 * 2**20
MAX_ROWS = 3000
MAX_SIZES = 6
MAX_PRICE = Decimal("100000")
COLUMNS = ["Code", "Category", "Dish", "Description", "Size", "Price", "PPP", "Picture",
           "On menu"]
DEFAULT_CATEGORY = "Party menu"

# The file's columns, matched by name in any case and spacing.
HEADERS: dict[str, tuple[str, ...]] = {
    "code": ("code", "dish code", "item code", "id"),
    "category": ("category", "section", "course"),
    "dish": ("dish", "item", "name", "dish name", "item name"),
    "description": ("description", "details"),
    "size": ("size", "tray", "tray size", "pack", "pack size"),
    "price": ("price", "customer price", "selling price", "customer copy price"),
    "ppp": ("ppp", "ppp price", "partner price"),
    "picture": ("picture", "image", "image url", "photo", "picture url", "photo url"),
    "on_menu": ("on menu", "available", "active"),
}
NO = {"no", "n", "false", "0", "off", "hidden", "hide"}


class MenuError(ValueError):
    """A file that cannot become the menu: what to tell the team."""


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


class Size(BaseModel):
    label: str
    price: Decimal
    ppp: Decimal | None = None
    on_menu: bool = True

    @property
    def key(self) -> str:
        return slug(self.label)


class Dish(BaseModel):
    code: str
    name: str
    category: str = DEFAULT_CATEGORY
    description: str = ""
    picture: str = ""
    sizes: list[Size] = Field(default_factory=list)

    def size_id(self, size: Size) -> str:
        return f"{self.code}-{size.key}"

    def on_sale(self) -> list[Size]:
        return [size for size in self.sizes if size.on_menu]

    def line_name(self, size: Size) -> str:
        """The dish and its size, as a cart line, the bill and WhatsApp show it."""
        return f"{self.name} · {size.label}"


class PartyMenu(BaseModel):
    dishes: list[Dish] = Field(default_factory=list)

    @property
    def active(self) -> bool:
        """Something on it to sell: the party page shows this menu."""
        return any(dish.on_sale() for dish in self.dishes)

    def find(self, size_id: str) -> tuple[Dish, Size] | None:
        """The dish and size a cart line's id is, while it is on the menu."""
        for dish in self.dishes:
            for size in dish.on_sale():
                if dish.size_id(size) == size_id:
                    return dish, size
        return None

    def categories(self, *, hidden: bool = False) -> list[tuple[str, list[Dish]]]:
        """The dishes on sale (and with `hidden`, those off the menu too) by
        category, both in the file's order."""
        found: dict[str, list[Dish]] = {}
        for dish in self.dishes:
            if hidden or dish.on_sale():
                found.setdefault(dish.category or DEFAULT_CATEGORY, []).append(dish)
        return list(found.items())

    def counts(self) -> dict[str, int]:
        return {"dishes": len(self.dishes),
                "sizes": sum(len(dish.sizes) for dish in self.dishes),
                "on_sale": sum(1 for dish in self.dishes if dish.on_sale())}


# --- saved as one setting ----------------------------------------------------------------
_cache: tenants.PerTenant[list] = tenants.PerTenant(lambda: [0.0, None])


def parse(raw: str | None) -> PartyMenu:
    try:
        data = json.loads(raw) if (raw or "").strip() else {}
        return PartyMenu.model_validate(data if isinstance(data, dict) else {})
    except (ValueError, ValidationError):
        return PartyMenu()


async def _row(session: AsyncSession) -> AppSetting | None:
    return (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()


async def load(session: AsyncSession, *, fresh: bool = False) -> PartyMenu:
    cached = _cache.get()
    if cached[1] is not None and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    row = await _row(session)
    menu = parse(row.value if row else None)
    _cache.set([time.monotonic(), menu])
    return menu


async def saved(session: AsyncSession) -> tuple[str, datetime | None]:
    """Who saved the menu last, and when (for the Menu tab)."""
    row = await _row(session)
    if row is None or not (row.value or "").strip():
        return "", None
    return row.updated_by or "", row.updated_at


async def save(session: AsyncSession, menu: PartyMenu, actor: str) -> None:
    row = await _row(session)
    if row is None:
        row = AppSetting(key=KEY, is_secret=False)
        session.add(row)
    row.value = menu.model_dump_json() if menu.dishes else ""
    row.updated_by = actor
    await session.flush()
    clear_cache()


def clear_cache() -> None:
    _cache.clear()


# --- the CSV -----------------------------------------------------------------------------
def _header(text: str) -> str:
    return " ".join(str(text or "").replace("_", " ").lower().split())


def _text(value: str) -> str:
    """A cell as typed. The apostrophe our own download puts before a cell
    that starts like a formula (csv_safe) is taken off again."""
    value = " ".join(str(value or "").split())
    if value[:1] == "'" and value[1:2] in csv_safe.RISKY:
        value = value[1:]
    return value


def _money(value: str) -> Decimal | None:
    """"$1,250.50" -> 1250.50; None when it is not an amount."""
    cleaned = re.sub(r"[\s$,₹]", "", value or "")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    return amount.quantize(Decimal("0.01")) if amount.is_finite() else None


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")     # Excel's plain "CSV"


def from_csv(data: bytes) -> PartyMenu:
    """The menu a file describes. Refused as a whole, with the lines to fix,
    when any row is wrong: half a menu is never saved."""
    if len(data) > MAX_BYTES:
        raise MenuError("The file is too big (2 MB at most).")
    rows = list(csv.reader(io.StringIO(_decode(data))))
    if not rows:
        raise MenuError("The file is empty.")
    named = [_header(cell) for cell in rows[0]]
    where = {}
    for key, names in HEADERS.items():
        for index, name in enumerate(named):
            if name in names and key not in where:
                where[key] = index
    missing = [label for key, label in (("dish", "Dish"), ("size", "Size"), ("price", "Price"))
               if key not in where]
    if missing:
        raise MenuError("The file needs the columns " + ", ".join(missing)
                        + " (the Menu tab's Download CSV has them all).")
    if len(rows) - 1 > MAX_ROWS:
        raise MenuError(f"The file has more than {MAX_ROWS} rows.")

    def get(row: list[str], key: str) -> str:
        index = where.get(key)
        return _text(row[index]) if index is not None and index < len(row) else ""

    dishes: dict[str, Dish] = {}
    problems: list[str] = []
    for number, row in enumerate(rows[1:], start=2):
        if not any(str(cell).strip() for cell in row):
            continue
        name, label = get(row, "dish"), get(row, "size")
        code = get(row, "code").upper()
        price, ppp_text = _money(get(row, "price")), get(row, "ppp")
        ppp = _money(ppp_text) if ppp_text else None
        picture = get(row, "picture")
        if not name:
            problems.append(f"line {number}: no dish name")
            continue
        if not label:
            problems.append(f"line {number}: no size for {name}")
            continue
        if code and not re.fullmatch(r"[A-Z0-9]{1,12}", code):
            problems.append(f"line {number}: the code {code!r} should be letters and digits "
                            "only (12 at most)")
            continue
        if price is None or not (0 < price <= MAX_PRICE):
            problems.append(f"line {number}: the price of {name} ({label}) is not an amount")
            continue
        if ppp_text and (ppp is None or not (0 <= ppp <= MAX_PRICE)):
            problems.append(f"line {number}: the PPP of {name} ({label}) is not an amount")
            continue
        if picture and not picture.startswith(("https://", "http://", "/")):
            problems.append(f"line {number}: the picture of {name} should be a web address")
            continue
        size = Size(label=label[:40], price=price, ppp=ppp,
                    on_menu=get(row, "on_menu").lower() not in NO)
        if not size.key:
            problems.append(f"line {number}: the size of {name} needs letters or digits")
            continue
        key = code or "name:" + slug(name)
        dish = dishes.get(key)
        if dish is None:
            dish = dishes[key] = Dish(code=code, name=name[:200],
                                      category=(get(row, "category") or DEFAULT_CATEGORY)[:80],
                                      description=get(row, "description")[:600],
                                      picture=picture[:500])
        elif code and slug(dish.name) != slug(name):
            problems.append(f"line {number}: the code {code} is already {dish.name}")
            continue
        if any(s.key == size.key for s in dish.sizes):
            problems.append(f"line {number}: {name} has the size {label} twice")
            continue
        if len(dish.sizes) >= MAX_SIZES:
            problems.append(f"line {number}: {name} has more than {MAX_SIZES} sizes")
            continue
        dish.sizes.append(size)

    if problems:
        more = f" and {len(problems) - 6} more" if len(problems) > 6 else ""
        raise MenuError("Nothing was changed. Please fix: " + "; ".join(problems[:6]) + more
                        + ".")
    if not dishes:
        raise MenuError("The file has no dishes.")
    # Dishes without a code are given the next free one: P01, P02 ...
    taken = {dish.code for dish in dishes.values() if dish.code}
    number = 0
    for dish in dishes.values():
        while not dish.code:
            number += 1
            if f"P{number:02d}" not in taken:
                dish.code = f"P{number:02d}"
                taken.add(dish.code)
    return PartyMenu(dishes=list(dishes.values()))


def next_code(menu: PartyMenu) -> str:
    """The code a new dish gets when none is typed: the next free P-number."""
    taken = {dish.code for dish in menu.dishes}
    number = 1
    while f"P{number:02d}" in taken:
        number += 1
    return f"P{number:02d}"


def with_dish(menu: PartyMenu, *, original: str, code: str, name: str, category: str,
              description: str, sizes: list[dict], picture: str | None = None) -> PartyMenu:
    """The menu with one dish added (`original` empty) or changed (its code
    `original`), from the Menu tab's dish form: the same checks as a CSV row.
    `sizes` are {label, price, ppp, on_menu} as typed; a row with nothing
    typed is skipped. `picture` None keeps the dish's picture, "" removes it.
    MenuError, and the menu unchanged, when anything is wrong."""
    menu = menu.model_copy(deep=True)
    current = next((d for d in menu.dishes if d.code == original), None) if original else None
    if original and current is None:
        raise MenuError(f"Not saved: no dish {original} on the party menu (someone may have "
                        "changed it meanwhile). Open the Menu tab again.")
    name = _text(name)[:200]
    if not name:
        raise MenuError("Not saved: give the dish a name.")
    code = current.code if current else _text(code).upper()
    if not current:
        if code and not re.fullmatch(r"[A-Z0-9]{1,12}", code):
            raise MenuError(f"Not saved: the code {code!r} should be letters and digits only "
                            "(12 at most).")
        if code and any(d.code == code for d in menu.dishes):
            raise MenuError(f"Not saved: the code {code} is already "
                            f"{next(d.name for d in menu.dishes if d.code == code)}.")
        code = code or next_code(menu)
    problems, made = [], []
    for row in sizes:
        label = _text(row.get("label") or "")[:40]
        price_text, ppp_text = _text(row.get("price") or ""), _text(row.get("ppp") or "")
        if not (label or price_text or ppp_text):
            continue
        shown = label or "a size"
        price, ppp = _money(price_text), (_money(ppp_text) if ppp_text else None)
        if not label:
            problems.append(f"a size with the price {price_text or 'blank'} has no name")
        elif price is None or not (0 < price <= MAX_PRICE):
            problems.append(f"the price of {shown} is not an amount")
        elif ppp_text and (ppp is None or not (0 <= ppp <= MAX_PRICE)):
            problems.append(f"the PPP of {shown} is not an amount")
        else:
            size = Size(label=label, price=price, ppp=ppp, on_menu=bool(row.get("on_menu")))
            if not size.key:
                problems.append(f"the size {shown} needs letters or digits")
            elif any(s.key == size.key for s in made):
                problems.append(f"the size {shown} is there twice")
            else:
                made.append(size)
    if not made and not problems:
        problems.append("give it at least one size with its price")
    if len(made) > MAX_SIZES:
        problems.append(f"{MAX_SIZES} sizes at most")
    if problems:
        raise MenuError("Not saved: " + "; ".join(problems) + ".")
    dish = Dish(code=code, name=name,
                category=(_text(category) or DEFAULT_CATEGORY)[:80],
                description=_text(description)[:600],
                picture=(current.picture if current else "") if picture is None else picture[:500],
                sizes=made)
    if current:
        menu.dishes[menu.dishes.index(current)] = dish
    else:
        menu.dishes.append(dish)
    return menu


def without_dish(menu: PartyMenu, code: str) -> tuple[PartyMenu, Dish]:
    """The menu with one dish taken off, and that dish."""
    menu = menu.model_copy(deep=True)
    found = next((d for d in menu.dishes if d.code == code), None)
    if found is None:
        raise MenuError(f"No dish {code} on the party menu.")
    menu.dishes.remove(found)
    return menu, found


def to_csv(menu: PartyMenu) -> str:
    """The menu as the upload reads it: download, edit in a spreadsheet, upload."""
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(COLUMNS)
    for dish in menu.dishes:
        for size in dish.sizes:
            writer.writerow([dish.code, dish.category, dish.name, dish.description, size.label,
                             f"{size.price:.2f}", "" if size.ppp is None else f"{size.ppp:.2f}",
                             dish.picture, "yes" if size.on_menu else "no"])
    return out.getvalue()
