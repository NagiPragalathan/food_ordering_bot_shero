"""Orders whose dishes were saved before dishes were chosen per meal (17 Dec
2026): PO-261217-LVX9K had breakfast and lunch on the 24th and dinner on the
26th, and its three biryanis had no meal. They count as the first meal's
everywhere (the page's meal tabs and review, the team's page, the bill),
are written so at the next change, and the team can move a dish to another
meal."""

from __future__ import annotations

from app.party import rules
from app.party import sessions as meal_sessions
from tests.party.test_admin import PAGE
from tests.party.test_dishes_per_meal import _cart, _keys, _planned, _three
from tests.party.test_editing import _post
from tests.party.test_food_sessions import _sessions


async def _older(session, cfg, client):
    """A three-meal order with two dishes saved the old way: no meal."""
    order = await _planned(session, cfg, client)
    breakfast, _, _ = _keys(order)
    _cart(client, order, "veg-biryani", 10, breakfast)
    _cart(client, order, "chicken-biryani", 20, breakfast)
    order.items = [{k: v for k, v in line.items() if k != "session"} for line in order.items]
    await session.flush()
    return order


async def test_dishes_without_a_meal_show_under_the_first_meal(
        session, cfg, rec, client, dishes, kitchen):
    order = await _older(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    page = client.get(f"/dst/party/{order.token}").text
    assert '"session": "' + breakfast + '"' in page            # the page's meal tabs find them
    answer = _cart(client, order, "gulab-jamun", 30, dinner)
    assert {(m["key"], m["count"]) for m in answer["meals"]} == {
        (breakfast, 30), (lunch, 0), (dinner, 30)}
    # The change wrote their meal: each dish now says which meal it is for.
    assert {(l.get("session"), l["retailer_id"]) for l in order.items} == {
        (breakfast, "veg-biryani"), (breakfast, "chicken-biryani"), (dinner, "gulab-jamun")}


async def test_changing_such_a_dish_changes_it_not_a_copy(
        session, cfg, rec, client, dishes, kitchen):
    order = await _older(session, cfg, client)
    breakfast = _keys(order)[0]
    _cart(client, order, "veg-biryani", 12, breakfast)
    assert sorted((l["retailer_id"], l["quantity"]) for l in order.items) == [
        ("chicken-biryani", 20), ("veg-biryani", 12)]


async def test_changing_the_meals_keeps_such_dishes(session, cfg, rec, client, dishes, kitchen):
    order = await _older(session, cfg, client)
    # Before: a dish with no meal was dropped when the meals changed.
    assert _sessions(client, order, _three(cfg)[:2])["ok"]
    assert sorted(l["retailer_id"] for l in order.items) == ["chicken-biryani", "veg-biryani"]
    assert {l.get("session") for l in order.items} == {_keys(order)[0]}


async def test_the_team_sees_them_under_the_first_meal_and_moves_one(
        session, cfg, rec, client, dishes, kitchen):
    order = await _older(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    page = client.get(f"{PAGE}?order={order.number}").text
    assert f'name="meal:qty:{breakfast}::chicken-biryani"' in page
    assert f'name="qty:{breakfast}::chicken-biryani"' in page

    said = _post(client, order, "dishes", {
        f"qty:{breakfast}::veg-biryani": "10", f"qty:{breakfast}::chicken-biryani": "20",
        f"meal:qty:{breakfast}::veg-biryani": breakfast,
        f"meal:qty:{breakfast}::chicken-biryani": dinner})
    assert "Chicken Biryani moved to Dinner" in said
    assert {(l["session"], l["retailer_id"], l["quantity"]) for l in rules.lines(order)} == {
        (breakfast, "veg-biryani", 10), (dinner, "chicken-biryani", 20)}
    assert [g["subtotal"] > 0 for g in rules.groups(order)] == [True, False, True]

    # Moved where the same dish already is: added up, one line.
    _post(client, order, "dishes", {
        f"qty:{breakfast}::veg-biryani": "10", f"meal:qty:{breakfast}::veg-biryani": dinner,
        f"qty:{dinner}::chicken-biryani": "20"})
    _post(client, order, "dishes", {"add_id": "veg-biryani", "add_qty": "5",
                                    "add_session": dinner})
    assert sorted((l["session"], l["retailer_id"], l["quantity"]) for l in rules.lines(order)) \
        == [(dinner, "chicken-biryani", 20), (dinner, "veg-biryani", 15)]


async def test_settle_leaves_a_one_meal_order_alone(session, cfg, rec, client, dishes, kitchen):
    from tests.party.test_web import _planned as _one_meal
    order = await _one_meal(session, cfg, client)
    before = [dict(l) for l in order.items]
    assert meal_sessions.settle(order) is False and order.items == before
    assert all(l["session"] is None for l in rules.lines(order))
