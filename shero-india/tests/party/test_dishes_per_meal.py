"""Dishes chosen per meal (owner, 17 Dec 2026): PO-261217-LVX9K booked
breakfast and lunch on the 24th and dinner on the 26th, and the one cart went
to every meal. Each meal now has its own dishes; the same dish can be in two
meals; "Same as the meal before" copies one; each meal is a delivery of its
own; the review, the WhatsApp summary and the team's page list dishes under
each meal. An order with one meal works as before."""

from __future__ import annotations

from decimal import Decimal

from app.party import config, rules
from app.party import sessions as meal_sessions
from tests.party.conftest import to_link
from tests.party.test_food_sessions import _one, _sessions
from tests.party.test_web import _location

BREAKFAST, LUNCH, DINNER = "Breakfast", "Lunch", "Dinner"


def _three(cfg):
    return [_one(cfg, meal=BREAKFAST, days=10, time="08:00"),
            _one(cfg, meal=LUNCH, days=10, time="12:30"),
            _one(cfg, meal=DINNER, days=12, time="19:30")]


async def _planned(session, cfg, client):
    order = await to_link(session, cfg)
    assert _sessions(client, order, _three(cfg))["ok"]
    assert _location(client, order)["ok"]
    return order


def _keys(order):
    return meal_sessions.keys(order)


def _cart(client, order, dish, quantity, meal=None):
    body = {"id": dish, "quantity": quantity}
    if meal:
        body["session"] = meal
    return client.post(f"/dst/party/{order.token}/cart", json=body).json()


async def test_each_meal_has_its_own_dishes(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    assert breakfast.endswith("|Breakfast") and dinner.endswith("|Dinner")
    # A dish for a meal must say which meal.
    assert "which meal" in _cart(client, order, "veg-biryani", 10)["error"]
    _cart(client, order, "veg-biryani", 10, breakfast)
    _cart(client, order, "chicken-biryani", 20, lunch)
    answer = _cart(client, order, "chicken-biryani", 15, dinner)     # same dish, another meal
    assert answer["ok"]
    by_meal = {m["key"]: m["count"] for m in answer["meals"]}
    assert by_meal == {breakfast: 10, lunch: 20, dinner: 15}
    assert {(l["session"], l["id"], l["quantity"]) for l in answer["cart"]} == {
        (breakfast, "veg-biryani", 10), (lunch, "chicken-biryani", 20),
        (dinner, "chicken-biryani", 15)}
    # Changing one meal's dish leaves the other meal's alone.
    _cart(client, order, "chicken-biryani", 0, lunch)
    left = [(l.get("session"), l["retailer_id"], l["quantity"]) for l in order.items]
    assert (dinner, "chicken-biryani", 15) in left and len(left) == 2


async def test_same_as_the_meal_before_copies_its_dishes(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    breakfast, lunch, _ = _keys(order)
    _cart(client, order, "veg-biryani", 10, breakfast)
    _cart(client, order, "gulab-jamun", 30, breakfast)
    _cart(client, order, "chicken-biryani", 5, lunch)                 # replaced by the copy
    copied = client.post(f"/dst/party/{order.token}/cart/copy",
                         json={"from": breakfast, "to": lunch}).json()
    assert copied["ok"]
    lunch_lines = {(l["id"], l["quantity"]) for l in copied["cart"] if l["session"] == lunch}
    assert lunch_lines == {("veg-biryani", 10), ("gulab-jamun", 30)}
    # The copy is its own: changing it leaves breakfast as it was.
    _cart(client, order, "veg-biryani", 4, lunch)
    assert {(l.get("session"), l["quantity"]) for l in order.items
            if l["retailer_id"] == "veg-biryani"} == {(breakfast, 10), (lunch, 4)}


async def test_every_meal_needs_dishes_before_the_review(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    _cart(client, order, "veg-biryani", 10, breakfast)
    _cart(client, order, "veg-biryani", 10, lunch)
    found = client.post(f"/dst/party/{order.token}/analyse", json={}).json()
    assert found["ok"] is False and "Dinner" in found["error"]
    _cart(client, order, "chicken-biryani", 10, dinner)
    assert client.post(f"/dst/party/{order.token}/analyse", json={}).json()["ok"]


async def test_each_meal_is_a_delivery_of_its_own(session, cfg, rec, client, dishes, kitchen):
    """Owner: the delivery charge is per meal, and free delivery is judged on
    each meal's own dishes."""
    cfg = await config.save(session, {**cfg.model_dump(), "delivery_charge": 100,
                                      "free_delivery_above": 3000}, "test@shero")
    order = await _planned(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    _cart(client, order, "veg-biryani", 10, breakfast)        # 1,400: charged
    _cart(client, order, "chicken-biryani", 20, lunch)        # 3,600: free
    _cart(client, order, "gulab-jamun", 40, dinner)           # 1,000: charged
    bill = rules.totals(order, cfg)
    assert bill.dish_total == Decimal("6000.00") and bill.delivery_fee == Decimal("200.00")


async def test_one_meal_works_as_before(session, cfg, rec, client, dishes, kitchen):
    order = await to_link(session, cfg)
    assert _sessions(client, order, [_one(cfg)])["ok"]
    assert _keys(order) == []
    answer = _cart(client, order, "veg-biryani", 10)
    assert answer["ok"] and answer["meals"] == [] and answer["cart"][0]["session"] is None


async def test_changing_the_meals_keeps_each_meals_dishes(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    _cart(client, order, "veg-biryani", 10, breakfast)
    _cart(client, order, "chicken-biryani", 20, dinner)
    # Dinner moves to 7 pm on the same day; lunch is taken away.
    three = _three(cfg)
    assert _sessions(client, order, [three[0], {**three[2], "time": "19:00"}])["ok"]
    now = {(l.get("session"), l["retailer_id"]) for l in order.items}
    assert now == {(breakfast, "veg-biryani"), (dinner, "chicken-biryani")}


async def test_the_summary_and_the_team_page_list_dishes_under_each_meal(
        session, cfg, rec, client, dishes, kitchen):
    from tests.party.test_admin import PAGE

    order = await _planned(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    _cart(client, order, "veg-biryani", 10, breakfast)
    _cart(client, order, "chicken-biryani", 20, dinner)
    text = rules.summary(order)
    # Under the event line (which names every meal), a header per meal, its dishes below.
    assert text.index("*Breakfast ·") < text.index("Veg Biryani") < text.index("*Dinner ·") \
        < text.index("Chicken Biryani")
    html = client.get(f"{PAGE}?order={order.number}").text
    assert f'data-meal-group="{lunch}"' in html and "No dishes chosen for this meal yet." in html
    # The team adds a dish to lunch, and changes dinner's quantity.
    answer = client.post(f"{PAGE}/order/{order.number}/dishes", data={
        f"qty:{dinner}::chicken-biryani": "25", f"qty:{breakfast}::veg-biryani": "10",
        "add_session": lunch, "add_id": "gulab-jamun", "add_qty": "30"})
    assert answer.status_code in (200, 303)
    got = {(l.get("session"), l["retailer_id"], l["quantity"]) for l in order.items}
    assert got == {(breakfast, "veg-biryani", 10), (lunch, "gulab-jamun", 30),
                   (dinner, "chicken-biryani", 25)}


def test_the_customer_page_declares_each_function_once():
    """Two `function x(` in one script: the later one silently replaces the
    first (a second mealCount broke the meal tabs and left the menu empty)."""
    import re
    from collections import Counter
    from pathlib import Path
    page = Path(__file__).resolve().parents[2] / "app" / "templates" / "order" / "party.html"
    names = re.findall(r"^\s*function\s+([A-Za-z_$][\w$]*)\s*\(", page.read_text(encoding="utf-8"), re.M)
    twice = sorted(n for n, k in Counter(names).items() if k > 1)
    assert names and not twice, twice
