"""Party Orders' own menu: dishes sold by the tray (or by the piece), each
size with its price and its PPP.

    price   what the customer pays for one of that size: the party page, the
            bill, the payment
    PPP     what that size costs Shero (the partner's price): for the team on
            the admin page (admins only), never shown to a customer

Saved as one setting (PARTY_MENU) and uploaded on the admin page's Menu tab as
a CSV, one row per dish and size:

    Code, Category, Dish, Description, Size, Price, PPP, Picture, On menu,
    Veg / Non-veg, Cuisine

A dish's rows share its code, and its name, category, description, picture
and Veg / Non-veg are read from its first row. Veg / Non-veg is Veg, Non-veg
or Veg side (rice, breads, sambar, chutneys, desserts: they go with any
order); left empty it is worked out from the dish's name and category
(guess_food). What the party page lists follows the customer's choice
(FOOD_CHOICES, shows()): Veg sees veg dishes and sides, Non-veg sees non-veg
dishes and sides, Both sees everything. Cuisine (South Indian, North Indian,
Indo-Chinese...) is what the customer picks before the menu; left empty it is
worked out from the name too (guess_cuisine), and a dish with none shows
whichever cuisines are picked. One dish can also be added, changed or taken off
on the Menu tab itself (with_dish, without_dish): the same checks as a row; its
prices, PPP and On menu straight from its row there (with_prices), and a
whole category renamed, hidden or shown (with_category). A size is sold under the dish's code and the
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
           "On menu", "Veg / Non-veg", "Cuisine"]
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
    "veg": ("veg / non-veg", "veg/non-veg", "veg / non veg", "veg/non veg", "veg or non-veg",
            "veg or non veg", "veg", "veg non veg", "food type", "diet", "type"),
    "cuisine": ("cuisine", "cuisines", "cuisine type", "style"),
}
NO = {"no", "n", "false", "0", "off", "hidden", "hide"}

# A dish is one of these (Dish.food), as typed in the file or chosen on the
# Menu tab; a side is veg and goes with any order.
VEG, NON_VEG, SIDE = "veg", "nonveg", "side"
FOOD_LABELS = {VEG: "Veg", NON_VEG: "Non-veg", SIDE: "Veg side"}
_FOOD_WORDS = {
    VEG: {"veg", "v", "vegetarian", "pure veg", "green"},
    NON_VEG: {"non-veg", "non veg", "nonveg", "nv", "non-vegetarian", "non vegetarian", "egg",
              "red"},
    SIDE: {"veg side", "side", "sides", "veg sides", "accompaniment", "any", "both"},
}
# What the customer chose on the party page (PartyOrder.food_preference), and
# which dishes each sees.
BOTH = "both"
FOOD_CHOICES = {VEG: "Veg", NON_VEG: "Non-veg", BOTH: "Both (Veg & Non-veg)"}
FOOD_SHORT = {VEG: "Veg", NON_VEG: "Non-veg", BOTH: "Veg & Non-veg"}
_SEEN_BY = {VEG: {VEG, SIDE}, NON_VEG: {NON_VEG, SIDE}, BOTH: {VEG, NON_VEG, SIDE}}
# A dish whose name has one of these is non-veg (Tamil, Telugu, Malayalam and
# Hindi names too: muttai and anda are egg, meen fish, eral prawn, kodi and
# kozhi chicken, murgh chicken, gosht meat).
MEAT_WORDS = {
    "chicken", "mutton", "lamb", "goat", "beef", "pork", "fish", "prawn", "prawns", "shrimp",
    "shrimps", "crab", "lobster", "squid", "egg", "eggs", "meen", "eral", "nandu", "muttai",
    "mutta", "anda", "kodi", "kozhi", "koli", "murgh", "murg", "keema", "kheema", "gosht",
    "meat", "seafood", "omelette", "omelet", "boti", "nalli", "salmon", "tuna", "cod",
    "duck", "turkey", "bacon", "ham", "sausage", "pepperoni"}


# A veg dish is a side (goes with a non-veg order too) when its category is
# one of these, or its name has one of SIDE_WORDS - unless the category is
# starters, curries or mains, where only the name counts.
SIDE_CATEGORY_WORDS = {"rice", "tiffin", "bread", "breads", "roti", "rotis", "dessert",
                       "desserts", "sweet", "sweets", "chutney", "chutneys", "accompaniment",
                       "accompaniments", "salad", "salads", "beverage", "beverages", "drink",
                       "drinks", "side", "sides", "extras"}
MAIN_CATEGORY_WORDS = {"starter", "starters", "curry", "curries", "main", "mains", "gravy",
                       "gravies", "appetizer", "appetizers", "snacks"}
SIDE_WORDS = {"rice", "pulav", "pulao", "chapati", "chappati", "chapathi", "poori", "puri",
              "roti", "naan", "paratha", "parotta", "idli", "dosa", "pongal", "upma", "sambar",
              "chutney", "raita", "curd", "pickle", "papad", "appalam", "dal", "dhal", "pappu",
              "paruppu", "payasam", "kheer", "halwa", "kesari", "gulab", "jamun", "salad"}


def guess_food(name: str, category: str = "") -> str:
    """Non-veg when the category says so or the name has a meat, fish or egg
    in it; otherwise a side (rice, breads, sambar, chutneys, desserts) or
    veg. For a dish nobody has marked (Dish.food None)."""
    cat = set(re.findall(r"[a-z]+", (category or "").lower()))
    words = set(re.findall(r"[a-z]+", (name or "").lower()))
    joined = " ".join(re.findall(r"[a-z]+", (category or "").lower()))
    if "non veg" in joined or "nonveg" in joined or words & MEAT_WORDS:
        return NON_VEG
    if cat & SIDE_CATEGORY_WORDS and not cat & MAIN_CATEGORY_WORDS:
        return SIDE
    if words & SIDE_WORDS and not cat & {"starter", "starters", "appetizer", "appetizers"}:
        return SIDE
    return VEG


# The cuisines a dish is worked out to be, by words in its name (checked in
# this order). The team can set any cuisine on a dish; these are only for
# dishes left empty.
CUISINE_WORDS: tuple[tuple[str, set[str]], ...] = (
    ("Indo-Chinese", {"manchurian", "schezwan", "szechuan", "hakka", "noodles", "chowmein",
                      "chilli", "chili", "fried"}),
    # A region in the name decides first: "Andhra Prawn Pulao" is South Indian.
    ("South Indian", {"chettinad", "kerala", "andhra", "madurai", "malabar", "madras", "kongu",
                      "nadan", "guntur", "telangana", "hyderabadi", "karnataka", "mangalore",
                      "udupi", "tamil", "65"}),
    ("North Indian", {"makhani", "makhni", "butter", "paneer", "tikka", "dhaba", "aloo", "matar",
                      "naan", "kulcha", "paratha", "rajma", "chole", "chana", "dal", "korma",
                      "kadai", "kadhai", "jeera", "pulav", "pulao", "chapati", "chappati",
                      "chapathi", "poori", "puri", "halwa", "kheer", "jamun", "lassi",
                      "tandoori", "murgh", "kofta", "biryani", "punjabi"}),
    ("South Indian", {"milagu", "varuval", "kuzhambu", "kulambu", "thokku", "podimas", "poriyal",
                      "kootu", "pulusu", "kura", "pappu", "dosa", "idli", "pongal", "upma",
                      "sambar", "rasam", "vada", "appam", "payasam", "kesari", "chutney", "curd",
                      "tamarind", "lemon", "coconut", "sona", "biriyani", "mezhukkupuratti",
                      "ghee", "roast", "kodi", "meen", "eral", "muttai", "keera", "vatha",
                      "seeraga", "samba", "pepper"}),
)


def guess_cuisine(name: str, category: str = "") -> str:
    """South Indian, North Indian or Indo-Chinese by words in the dish's name
    and category; "" when nothing says (the dish shows for any cuisine)."""
    words = set(re.findall(r"[a-z0-9]+", f"{name} {category}".lower()))
    # "Fried rice" is Indo-Chinese; "Chicken fry" is not.
    for cuisine, marks in CUISINE_WORDS:
        hits = words & marks
        if cuisine == "Indo-Chinese" and hits == {"fried"} and "rice" not in words:
            continue
        if cuisine == "Indo-Chinese" and hits == {"chilli"} and len(words & {"chicken", "paneer",
                                                                            "gobi", "fish"}) == 0:
            continue
        if hits:
            return cuisine
    return ""


def food_from(text: str) -> str | None:
    """"Veg" / "Non-veg" / "Veg side" as typed -> VEG / NON_VEG / SIDE; ""
    -> None (worked out from the name); ValueError for anything else."""
    said = " ".join((text or "").lower().replace("_", " ").split())
    if not said or said in {"auto", "-"}:
        return None
    for food, words in _FOOD_WORDS.items():
        if said in words or said == food:
            return food
    raise ValueError(f"{text!r} is not Veg, Non-veg or Veg side")


def shows(food: str, choice: str | None) -> bool:
    """Does a customer who chose `choice` (Veg, Non-veg, Both; None: not yet
    chosen) see a dish of this kind?"""
    return food in _SEEN_BY.get(choice or BOTH, _SEEN_BY[BOTH])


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
    # VEG, NON_VEG or SIDE as the team marked it; None: worked out (guess_food).
    food: str | None = None
    # "South Indian", "North Indian"...; "": worked out (guess_cuisine).
    cuisine: str = ""

    @property
    def cuisine_shown(self) -> str:
        return self.cuisine or guess_cuisine(self.name, self.category)

    @property
    def kind(self) -> str:
        return self.food if self.food in FOOD_LABELS else guess_food(self.name, self.category)

    @property
    def is_veg(self) -> bool:
        return self.kind != NON_VEG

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

    def cuisines(self) -> list[str]:
        """The cuisines of the dishes on sale, in the menu's order."""
        found: list[str] = []
        for dish in self.dishes:
            if dish.on_sale() and dish.cuisine_shown and dish.cuisine_shown not in found:
                found.append(dish.cuisine_shown)
        return found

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
        try:
            food = food_from(get(row, "veg"))
        except ValueError:
            problems.append(f"line {number}: Veg / Non-veg of {name or 'a dish'} should be "
                            "Veg, Non-veg or Veg side (or empty)")
            continue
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
                                      picture=picture[:500], food=food,
                                      cuisine=get(row, "cuisine")[:40])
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
              description: str, sizes: list[dict], picture: str | None = None,
              food: str | None = None, cuisine: str | None = None) -> PartyMenu:
    """The menu with one dish added (`original` empty) or changed (its code
    `original`), from the Menu tab's dish form: the same checks as a CSV row.
    `sizes` are {label, price, ppp, on_menu} as typed; a row with nothing
    typed is skipped. `picture` None keeps the dish's picture, "" removes it.
    `food` is "veg", "nonveg", "side" or "" (worked out from the name); None
    keeps it. `cuisine` likewise: "" works it out, None keeps it.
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
    if food is None:
        marked = current.food if current else None
    else:
        try:
            marked = food_from(food)
        except ValueError:
            problems.append("choose Veg, Non-veg, Veg side or Work it out")
    if problems:
        raise MenuError("Not saved: " + "; ".join(problems) + ".")
    kept_cuisine = (current.cuisine if current else "") if cuisine is None else _text(cuisine)[:40]
    dish = Dish(code=code, name=name, food=marked, cuisine=kept_cuisine,
                category=(_text(category) or DEFAULT_CATEGORY)[:80],
                description=_text(description)[:600],
                picture=(current.picture if current else "") if picture is None else picture[:500],
                sizes=made)
    if current:
        menu.dishes[menu.dishes.index(current)] = dish
    else:
        menu.dishes.append(dish)
    return menu


def with_prices(menu: PartyMenu, code: str, rows: list[dict]) -> tuple[PartyMenu, Dish]:
    """The menu with one dish's prices, PPP and On menu changed, from its row
    on the Menu tab (the quick edit): {key, price, ppp, on_menu} for each of
    its sizes. Nothing else about the dish changes, and the same checks as the
    dish form apply. MenuError when its sizes changed meanwhile."""
    current = next((d for d in menu.dishes if d.code == code), None)
    if current is None:
        raise MenuError(f"Not saved: no dish {code} on the party menu (someone may have "
                        "changed it meanwhile). Open the Menu tab again.")
    by_key = {size.key: size for size in current.sizes}
    keys = [str(row.get("key") or "") for row in rows]
    if sorted(keys) != sorted(by_key):
        raise MenuError(f"Not saved: {current.name}'s sizes changed meanwhile. "
                        "Open the Menu tab again.")
    menu = with_dish(menu, original=code, code="", name=current.name,
                     category=current.category, description=current.description,
                     sizes=[{"label": by_key[str(row.get("key"))].label,
                             "price": row.get("price") or "", "ppp": row.get("ppp") or "",
                             "on_menu": bool(row.get("on_menu"))} for row in rows])
    return menu, next(d for d in menu.dishes if d.code == code)


def with_category(menu: PartyMenu, name: str, *, rename: str | None = None,
                  on_menu: bool | None = None) -> tuple[PartyMenu, int]:
    """The menu with every dish of one category renamed into `rename`, or with
    all their sizes put on the menu (on_menu True) or taken off it (False),
    and how many dishes that was. A rename into a category that is already
    there puts the two together."""
    menu = menu.model_copy(deep=True)
    found = [d for d in menu.dishes if (d.category or DEFAULT_CATEGORY) == name]
    if not found:
        raise MenuError(f"No category {name!r} on the party menu (someone may have changed "
                        "it meanwhile).")
    if rename is not None:
        rename = _text(rename)[:80]
        if not rename:
            raise MenuError("Not saved: give the category a name.")
        for dish in found:
            dish.category = rename
    if on_menu is not None:
        for dish in found:
            for size in dish.sizes:
                size.on_menu = on_menu
    return menu, len(found)


ANY_CUISINE = "any"


def cuisine_tabs(menu: PartyMenu) -> list[dict]:
    """The Menu tab's cuisine pills: each cuisine its dishes have (off the menu
    too) in the menu's order, then the dishes with none ("Any cuisine": they
    show whichever cuisine the customer picks). {slug, name, dishes, on_sale}."""
    found: dict[str, dict] = {}
    for dish in menu.dishes:
        name = dish.cuisine_shown
        key = slug(name) or ANY_CUISINE
        pill = found.setdefault(key, {"slug": key, "name": name or "Any cuisine",
                                      "dishes": 0, "on_sale": 0})
        pill["dishes"] += 1
        pill["on_sale"] += 1 if dish.on_sale() else 0
    return sorted(found.values(), key=lambda p: p["slug"] == ANY_CUISINE)


def browse(menu: PartyMenu, *, cuisine: str = "", query: str = "",
           keep: str = "") -> list[tuple[str, list[Dish]]]:
    """The Menu tab's list: the dishes (off the menu too) by category, only one
    cuisine's (its pill's slug) and only those whose name, code, category,
    description, cuisine or sizes have every word searched. `keep` is a dish
    code always listed (the one being changed)."""
    words = re.findall(r"\w+", (query or "").lower())
    found: dict[str, list[Dish]] = {}
    for dish in menu.dishes:
        text = " ".join([dish.name, dish.code, dish.category, dish.description,
                         dish.cuisine_shown, *(s.label for s in dish.sizes)]).lower()
        wanted = ((not cuisine or (slug(dish.cuisine_shown) or ANY_CUISINE) == cuisine)
                  and all(word in text for word in words))
        if wanted or (keep and dish.code == keep):
            found.setdefault(dish.category or DEFAULT_CATEGORY, []).append(dish)
    return list(found.items())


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
                             dish.picture, "yes" if size.on_menu else "no",
                             FOOD_LABELS[dish.kind], dish.cuisine_shown])
    return out.getvalue()
