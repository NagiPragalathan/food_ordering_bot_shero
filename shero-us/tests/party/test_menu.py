"""The party menu (app/party/menu.py) as SMO US sells it: dishes by the tray
or by the piece, each size with its price and its PPP. Customers see the
prices only; the PPP is for admins on the admin page."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio

from app.admin.deps import require_admin
from app.db.models import AdminUser
from app.party import menu as party_menu
from app.party import rules
from tests.party.test_us import US, _live, _to_link, india, us_kitchen  # noqa: F401 - fixtures

CSV = (
    "Code,Category,Dish,Description,Size,Price,PPP,Picture,On menu\n"
    "P01,Non Veg Starters,Chicken 65 (boneless),Crispy boneless chicken.,Small Tray,55.00,44.00,,yes\n"
    "P01,Non Veg Starters,Chicken 65 (boneless),,Medium Tray,85.00,68.00,,yes\n"
    "P01,Non Veg Starters,Chicken 65 (boneless),,Large Tray,155.00,124.00,,yes\n"
    "P02,Rice & Tiffin,Idli,\"Soft, fluffy idli.\",10 pcs,$40,$32,https://img.example/idli.jpg,yes\n"
    "P02,Rice & Tiffin,Idli,,20 pcs,80,64,,yes\n"
    "P02,Rice & Tiffin,Idli,,40 pcs,160,128,,no\n"
)


async def _saved(session, text: str = CSV) -> party_menu.PartyMenu:
    menu = party_menu.from_csv(text.encode())
    await party_menu.save(session, menu, "admin@shero.test")
    return menu


@pytest_asyncio.fixture
async def order(session, rec):
    cfg = await _live(session)
    return await _to_link(session, cfg)


def _as(client, role: str) -> None:
    client.app.dependency_overrides[require_admin] = lambda: AdminUser(
        email=f"{role}@shero.test", name=role, password_hash="x", is_active=True, role=role)


# --- the file ----------------------------------------------------------------------------
def test_a_csv_becomes_dishes_with_sizes_prices_and_ppp():
    menu = party_menu.from_csv(CSV.encode("utf-8-sig"))
    chicken, idli = menu.dishes
    assert (chicken.code, chicken.name, chicken.category) == (
        "P01", "Chicken 65 (boneless)", "Non Veg Starters")
    assert chicken.description == "Crispy boneless chicken."
    assert [(s.label, s.price, s.ppp) for s in chicken.sizes] == [
        ("Small Tray", Decimal("55.00"), Decimal("44.00")),
        ("Medium Tray", Decimal("85.00"), Decimal("68.00")),
        ("Large Tray", Decimal("155.00"), Decimal("124.00"))]
    assert chicken.size_id(chicken.sizes[0]) == "P01-small-tray"
    # "$40" is read as an amount; the hidden size is kept, off the menu.
    assert [(s.label, s.price, s.on_menu) for s in idli.sizes] == [
        ("10 pcs", Decimal("40.00"), True), ("20 pcs", Decimal("80.00"), True),
        ("40 pcs", Decimal("160.00"), False)]
    assert idli.picture == "https://img.example/idli.jpg"
    assert menu.find("P02-40-pcs") is None
    dish, size = menu.find("P02-10-pcs")
    assert (dish.line_name(size), size.price) == ("Idli · 10 pcs", Decimal("40.00"))
    assert menu.counts() == {"dishes": 2, "sizes": 6, "on_sale": 2}


def test_dishes_without_a_code_get_one_and_ppp_may_be_left_out():
    menu = party_menu.from_csv(b"Dish,Size,Price\nVada,10 pcs,50\nVada,20 pcs,100\nKheer,Small Tray,45\n")
    assert [(d.code, d.name, len(d.sizes)) for d in menu.dishes] == [
        ("P01", "Vada", 2), ("P02", "Kheer", 1)]
    assert menu.dishes[0].sizes[0].ppp is None
    assert menu.dishes[0].category == party_menu.DEFAULT_CATEGORY


@pytest.mark.parametrize("text, says", [
    ("Dish,Price\nIdli,40\n", "Size"),
    ("Dish,Size,Price\nIdli,10 pcs,forty\n", "line 2: the price of Idli (10 pcs) is not an amount"),
    ("Dish,Size,Price,PPP\nIdli,10 pcs,40,abc\n", "line 2: the PPP of Idli"),
    ("Code,Dish,Size,Price\nP01,Idli,10 pcs,40\nP01,Vada,10 pcs,50\n", "the code P01 is already Idli"),
    ("Dish,Size,Price\nIdli,10 pcs,40\nIdli,10 PCS,45\n", "has the size 10 PCS twice"),
    ("Dish,Size,Price,Picture\nIdli,10 pcs,40,javascript:alert(1)\n", "should be a web address"),
    ("Dish,Size,Price\n", "no dishes"),
])
def test_a_wrong_file_changes_nothing_and_says_what_to_fix(text, says):
    with pytest.raises(party_menu.MenuError) as caught:
        party_menu.from_csv(text.encode())
    assert says in str(caught.value)


def test_the_download_reads_back_as_the_same_menu():
    menu = party_menu.from_csv(CSV.encode())
    menu.dishes[0].description = "-Spicy, =hot"           # a cell a spreadsheet would run
    again = party_menu.from_csv(party_menu.to_csv(menu).encode())
    # The download writes what each dish is taken to be (Veg / Non-veg, the
    # cuisine), worked out from its name when the file did not say.
    for dish in menu.dishes:
        dish.food, dish.cuisine = dish.kind, dish.cuisine_shown
    assert again == menu


# --- the party page ----------------------------------------------------------------------
async def test_the_page_sells_the_party_menu_by_size_and_never_shows_the_ppp(
        session, client, order):
    await _saved(session)
    menu = client.get(f"/party/{order.token}/menu").json()
    assert menu["sized"] is True and [c["name"] for c in menu["cuisines"]] == ["Party menu"]
    sections = menu["cuisines"][0]["categories"]
    assert [s["name"] for s in sections] == ["Non Veg Starters", "Rice & Tiffin"]
    idli = sections[1]["items"][0]
    assert [(s["id"], s["label"], s["price"]) for s in idli["sizes"]] == [
        ("P02-10-pcs", "10 pcs", 40.0), ("P02-20-pcs", "20 pcs", 80.0)]
    assert "ppp" not in str(menu).lower() and "124" not in str(menu)

    added = client.post(f"/party/{order.token}/cart",
                        json={"id": "P01-small-tray", "quantity": 2}).json()
    assert added["ok"]
    assert added["cart"] == [{"id": "P01-small-tray", "name": "Chicken 65 (boneless) · Small Tray",
                              "quantity": 2, "price": 55.0, "line_total": 110.0,
                              "session": None}]
    assert "ppp" not in str(added).lower()
    client.post(f"/party/{order.token}/cart", json={"id": "P02-20-pcs", "quantity": 1})
    await session.refresh(order)
    assert [line["unit_ppp"] for line in order.items] == ["44.00", "64.00"]
    assert rules.subtotal(order) == Decimal("190.00")
    assert rules.ppp_total(order) == Decimal("152.00")


async def test_a_size_off_the_menu_or_an_everyday_dish_cannot_be_added(
        session, client, order, dishes):
    await _saved(session)
    for dish_id in ("P02-40-pcs", "chicken-biryani", "P09-small-tray"):
        said = client.post(f"/party/{order.token}/cart", json={"id": dish_id, "quantity": 1}).json()
        assert not said["ok"] and "no longer available" in said["error"]


async def test_a_price_change_reaches_the_cart_at_review_and_without_a_party_menu_the_everyday_menu_is_back(
        session, client, order, dishes, us_kitchen, india):
    await _saved(session)
    day = (rules.today(await _live(session)) + timedelta(days=10)).isoformat()
    client.post(f"/party/{order.token}/event", json={"food": "both", "type": "Birthday", "date": day, "guests": 20, "time": "13:00"})
    client.post(f"/party/{order.token}/location", json={
        "postal_code": "08817", "address": "12 Oak Ave, Edison NJ"})
    client.post(f"/party/{order.token}/cart", json={"id": "P01-large-tray", "quantity": 1})
    await _saved(session, CSV.replace("155.00,124.00", "160.00,128.00"))
    seen = client.post(f"/party/{order.token}/analyse", json={}).json()
    assert seen["ok"] and seen["subtotal"] == 160.0
    assert order.items[0]["unit_ppp"] == "128.00"          # the PPP follows the menu too

    await party_menu.save(session, party_menu.PartyMenu(), "admin@shero.test")
    menu = client.get(f"/party/{order.token}/menu").json()
    assert not menu.get("sized") and "Chettinad" in str(menu)
    assert client.post(f"/party/{order.token}/cart",
                       json={"id": "chicken-biryani", "quantity": 3}).json()["ok"]


# --- the admin page ----------------------------------------------------------------------
async def test_an_admin_uploads_the_menu_and_sees_the_ppp(session, client):
    went = client.post("/admin/party/menu",
                       files={"file": ("menu.csv", CSV.encode("utf-8-sig"), "text/csv")})
    assert went.status_code == 303
    saved = await party_menu.load(session, fresh=True)
    assert saved.counts() == {"dishes": 2, "sizes": 6, "on_sale": 2}

    page = client.get("/admin/party?tab=menu").text
    assert "Chicken 65 (boneless)" in page and "Medium Tray" in page
    # The PPP in its box on the dish's row (the quick edit), with the margin.
    assert 'value="124.00"' in page and "20.0% margin" in page and "Upload and replace" in page
    assert 'data-party-quick-edit="P01"' in page
    download = client.get("/admin/party/menu.csv")
    assert download.status_code == 200 and "Small Tray,55.00,44.00" in download.text

    # A file with a mistake changes nothing.
    client.post("/admin/party/menu", files={"file": ("menu.csv", b"Dish,Size,Price\nIdli,,40\n",
                                                     "text/csv")})
    assert (await party_menu.load(session, fresh=True)).counts()["dishes"] == 2


async def test_an_executive_sees_the_prices_but_never_the_ppp(session, client):
    await _saved(session)
    _as(client, "executive")
    page = client.get("/admin/party?tab=menu").text
    assert "Chicken 65 (boneless)" in page and "$155" in page
    assert "124.00" not in page and "% margin" not in page and "Upload and replace" not in page
    assert "data-party-quick-edit" not in page and "Edit full details" not in page
    assert client.get("/admin/party/menu.csv").status_code == 403
    assert client.post("/admin/party/menu", files={
        "file": ("menu.csv", CSV.encode(), "text/csv")}).status_code == 403
    assert client.post("/admin/party/menu/clear").status_code == 403


async def test_the_order_page_and_the_csv_show_the_ppp_to_admins_only(session, client, order):
    await _saved(session)
    client.post(f"/party/{order.token}/cart", json={"id": "P01-medium-tray", "quantity": 3})
    page = client.get(f"/admin/party?order={order.number}").text
    assert "PPP each" in page and "$68" in page and "PPP of the cart" in page and "$204" in page
    export = client.get("/admin/party/export.csv").text
    assert export.splitlines()[0].endswith(",PPP total") and "204.00" in export

    _as(client, "executive")
    page = client.get(f"/admin/party?order={order.number}").text
    assert "Chicken 65 (boneless) · Medium Tray" in page
    assert "PPP" not in page and "$68" not in page
    assert "PPP total" not in client.get("/admin/party/export.csv").text


async def test_pictures_named_by_dish_code_go_on_the_dishes(session, client, order, monkeypatch):
    from app.services import media

    stored = []

    def store(data, *, key):
        stored.append((data, key))
        return f"/media/{len(stored):016x}.jpg"
    monkeypatch.setattr(media, "store_bytes", store)
    await _saved(session)
    went = client.post("/admin/party/menu/pictures", files=[
        ("files", ("P01.jpg", b"chicken-photo", "image/jpeg")),
        ("files", ("p02 idli.png", b"idli-photo", "image/png")),
        ("files", ("P77.jpg", b"nobody", "image/jpeg"))])
    assert went.status_code == 303
    menu = await party_menu.load(session, fresh=True)
    assert [d.picture for d in menu.dishes] == ["/media/0000000000000001.jpg",
                                                "/media/0000000000000002.jpg"]
    # Each photo's own digest is in its key: a new photo is a new address.
    assert stored[0][1].startswith("party-menu:P01:") and len(stored) == 2
    page = client.get(f"/party/{order.token}/menu").json()
    assert page["cuisines"][0]["categories"][0]["items"][0]["thumb_url"] == \
        "/media/thumb/0000000000000001.jpg"
    assert "/media/thumb/0000000000000001.jpg" in client.get("/admin/party?tab=menu").text
    # The CSV keeps them: a re-upload of the download keeps the pictures.
    assert "/media/0000000000000002.jpg" in client.get("/admin/party/menu.csv").text

    _as(client, "executive")
    assert client.post("/admin/party/menu/pictures", files=[
        ("files", ("P01.jpg", b"x", "image/jpeg"))]).status_code == 403


async def test_removing_the_party_menu_goes_back_to_the_everyday_menu(session, client):
    await _saved(session)
    assert client.post("/admin/party/menu/clear").status_code == 303
    assert not (await party_menu.load(session, fresh=True)).active
    assert "No party menu yet" in client.get("/admin/party?tab=menu").text


# --- changed by hand (app/party/editing.py, the Menu tab's dish form) ----------------------------
async def test_smo_us_team_edits_an_order_with_tray_dishes_and_a_zip(
        session, client, order, us_kitchen):
    await _saved(session)
    page = client.get(f"/admin/party?order={order.number}").text
    assert "data-party-edit-dishes" in page and "ZIP code" in page
    assert '<option value="P01-small-tray">Non Veg Starters · Chicken 65 (boneless) · Small Tray · $55</option>' in page
    assert "40 pcs" not in page.split("Add a dish…")[1].split("</select>")[0]   # hidden size

    went = client.post(f"/admin/party/order/{order.number}/dishes",
                       data={"add_id": ["P01-small-tray"], "add_qty": ["3"]})
    assert went.status_code == 303
    (line,) = order.items
    assert (line["name"], line["quantity"], line["unit_price"], line["unit_ppp"]) == (
        "Chicken 65 (boneless) · Small Tray", 3, "55.00", "44.00")

    client.post(f"/admin/party/order/{order.number}/details", data={
        "customer_name": "Sam Lee", "address": "12 Oak Ave, Edison NJ", "postal_code": "08817",
        "kitchen": "auto"})
    assert order.postal_code == "08817" and order.outlet_name == "Shero Edison"
    refused = client.post(f"/admin/party/order/{order.number}/details", data={
        "address": "12 Oak Ave, Edison NJ", "postal_code": "0881", "kitchen": "auto"})
    assert refused.status_code == 303 and order.postal_code == "08817"


async def test_a_dishs_picture_is_uploaded_on_its_form(session, client, monkeypatch):
    from app.services import media

    monkeypatch.setattr(media, "store_bytes", lambda data, *, key: "/media/new-photo.jpg")
    await _saved(session)
    went = client.post("/admin/party/menu/dish", data={
        "original": "P02", "name": "Idli", "category": "Rice & Tiffin",
        "size_label": ["10 pcs", "20 pcs"], "size_price": ["40", "80"],
        "size_ppp": ["32", "64"], "size_on": ["0", "1"]},
        files={"picture": ("idli.jpg", b"idli-photo", "image/jpeg")})
    assert went.status_code == 303 and went.headers["location"].endswith("#dish-P02")
    idli = (await party_menu.load(session, fresh=True)).dishes[1]
    assert idli.picture == "/media/new-photo.jpg" and len(idli.sizes) == 2

    client.post("/admin/party/menu/dish", data={
        "original": "P02", "name": "Idli", "category": "Rice & Tiffin", "picture_remove": "1",
        "size_label": ["10 pcs"], "size_price": ["40"], "size_ppp": [""], "size_on": ["0"]})
    idli = (await party_menu.load(session, fresh=True)).dishes[1]
    assert idli.picture == "" and [s.label for s in idli.sizes] == ["10 pcs"]
