"""Dishes not on our menu, on the menu path (owner, 17 Dec 2026): once the
customised quote moved to the front, customers ordering from the menu had no
way to ask for a dish we do not list. "Can't find your dish?" brings it back:
they add the dish with its tray size and how many, and the order goes to the
party team, who price it."""

from __future__ import annotations

from app.party import config, orders, rules
from app.party import content as c
from tests.party.conftest import to_link
from tests.party.test_admin import PAGE
from tests.party.test_dishes_per_meal import _cart as _meal_cart
from tests.party.test_dishes_per_meal import _keys
from tests.party.test_dishes_per_meal import _planned as _planned_meals
from tests.party.test_web import _event, _location, _planned

OWN = {"customisation": False, "notes": "", "custom": {"items": [
    {"name": "Pepper Chicken", "size": "Large Tray", "quantity": 3},
    {"name": "Appam", "size": "Not sure", "quantity": "40"}],
    "note": "", "diet": [], "cuisines": [], "source": ""}}
NONE = {"customisation": False, "notes": "", "custom": {
    "items": [], "note": "", "diet": [], "cuisines": [], "source": ""}}


def _analyse(client, order, body):
    return client.post(f"/dst/party/{order.token}/analyse", json=body).json()


def _confirm(client, order, body):
    return client.post(f"/dst/party/{order.token}/confirm", json=body).json()


async def test_the_menu_offers_a_box_for_a_dish_we_do_not_have(session, cfg, rec, client):
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/{order.token}").text
    # On the menu, after the dishes.
    assert "data-menu-own" in page and "Can't find your dish?" in page
    assert "+ Add your own dish" in page and "as your own dish" in page
    assert page.index('id="menu-list"') < page.index("data-menu-own") < page.index('id="panel-review"')
    # At the review, as in the client's picture: the tick, then dish, tray size, how many.
    assert 'id="rv-own"' in page and "Can't find a dish on our menu?" in page
    assert "Your own dishes" in page and "+ Add another dish" in page
    # India sells by ml and pieces: "Size", never "Tray size" (the flow image).
    assert "Dish name, e.g. Pepper Chicken" in page and '"size"' in page and "Tray size" not in page
    assert "Please add the quantity" in page
    # The customised quote at the front is still there, and not in the menu.
    assert 'data-order-mode="quote"' in page and 'id="ask-custom"' not in page


async def test_own_dishes_go_to_the_team_with_the_menus(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    plain = _analyse(client, order, NONE)
    assert plain["ok"] and plain["kind"] == rules.STANDARD        # the menu's dishes alone

    seen = _analyse(client, order, OWN)
    assert seen["ok"] and seen["kind"] == rules.BULK
    assert rules.OWN_DISHES in seen["reasons"]
    assert seen["bill"]["dish_total"] > 0                          # the menu's dish still priced
    assert not order.customisation                                 # the menu path, not a quote
    assert order.custom_request["items"] == [
        {"name": "Pepper Chicken", "quantity": 3, "size": "Large Tray"},
        {"name": "Appam", "quantity": 40, "size": "Not sure"}]
    assert orders.custom_line(order) == "Pepper Chicken (Large Tray) x 3, Appam (Not sure) x 40"

    sent = _confirm(client, order, OWN)
    assert sent["ok"] and order.stage == c.BULK_REVIEW
    assert rules.lines(order)                                      # the menu's dish kept
    state = sent["state"]
    assert not state["customisation"]
    assert [i["name"] for i in state["custom"]["items"]] == ["Pepper Chicken", "Appam"]

    page = client.get(f"{PAGE}?order={order.number}").text
    assert "Their own dishes (not on our menu): to price" in page
    assert "(Large Tray)" in page and "Pepper Chicken" in page
    assert "Customised quote: what they asked for" not in page


async def test_own_dishes_alone_are_an_order(session, cfg, rec, client, dishes, kitchen):
    order = await to_link(session, cfg)
    assert _event(client, order, cfg)["ok"]
    assert _location(client, order)["ok"]
    empty = _analyse(client, order, NONE)
    assert not empty["ok"] and "add your own dish" in empty["error"]

    seen = _analyse(client, order, OWN)
    assert seen["ok"] and seen["kind"] == rules.BULK and rules.OWN_DISHES in seen["reasons"]
    assert seen["bill"]["dish_total"] == 0
    sent = _confirm(client, order, OWN)
    assert sent["ok"] and order.stage == c.BULK_REVIEW


async def test_taking_them_off_sends_the_menus_dishes_alone(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    assert _analyse(client, order, OWN)["kind"] == rules.BULK
    again = _analyse(client, order, NONE)                          # the tick taken off
    assert again["ok"] and again["kind"] == rules.STANDARD
    assert order.custom_request is None


async def test_own_dishes_reach_the_team_even_when_custom_menus_do_not(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    off = await config.save(session, {**cfg.model_dump(), "bulk_on_customisation": False},
                            "test@shero")
    assert _analyse(client, order, OWN)["ok"]
    # Nothing to charge for a dish we do not sell: the team prices it.
    assert rules.bulk_reasons(order, off) == [rules.OWN_DISHES]


async def test_a_meal_with_only_own_dishes_is_not_empty(session, cfg, rec, client, dishes, kitchen):
    order = await _planned_meals(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    _meal_cart(client, order, "veg-biryani", 10, breakfast)
    _meal_cart(client, order, "chicken-biryani", 20, lunch)
    missing = _analyse(client, order, NONE)
    assert not missing["ok"] and "Please choose dishes for" in missing["error"]

    body = {**OWN, "custom": {**OWN["custom"], "items": [
        {"name": "Mutton Sukka", "size": "Medium Tray", "quantity": 2, "session": dinner}]}}
    seen = _analyse(client, order, body)
    assert seen["ok"] and seen["kind"] == rules.BULK
    assert order.custom_request["items"] == [
        {"name": "Mutton Sukka", "quantity": 2, "size": "Medium Tray", "session": dinner}]
