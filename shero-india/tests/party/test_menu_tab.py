"""The admin page's Menu tab laid out as the SMO India / SMO US Menu page: a
pill per cuisine and a search, a folding section per category, each dish's
prices, PPP and On menu changed on its row (the quick edit), the rest under
Edit full details, and a whole category renamed, hidden or shown."""

from __future__ import annotations

import json
from decimal import Decimal
from http.cookies import SimpleCookie

from app.admin.deps import FLASH_COOKIE, require_admin
from app.db.models import AdminUser
from app.party import menu as party_menu

PAGE = "/dst/admin/party"
CSV = (
    "Code,Category,Dish,Description,Size,Price,PPP,Picture,On menu,Veg / Non-veg,Cuisine\n"
    "P01,Starters,Chicken 65,Crispy boneless chicken.,Small Tray,55.00,44.00,,yes,Non-veg,South Indian\n"
    "P01,Starters,Chicken 65,,Large Tray,155.00,124.00,,yes,,\n"
    "P02,Starters,Paneer Tikka,Charred paneer.,Small Tray,60.00,,,yes,Veg,North Indian\n"
    "P03,Curries,Butter Chicken,,Large Tray,160.00,120.00,,no,Non-veg,North Indian\n"
    "P04,Desserts,Fruit Custard,,20 cups,30.00,20.00,,yes,Veg side,\n"
)


async def _saved(session) -> party_menu.PartyMenu:
    menu = party_menu.from_csv(CSV.encode())
    await party_menu.save(session, menu, "admin@shero.test")
    return menu


async def _menu(session) -> dict[str, party_menu.Dish]:
    return {d.code: d for d in (await party_menu.load(session, fresh=True)).dishes}


def _flash(response) -> str:
    jar = SimpleCookie()
    jar.load(response.headers["set-cookie"])
    return json.loads(jar[FLASH_COOKIE].value)[0][1]


def _as(client, role: str) -> None:
    client.app.dependency_overrides[require_admin] = lambda: AdminUser(
        email=f"{role}@shero.test", name=role, password_hash="x", is_active=True, role=role)


def test_the_pills_are_the_dishes_cuisines_and_a_dish_with_none_is_any_cuisine():
    menu = party_menu.from_csv(CSV.encode())
    assert [(p["slug"], p["name"], p["dishes"], p["on_sale"])
            for p in party_menu.cuisine_tabs(menu)] == [
        ("south-indian", "South Indian", 1, 1), ("north-indian", "North Indian", 2, 1),
        ("any", "Any cuisine", 1, 1)]
    # One cuisine; a search for every word, in the name, the description or a size.
    assert [(c, [d.code for d in ds]) for c, ds in party_menu.browse(
        menu, cuisine="north-indian")] == [("Starters", ["P02"]), ("Curries", ["P03"])]
    assert [d.code for _, ds in party_menu.browse(menu, query="small tray") for d in ds] == [
        "P01", "P02"]
    assert [d.code for _, ds in party_menu.browse(menu, query="charred") for d in ds] == ["P02"]
    assert party_menu.browse(menu, query="biryani") == []
    # The dish being changed stays listed whatever the filter.
    assert [d.code for _, ds in party_menu.browse(menu, query="biryani", keep="P04")
            for d in ds] == ["P04"]


async def test_the_tab_has_pills_a_search_and_a_section_per_category(session, client):
    await _saved(session)
    page = client.get(f"{PAGE}?tab=menu").text
    assert 'data-party-menu-pill="north-indian"' in page and "Any cuisine" in page
    assert 'data-party-menu-category="Starters"' in page and 'data-party-menu-category="Curries"' in page
    assert 'data-party-dish-add' in page and "Add a dish" in page
    assert 'data-party-dish-full="P01"' in page and "Edit full details" in page
    assert "Download CSV" in page and "Upload and replace" in page and "Upload pictures" in page

    north = client.get(f"{PAGE}?tab=menu&cuisine=north-indian").text
    assert 'data-party-menu-dish="P02"' in north and 'data-party-menu-dish="P01"' not in north
    # Add a dish starts in the pill's cuisine.
    assert 'value="North Indian" list="party-menu-cuisines"' in north

    found = client.get(f"{PAGE}?tab=menu&q=custard").text
    assert 'data-party-menu-dish="P04"' in found and 'data-party-menu-dish="P01"' not in found
    assert "1 found for" in found
    assert "No dish here matches" in client.get(f"{PAGE}?tab=menu&q=biryani").text
    # An unknown pill is All.
    assert 'data-party-menu-dish="P01"' in client.get(f"{PAGE}?tab=menu&cuisine=thai").text


async def test_a_dishs_row_saves_its_prices_ppp_and_on_menu_only(session, client):
    await _saved(session)
    response = client.post(f"{PAGE}/menu/dish/prices", data={
        "code": "P01", "size_key": ["small-tray", "large-tray"],
        "size_price": ["58", "150.5"], "size_ppp": ["45", ""], "size_on": ["0"],
        "back_cuisine": "south-indian", "back_q": "chicken"})
    assert response.status_code == 303
    assert response.headers["location"].endswith(
        "/dst/admin/party?tab=menu&cuisine=south-indian&q=chicken#dish-P01")
    assert _flash(response) == "Chicken 65 (P01) saved."
    chicken = (await _menu(session))["P01"]
    assert [(s.label, s.price, s.ppp, s.on_menu) for s in chicken.sizes] == [
        ("Small Tray", Decimal("58.00"), Decimal("45.00"), True),
        ("Large Tray", Decimal("150.50"), None, False)]
    # Nothing else about it changed.
    assert (chicken.name, chicken.description, chicken.food, chicken.cuisine) == (
        "Chicken 65", "Crispy boneless chicken.", "nonveg", "South Indian")

    # Every size off: it says the party page no longer shows it.
    said = _flash(client.post(f"{PAGE}/menu/dish/prices", data={
        "code": "P01", "size_key": ["small-tray", "large-tray"],
        "size_price": ["58", "150.5"], "size_ppp": ["45", ""]}))
    assert "None of its sizes is on the menu now" in said


async def test_a_wrong_price_or_a_changed_dish_saves_nothing(session, client):
    await _saved(session)
    said = _flash(client.post(f"{PAGE}/menu/dish/prices", data={
        "code": "P01", "size_key": ["small-tray", "large-tray"],
        "size_price": ["", "155"], "size_ppp": ["44", "124"], "size_on": ["0", "1"]}))
    assert said.startswith("Not saved:") and "the price of Small Tray is not an amount" in said
    said = _flash(client.post(f"{PAGE}/menu/dish/prices", data={
        "code": "P01", "size_key": ["small-tray"], "size_price": ["50"], "size_ppp": ["40"],
        "size_on": ["0"]}))
    assert "sizes changed meanwhile" in said
    said = _flash(client.post(f"{PAGE}/menu/dish/prices", data={
        "code": "P99", "size_key": ["small-tray"], "size_price": ["50"], "size_ppp": [""]}))
    assert "no dish P99" in said
    assert (await _menu(session))["P01"].sizes[0].price == Decimal("55.00")


async def test_a_category_is_renamed_hidden_and_shown(session, client):
    await _saved(session)
    page = client.get(f"{PAGE}?tab=menu").text
    assert "Rename Starters" in page and "Hide the Starters category" in page
    assert "Show every size in Curries" in page                     # Curries is off the menu
    assert "Show every size in Starters" not in page

    said = _flash(client.post(f"{PAGE}/menu/category", data={
        "category": "Starters", "action": "rename", "new_name": "  Party Starters "}))
    assert said == "Starters is now Party Starters (2 dishes)."
    dishes = await _menu(session)
    assert dishes["P01"].category == dishes["P02"].category == "Party Starters"

    said = _flash(client.post(f"{PAGE}/menu/category", data={
        "category": "Party Starters", "action": "hide"}))
    assert said.startswith("Party Starters is off the menu (2 dishes)")
    dishes = await _menu(session)
    assert not dishes["P01"].on_sale() and not dishes["P02"].on_sale()
    assert dishes["P04"].on_sale()

    client.post(f"{PAGE}/menu/category", data={"category": "Party Starters", "action": "show"})
    dishes = await _menu(session)
    assert all(s.on_menu for s in dishes["P01"].sizes + dishes["P02"].sizes)

    said = _flash(client.post(f"{PAGE}/menu/category", data={
        "category": "Party Starters", "action": "rename", "new_name": " "}))
    assert said == "Not saved: give the category a name."
    assert "No category" in _flash(client.post(f"{PAGE}/menu/category", data={
        "category": "Soups", "action": "hide"}))


async def test_executives_see_the_sizes_and_prices_and_change_nothing(session, client):
    await _saved(session)
    _as(client, "executive")
    page = client.get(f"{PAGE}?tab=menu").text
    assert 'data-party-menu-row="P01-large-tray"' in page and "₹155" in page
    assert "124.00" not in page and "data-party-quick-edit" not in page
    assert "Rename Starters" not in page and "Add a dish" not in page
    assert client.post(f"{PAGE}/menu/dish/prices", data={
        "code": "P01", "size_key": ["small-tray", "large-tray"],
        "size_price": ["1", "1"], "size_ppp": ["", ""]}).status_code == 403
    assert client.post(f"{PAGE}/menu/category", data={
        "category": "Starters", "action": "hide"}).status_code == 403
    assert (await _menu(session))["P01"].sizes[0].price == Decimal("55.00")
