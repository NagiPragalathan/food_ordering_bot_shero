"""Everything on a party order changed by hand (app/party/editing.py): the
details, the dishes and what that does to the bill, a closed order opened
again, a customer's name and email; and the Menu tab's dish form."""

from __future__ import annotations

import json
from decimal import Decimal
from http.cookies import SimpleCookie

import pytest

from app.admin.deps import FLASH_COOKIE, require_admin
from app.db.models import AdminUser, Outlet
from app.party import menu as party_menu
from app.party import orders, payments
from app.party import content as c
from tests.party.conftest import NUMBER, to_link
from tests.party.test_web import _day, _planned

PAGE = "/dst/admin/party"


def _flash(response) -> str:
    jar = SimpleCookie()
    jar.load(response.headers["set-cookie"])
    return json.loads(jar[FLASH_COOKIE].value)[0][1]


def _details(order, **changes) -> dict:
    """The details form as the page fills it, with some fields changed."""
    form = {"customer_name": order.customer_name or "", "email": order.email or "",
            "event_type": order.event_type or "",
            "event_date": order.event_date.isoformat() if order.event_date else "",
            "serving_time": order.serving_time or "", "guest_count": order.guest_count or "",
            "address": order.address or "", "postal_code": order.postal_code or "",
            "pin": "", "kitchen": "auto", "special_instructions": order.special_instructions or "",
            **({"customisation": "1"} if order.customisation else {})}
    form.update(changes)
    return form


def _post(client, order, action: str, data: dict):
    response = client.post(f"{PAGE}/order/{order.number}/{action}", data=data)
    assert response.status_code == 303
    return _flash(response)


async def _timeline(session, order) -> str:
    return "\n".join(row.detail for row in await orders.timeline(session, order))


# --- the details ------------------------------------------------------------------------------
async def test_every_detail_is_changed_and_written_on_the_timeline(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    rec.clear()
    said = _post(client, order, "details", _details(
        order, customer_name="Priya Raman", email="priya@example.com", event_type="Wedding",
        event_date=_day(cfg, 20), serving_time="19:30", guest_count="80",
        address="Kalyan Mandapam, 9 Anna Salai, Chennai", postal_code="600002",
        special_instructions="Less spicy, please", customisation="1"))
    assert said.startswith("Saved:") and "name Priya → Priya Raman" in said
    assert (order.customer_name, order.email, order.event_type, order.guest_count) == (
        "Priya Raman", "priya@example.com", "Wedding", 80)
    assert order.event_date.isoformat() == _day(cfg, 20) and order.serving_time == "19:30"
    assert order.address.startswith("Kalyan Mandapam") and order.postal_code == "600002"
    assert order.special_instructions == "Less spicy, please" and order.customisation
    # 600002 is the same kitchen's area: it stays the order's kitchen.
    assert order.outlet_name == "Shero Anna Nagar" and order.serviceable is True
    assert "Details changed by Ops" in await _timeline(session, order)
    assert rec.to_customer() == []                       # nothing goes to the customer

    page = client.get(f"{PAGE}?order={order.number}").text
    assert "data-party-edit-details" in page and 'value="Priya Raman"' in page
    assert "Wedding" in page and "80 guests" in page

    assert _post(client, order, "details", _details(order)) == "Nothing changed."


async def test_a_new_address_finds_its_kitchen_again_unless_one_is_chosen(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    said = _post(client, order, "details", _details(order, postal_code="600099"))
    assert order.serviceable is False and order.outlet_id is None
    assert "kitchen Shero Anna Nagar → none (outside the delivery areas)" in said

    other = Outlet(code="CHN2", name="Shero Velachery", address_line1="1 Main Road",
                   city="Chennai", state="TN", postal_code="600042", country="IN",
                   latitude=12.98, longitude=80.22, delivery_radius_km=5.0, cuisines=[],
                   timezone="Asia/Kolkata", slot_capacity=5, slot_length_minutes=60,
                   service_area_mode="zips", service_zips=["600042"], operating_hours={})
    session.add(other)
    await session.flush()
    page = client.get(f"{PAGE}?order={order.number}").text
    assert f'value="{other.id}"' in page and "Shero Velachery" in page
    _post(client, order, "details", _details(order, kitchen=str(other.id)))
    assert (order.outlet_id, order.outlet_name, order.serviceable) == (
        other.id, "Shero Velachery", True)
    # The map pin is the team's to set too.
    _post(client, order, "details", _details(order, pin="13.0827, 80.2707",
                                              kitchen=str(other.id)))
    assert (order.latitude, order.longitude) == (13.0827, 80.2707)
    _post(client, order, "details", _details(order, kitchen=str(other.id)))
    assert order.latitude is None and order.longitude is None


@pytest.mark.parametrize("changes, problem", [
    ({"email": "priya-at-example"}, "is not an email address"),
    ({"postal_code": "6000"}, "has 6 digits"),
    ({"postal_code": ""}, "or neither"),
    ({"guest_count": "many"}, "whole number"),
    ({"serving_time": "25:00"}, "serving time"),
    ({"pin": "north"}, "two numbers"),
    ({"kitchen": "8d1b6c1e-0000-4000-8000-000000000000"}, "not on the Kitchens page"),
])
async def test_a_wrong_detail_changes_nothing(session, cfg, rec, client, dishes, kitchen,
                                             changes, problem):
    order = await _planned(session, cfg, client)
    before = (order.customer_name, order.email, order.postal_code, order.guest_count)
    said = _post(client, order, "details", _details(order, customer_name="Someone Else",
                                                    **changes))
    assert problem in said
    assert (order.customer_name, order.email, order.postal_code, order.guest_count) == before


# --- the dishes -------------------------------------------------------------------------------
async def test_dishes_before_pay_now_change_the_cart_and_stage(
        session, cfg, rec, client, dishes, kitchen):
    order = await to_link(session, cfg)
    said = _post(client, order, "dishes", {"add_id": ["veg-biryani", "gulab-jamun"],
                                           "add_qty": ["30", "100"]})
    assert "+ 30 x Veg Biryani" in said and "+ 100 x Gulab Jamun" in said
    assert [(l["retailer_id"], l["quantity"], l["unit_price"]) for l in order.items] == [
        ("veg-biryani", 30, "140"), ("gulab-jamun", 100, "25")]
    assert order.stage == c.CART and order.total == 0
    said = _post(client, order, "dishes", {"qty:veg-biryani": "40", "qty:gulab-jamun": "0",
                                           "add_id": ["veg-biryani"], "add_qty": ["5"]})
    assert [(l["retailer_id"], l["quantity"]) for l in order.items] == [("veg-biryani", 45)]
    assert "− Gulab Jamun" in said
    assert "Dishes changed by Ops" in await _timeline(session, order)
    assert "not on the menu" in _post(client, order, "dishes",
                                      {"add_id": ["no-such-dish"], "add_qty": ["1"]})
    assert "check the quantity" in _post(client, order, "dishes", {"qty:veg-biryani": "-4"})
    assert [(l["retailer_id"], l["quantity"]) for l in order.items] == [("veg-biryani", 45)]


async def test_a_dish_change_withdraws_an_open_pay_now_and_works_the_bill_out_again(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)                     # 50 x 180
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert order.payment_status == payments.LINK_SENT and order.total == Decimal("9450.00")
    rec.clear()
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "Saving withdraws the Pay Now sent for ₹9,450" in page

    said = _post(client, order, "dishes", {"qty:chicken-biryani": "60"})
    assert "Pay Now sent for ₹9,450 was withdrawn" in said
    assert "The bill is now ₹11,340 (was ₹9,450)" in said
    assert order.payment_status == payments.NOT_STARTED and order.step == c.ON_PAGE
    assert (order.dish_total, order.tax, order.total) == (
        Decimal("10800.00"), Decimal("540.00"), Decimal("11340.00"))
    assert rec.to_customer() == []
    # The customer's pay page no longer takes the old total.
    assert "Pay ₹9,450" not in client.get(f"/dst/party/pay/{order.token}").text

    client.post(f"{PAGE}/order/{order.number}/pay_link")
    assert order.payment_status == payments.LINK_SENT and "₹11,340" in rec.last()[1]


async def test_a_quoted_order_keeps_its_quote_until_a_new_one_is_sent(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client, guests=150)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"{PAGE}/order/{order.number}/quote", data={"food": "8000", "delivery": "500"})
    assert order.total == Decimal("8900.00") and order.step == c.PAY
    said = _post(client, order, "dishes", {"qty:chicken-biryani": "70"})
    assert "was for the dishes before: send a new quote" in said
    assert order.total == Decimal("8900.00") and order.payment_status == payments.NOT_STARTED
    assert order.step == c.REVIEW


async def test_a_paid_orders_dishes_change_but_not_what_was_paid(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    assert order.is_paid
    said = _post(client, order, "dishes", {"qty:chicken-biryani": "40",
                                           "add_id": ["gulab-jamun"], "add_qty": ["50"]})
    assert "The amount paid stays ₹9,450" in said
    assert order.amount_paid == Decimal("9450.00") and order.total == Decimal("9450.00")
    assert [(l["retailer_id"], l["quantity"]) for l in order.items] == [
        ("chicken-biryani", 40), ("gulab-jamun", 50)]


# --- closed, and opened again -----------------------------------------------------------------
async def test_a_closed_order_is_opened_again(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"{PAGE}/order/{order.number}/close", data={"reason": "lost"})
    assert order.closed_at is not None
    assert "closed: reopen it first" in _post(client, order, "dishes",
                                              {"qty:chicken-biryani": "3"})
    # Its details can still be put right while closed.
    _post(client, order, "details", _details(order, customer_name="Priya R"))
    assert order.customer_name == "Priya R"
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "data-party-reopen" in page and "data-party-edit-dishes" not in page

    assert _post(client, order, "reopen", {}).startswith("Reopened")
    assert order.closed_at is None and order.step == c.ON_PAGE
    assert await orders.current(session, NUMBER) is order
    assert "Reopened by Ops (it was closed: lost)" in await _timeline(session, order)


async def test_a_closed_order_waits_while_the_customer_has_another_open_one(
        session, cfg, rec, client, dishes, kitchen):
    first = await _planned(session, cfg, client)
    client.post(f"{PAGE}/order/{first.number}/close", data={"reason": "duplicate"})
    second = await to_link(session, cfg)
    assert second.id != first.id
    said = _post(client, first, "reopen", {})
    assert f"another open party order, {second.number}" in said and first.closed_at


# --- a customer's name and email --------------------------------------------------------------
async def test_a_customers_name_and_email_change_on_all_their_orders(
        session, cfg, rec, client, dishes, kitchen):
    first = await _planned(session, cfg, client)
    client.post(f"{PAGE}/order/{first.number}/close", data={"reason": "duplicate"})
    second = await to_link(session, cfg)
    page = client.get(f"{PAGE}?tab=customers&edit={NUMBER}").text
    assert "data-party-customer-form" in page and f"Change +{NUMBER}" in page
    assert "all 2 of their party orders" in page

    response = client.post(f"{PAGE}/customers/edit", data={
        "number": NUMBER, "customer_name": "Priya Raman", "email": "priya@example.com"})
    assert _flash(response) == "Saved on 2 party orders."
    assert {(o.customer_name, o.email) for o in (first, second)} == {
        ("Priya Raman", "priya@example.com")}
    response = client.post(f"{PAGE}/customers/edit", data={
        "number": NUMBER, "customer_name": "Priya Raman", "email": "nope"})
    assert "not an email address" in _flash(response) and second.email == "priya@example.com"


async def test_the_kitchens_tab_opens_each_kitchens_own_page(session, cfg, client, kitchen):
    page = client.get(f"{PAGE}?tab=kitchens").text
    assert f"/dst/admin/kitchens/{kitchen.id}" in page and "data-party-kitchen-edit" in page


# --- the Menu tab's dish form -----------------------------------------------------------------
def _dish(client, **fields):
    form = {"original": "", "code": "", "name": "Paneer Tikka", "category": "Veg Starters",
            "description": "Charred cottage cheese.",
            "size_label": ["Small tray", "Large tray", ""],
            "size_price": ["60", "110", ""], "size_ppp": ["45", "", ""],
            "size_on": ["0", "1", "2"]}
    form.update(fields)
    return client.post(f"{PAGE}/menu/dish", data=form)


async def test_a_dish_is_added_changed_and_taken_off_on_the_menu_tab(session, client):
    assert "data-party-dish-form" in client.get(f"{PAGE}?tab=menu&dish=new").text
    said = _flash(_dish(client))
    assert said == "Paneer Tikka (P01) added to the party menu."
    menu = await party_menu.load(session, fresh=True)
    (dish,) = menu.dishes
    assert (dish.code, dish.category, dish.description) == (
        "P01", "Veg Starters", "Charred cottage cheese.")
    assert [(s.label, s.price, s.ppp, s.on_menu) for s in dish.sizes] == [
        ("Small tray", Decimal("60.00"), Decimal("45.00"), True),
        ("Large tray", Decimal("110.00"), None, True)]
    assert menu.active

    page = client.get(f"{PAGE}?tab=menu&dish=P01").text
    # ?dish=P01 opens the dish's Edit full details on its row.
    assert 'data-party-dish-full="P01" open' in page and 'value="110.00"' in page
    assert 'data-party-dish-edit="P01"' in client.get(f"{PAGE}?tab=menu").text

    # Renamed, the large tray hidden, the small one removed, a new size added.
    _dish(client, original="P01", name="Paneer Tikka (Achari)",
          size_label=["Small tray", "Large tray", "Party box"],
          size_price=["60", "120", "300"], size_ppp=["45", "90", ""],
          size_on=["2"], size_remove=["0"])
    (dish,) = (await party_menu.load(session, fresh=True)).dishes
    assert dish.name == "Paneer Tikka (Achari)" and dish.code == "P01"
    assert [(s.label, s.price, s.ppp, s.on_menu) for s in dish.sizes] == [
        ("Large tray", Decimal("120.00"), Decimal("90.00"), False),
        ("Party box", Decimal("300.00"), None, True)]

    _dish(client, code="SW1", name="Gulab Jamun", category="Sweets",
          size_label=["25 pcs"], size_price=["40"], size_ppp=["30"], size_on=["0"])
    assert [d.code for d in (await party_menu.load(session, fresh=True)).dishes] == ["P01", "SW1"]

    response = client.post(f"{PAGE}/menu/dish/delete", data={"code": "P01"})
    assert "is off the party menu" in _flash(response)
    assert [d.code for d in (await party_menu.load(session, fresh=True)).dishes] == ["SW1"]


@pytest.mark.parametrize("fields, problem", [
    ({"name": ""}, "give the dish a name"),
    ({"size_label": ["", "", ""], "size_price": ["", "", ""], "size_ppp": ["", "", ""]},
     "at least one size"),
    ({"size_price": ["sixty", "110", ""]}, "the price of Small tray is not an amount"),
    ({"size_label": ["Tray", "tray", ""]}, "the size tray is there twice"),
    ({"code": "P-1"}, "letters and digits"),
])
async def test_a_wrong_dish_changes_nothing(session, client, fields, problem):
    said = _flash(_dish(client, **fields))
    assert said.startswith("Not saved") and problem in said
    assert (await party_menu.load(session, fresh=True)).dishes == []


async def test_a_code_already_on_the_menu_is_refused(session, client):
    _dish(client)
    said = _flash(_dish(client, code="P01", name="Something else"))
    assert "the code P01 is already Paneer Tikka" in said


def test_only_admins_change_the_menu(client):
    client.app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="exec@shero.test", name="Exec", password_hash="x", is_active=True,
        role="executive")
    assert _dish(client).status_code == 403
    assert client.post(f"{PAGE}/menu/dish/delete", data={"code": "P01"}).status_code == 403
