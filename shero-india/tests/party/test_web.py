"""The party page: the event, the location, the menu and cart, Analyse order
(standard or bulk), and the pay page Pay Now opens."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

from app.party import config, orders, payments, rules
from app.party import content as c
from tests.party.conftest import NUMBER, to_link


def _day(cfg, days: int) -> str:
    return (rules.today(cfg) + timedelta(days=days)).isoformat()


def _event(client, order, cfg, *, guests=50, days=10, kind="Birthday"):
    return client.post(f"/dst/party/{order.token}/event", json={"food": "both", "type": kind, "date": _day(cfg, days), "guests": guests, "time": "13:00"}).json()


def _location(client, order, pin="600001"):
    return client.post(f"/dst/party/{order.token}/location", json={
        "postal_code": pin, "address": "Lakshmi Hall, 4 Mount Road, Chennai"}).json()


async def test_a_dish_that_went_off_the_menu_is_named_at_confirm(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    assert _cart(client, order, "gulab-jamun", 20)["ok"]
    client.post(f"/dst/party/{order.token}/analyse", json={})
    await session.delete(dishes["gulab-jamun"])
    await session.flush()
    rec.clear()
    answer = client.post(f"/dst/party/{order.token}/confirm", json={}).json()
    assert answer["ok"] is False and answer["reanalyse"] and answer["removed"] == ["Gulab Jamun"]
    assert "Gulab Jamun" in answer["error"] and rec.to_customer() == []
    assert [line["id"] for line in answer["cart"]] == ["chicken-biryani"]


def _cart(client, order, dish="chicken-biryani", quantity=50):
    return client.post(f"/dst/party/{order.token}/cart",
                       json={"id": dish, "quantity": quantity}).json()


async def _planned(session, cfg, client, *, guests=50, quantity=50, days=10, pin="600001"):
    """An order with its event, location and one dish in, ready to analyse."""
    order = await to_link(session, cfg)
    assert _event(client, order, cfg, guests=guests, days=days)["ok"]
    assert _location(client, order, pin)["ok"]
    assert _cart(client, order, quantity=quantity)["ok"]
    return order


async def test_the_link_opens_the_page_on_the_event_step(session, cfg, rec, client):
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/{order.token}")
    assert page.status_code == 200 and "Tell us about your event" in page.text
    state = json.loads(page.text.split('type="application/json">')[1].split("</script>")[0])
    assert state["view"] == "plan" and state["number"] == order.number
    assert state["first"] == "Priya" and state["config"]["postal_label"] == "PIN code"
    assert "Birthday" in state["config"]["event_types"] and state["config"]["symbol"] == "₹"
    assert f'"/dst/party/{order.token}"' in page.text              # the page's own address
    assert order.stage == c.DETAILS_PENDING


def test_an_unknown_link_says_so(client):
    page = client.get("/dst/party/nosuchtoken")
    assert page.status_code == 404 and "This party link isn't valid" in page.text
    assert client.get("/dst/party/nosuchtoken/menu").json()["gone"]


async def test_the_event_details_are_checked_and_kept(session, cfg, rec, client):
    order = await to_link(session, cfg)
    url = f"/dst/party/{order.token}/event"
    assert "choose the type" in client.post(url, json={}).json()["error"]
    past = client.post(url, json={"food": "both", "type": "Wedding", "date": _day(cfg, -1), "guests": 80,
                                  "time": "12:30"}).json()
    assert not past["ok"] and "passed" in past["error"]
    assert "guests" in client.post(url, json={"food": "both", "type": "Wedding", "date": _day(cfg, 9),
                                              "guests": 0, "time": "12:30"}).json()["error"]

    saved = _event(client, order, cfg, guests=80, kind="Wedding")
    assert saved["ok"] and not saved["urgent"] and "80 guests" in saved["event"]["line"]
    assert "serving 1:00 PM" in saved["event"]["line"]
    assert order.event_type == "Wedding" and order.guest_count == 80
    assert order.stage == c.LOCATION_PENDING


async def test_a_pin_code_a_kitchen_covers_is_serviceable(session, cfg, rec, client, kitchen):
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    assert "6-digit PIN code" in client.post(
        f"/dst/party/{order.token}/location",
        json={"postal_code": "6000", "address": "x"}).json()["error"]
    found = _location(client, order, "600001")
    assert found["ok"] and found["serviceable"]
    assert order.serviceable is True and order.outlet_name == "Shero Anna Nagar"
    assert order.stage == c.MENU_VIEWED


async def test_a_pin_code_outside_the_areas_can_still_plan_and_needs_review(
        session, cfg, rec, client, kitchen):
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    found = _location(client, order, "641001")
    assert found["ok"] and not found["serviceable"]
    assert order.serviceable is False and order.stage == c.MENU_VIEWED
    assert "delivery location needs review" in rules.bulk_reasons(order, cfg)


async def test_the_menu_lists_the_dishes_and_the_cart_takes_exact_quantities(
        session, cfg, rec, client, dishes):
    order = await to_link(session, cfg)
    menu = client.get(f"/dst/party/{order.token}/menu").json()
    assert [cu["name"] for cu in menu["cuisines"]] == ["Chettinad", "Sweets"]
    assert menu["cuisines"][0]["categories"][0]["items"][0]["price"] == 180.0

    cart = _cart(client, order, quantity=40)
    assert cart["count"] == 40 and cart["subtotal"] == 7200.0
    cart = _cart(client, order, "gulab-jamun", 120)
    assert cart["count"] == 160 and cart["subtotal"] == 10200.0
    cart = _cart(client, order, quantity=35)                       # exact, not one more
    assert [line["quantity"] for line in cart["cart"]] == [35, 120]
    assert _cart(client, order, "gulab-jamun", 0)["count"] == 35   # 0 removes it
    assert order.stage == c.CART
    # The price is the menu's, whatever the browser says.
    client.post(f"/dst/party/{order.token}/cart",
                json={"id": "veg-biryani", "quantity": 2, "price": 1})
    assert rules.lines(order)[-1]["unit_price"] == Decimal("140.00")
    assert "no longer available" in _cart(client, order, "no-such-dish", 3)["error"]


async def test_the_party_menu_can_be_limited_to_some_cuisines(session, cfg, rec, client, dishes):
    await config.save(session, {**cfg.model_dump(), "cuisines": ["Sweets"]}, "t")
    order = await to_link(session, cfg)
    menu = client.get(f"/dst/party/{order.token}/menu").json()
    assert [cu["name"] for cu in menu["cuisines"]] == ["Sweets"]


async def test_a_standard_order_gets_pay_now_on_whatsapp_then_pays_on_the_pay_page(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    found = client.post(f"/dst/party/{order.token}/analyse", json={"notes": "Less spicy"}).json()
    assert found["ok"] and found["kind"] == "standard" and found["reasons"] == []
    assert found["bill"] == {"dish_total": 9000.0, "delivery_fee": 0.0, "tax": 450.0,
                             "total": 9450.0, "discount": 0.0, "discount_label": "Discount"}
    assert found["coupon"] is None

    rec.clear()
    sent = client.post(f"/dst/party/{order.token}/confirm",
                       json={"notes": "Less spicy", "kind": "standard", "total": 9450}).json()
    assert sent["ok"] and sent["kind"] == "standard" and sent["state"]["view"] == "pay"
    kind, body, (url, label) = rec.last()
    assert kind == "link" and label == "Pay Now"
    assert url == f"https://bot.example/dst/party/pay/{order.token}"
    assert order.number in body and "50 x Chicken Biryani" in body and "₹9,450" in body
    assert order.stage == c.PAYMENT_PENDING and order.order_type == "standard"
    assert order.special_instructions == "Less spicy" and order.total == Decimal("9450.00")

    # The WhatsApp link opens the pay page: a test number pays with a test payment.
    page = client.get(f"/dst/party/pay/{order.token}")
    assert page.status_code == 200 and 'data-party-pay="pay"' in page.text
    assert "Pay ₹9,450 (test)" in page.text and "50 × Chicken Biryani" in page.text
    assert f'action="/dst/party/pay/{order.token}/test-paid"' in page.text

    rec.clear()
    paid = client.post(f"/dst/party/pay/{order.token}/test-paid")
    assert paid.status_code == 303
    assert order.is_paid and order.test_payment and order.stage == c.CONFIRMED
    body = rec.bodies()[0]
    assert "Payment received" in body and f"Party Order ID: {order.number}" in body
    assert 'data-party-pay="paid"' in client.get(f"/dst/party/pay/{order.token}").text
    assert '"view": "confirmed"' in client.get(f"/dst/party/{order.token}").text


async def test_a_large_event_goes_to_an_executive_for_a_quote(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client, guests=150)
    found = client.post(f"/dst/party/{order.token}/analyse", json={}).json()
    assert found["kind"] == "bulk" and found["reasons"] == ["150 guests (large event)"]

    rec.clear()
    sent = client.post(f"/dst/party/{order.token}/confirm", json={"kind": "bulk"}).json()
    assert sent["ok"] and sent["kind"] == "bulk" and sent["state"]["view"] == "review"
    body = rec.bodies()[0]
    assert "needs a quick review" in body and "150 guests" in body and order.number in body
    assert all(kind != "link" for kind, _, _ in [s[:3] for s in rec.to_customer()])  # no Pay Now
    assert order.stage == c.BULK_REVIEW and order.order_type == "bulk"
    assert order.needs_executive and order.with_team and "handover" in rec.kinds()
    assert order.retarget_tag == c.RT_BULK and order.payment_status == payments.NOT_STARTED
    # Sent: the page no longer takes changes.
    assert client.post(f"/dst/party/{order.token}/cart",
                       json={"id": "chicken-biryani", "quantity": 1}).json()["locked"]


async def test_each_bulk_rule_alone_sends_an_order_to_an_executive(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    assert rules.kind(order, cfg) == "standard"

    _cart(client, order, quantity=100)                              # one dish's quantity
    assert rules.bulk_reasons(order, cfg) == ["100 x Chicken Biryani (large quantity)"]
    _cart(client, order, quantity=50)

    _cart(client, order, "gulab-jamun", 99)
    _cart(client, order, "veg-biryani", 99)
    _cart(client, order, quantity=99)                               # the total quantity
    assert rules.bulk_reasons(order, cfg) == ["297 items in all (large order)"] or \
        "cart value" in " ".join(rules.bulk_reasons(order, cfg))
    for dish in ("gulab-jamun", "veg-biryani"):
        _cart(client, order, dish, 0)

    cheap = await config.save(session, {**cfg.model_dump(), "bulk_cart_value": "5000"}, "t")
    assert rules.bulk_reasons(order, cheap) == ["cart value ₹17,820 (high value)"]
    _cart(client, order, quantity=50)

    order.customisation = True                                      # a special request
    assert rules.bulk_reasons(order, cfg) == ["custom menu or special request"]
    order.customisation = False

    order.event_date = rules.today(cfg) + timedelta(days=1)         # sooner than the notice
    assert rules.bulk_reasons(order, cfg) == ["urgent event date"]


async def test_a_limit_set_to_zero_is_switched_off(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client, guests=500, quantity=400)
    off = await config.save(session, {**cfg.model_dump(), "bulk_item_quantity": 0,
                                      "bulk_total_quantity": 0, "bulk_guest_count": 0,
                                      "bulk_cart_value": "0"}, "t")
    assert rules.bulk_reasons(order, off) == []


async def test_confirm_shows_the_order_again_when_it_changed_since_the_review(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    rec.clear()
    stale = client.post(f"/dst/party/{order.token}/confirm",
                        json={"kind": "standard", "total": 1}).json()
    assert not stale["ok"] and stale["reanalyse"] and rec.to_customer() == []
    assert client.post(f"/dst/party/{order.token}/confirm", json={}).json()["ok"]


async def test_an_incomplete_order_cannot_be_sent(session, cfg, rec, client, dishes):
    order = await to_link(session, cfg)
    assert "type of event" in client.post(f"/dst/party/{order.token}/analyse",
                                          json={}).json()["error"]
    _event(client, order, cfg)
    assert "delivery location" in client.post(f"/dst/party/{order.token}/confirm",
                                              json={}).json()["error"]
    _location(client, order)
    assert "cart is empty" in client.post(f"/dst/party/{order.token}/analyse",
                                          json={}).json()["error"]


async def test_a_standard_order_can_be_changed_before_paying(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert order.payment_status == payments.LINK_SENT
    again = client.post(f"/dst/party/{order.token}/reopen").json()
    assert again["ok"] and again["state"]["view"] == "plan"
    assert order.payment_status == payments.NOT_STARTED and order.stage == c.CART
    assert 'data-party-pay="not_ready"' in client.get(f"/dst/party/pay/{order.token}").text
    assert _cart(client, order, quantity=60)["count"] == 60


async def test_the_delivery_charge_is_free_above_an_amount(session, cfg, rec, client, dishes,
                                                           kitchen):
    order = await _planned(session, cfg, client, quantity=10)       # ₹1,800 of food
    charged = await config.save(session, {**cfg.model_dump(), "delivery_charge": "300",
                                          "free_delivery_above": "5000"}, "t")
    bill = rules.totals(order, charged)
    assert (bill.delivery_fee, bill.tax, bill.total) == (
        Decimal("300.00"), Decimal("90.00"), Decimal("2190.00"))
    _cart(client, order, quantity=40)                               # ₹7,200: free
    assert rules.totals(order, charged).delivery_fee == Decimal("0.00")


async def test_a_live_customer_cannot_pay_online_until_razorpay_is_set_up(
        session, cfg, rec, client, dishes, kitchen):
    """No Razorpay keys: nobody but a test number gets a pay button; the
    order goes to an executive instead."""
    live = await config.save(session, {**cfg.model_dump(), "mode": "live",
                                       "test_numbers": []}, "t")
    order = await _planned(session, live, client)
    found = client.post(f"/dst/party/{order.token}/analyse", json={}).json()
    assert found["kind"] == "bulk" and found["reasons"] == ["online payment is not set up"]
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert order.needs_executive and order.payment_status == payments.NOT_STARTED


def test_amounts_are_grouped_the_indian_way():
    assert rules.show(9450) == "₹9,450" and rules.show("125000.5") == "₹1,25,000.50"
    assert rules.show(999) == "₹999" and rules.show(12345678) == "₹1,23,45,678"


async def test_a_second_party_order_starts_fresh_once_the_first_is_paid(
        session, cfg, rec, client, dishes, kitchen):
    from tests.party.conftest import say

    first = await _planned(session, cfg, client)
    client.post(f"/dst/party/{first.token}/confirm", json={})
    client.post(f"/dst/party/pay/{first.token}/test-paid")
    assert await say(session, cfg, "Party Order") == "welcome"
    second = await orders.current(session, NUMBER)
    assert second.number != first.number and second.customer_name == "Priya"
    assert second.items == [] and first.is_paid


# --- two quantities at once ------------------------------------------------------------------
async def test_cart_changes_for_one_order_take_turns():
    """The lock a cart change holds: one at a time per order, any number of
    orders at once."""
    import asyncio

    from app.party import web

    seen = []

    async def change(token, name):
        async with web._cart_lock(token):
            seen.append(("in", name))
            await asyncio.sleep(0.01)
            seen.append(("out", name))

    await asyncio.gather(change("one", "a"), change("one", "b"), change("two", "c"))
    order_one = [step for step in seen if step[1] in "ab"]
    assert order_one == [("in", "a"), ("out", "a"), ("in", "b"), ("out", "b")]
    assert seen.index(("in", "c")) < seen.index(("out", "a"))          # another order does not wait


async def test_two_dishes_set_at_the_same_moment_are_both_kept(tmp_path, cfg):
    """Two requests, each on its own database session, changing two dishes of
    one order at once: neither writes the cart back without the other's."""
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.db.base import Base
    from app.db.models import Category, Cuisine, MenuItem
    from app.party import orders, web

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cart.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as setup:
        await config.save(setup, cfg.model_dump(), "test")
        cuisine = Cuisine(name="Chettinad", slug="chettinad", position=0)
        setup.add(cuisine)
        await setup.flush()
        section = Category(cuisine_id=cuisine.id, name="Biryani", slug="biryani", position=0)
        setup.add(section)
        await setup.flush()
        for code, name in (("dish-a", "Chicken Biryani"), ("dish-b", "Mutton Biryani")):
            setup.add(MenuItem(category_id=section.id, retailer_id=code, name=name,
                               price=Decimal("200"), currency="INR", is_available=True))
        order = await orders.create(setup, "919999900009")
        token = order.token
        await setup.commit()

    async def request(dish, quantity):
        async with factory() as own:
            async with web._cart_lock(token):
                reply = await web._set_quantity(own, token, {"id": dish, "quantity": quantity})
                await own.commit()
            return reply

    replies = await asyncio.gather(request("dish-a", 40), request("dish-b", 25))
    assert all(reply["ok"] for reply in replies)
    async with factory() as check:
        kept = await orders.by_token(check, token)
        assert {line["retailer_id"]: line["quantity"] for line in kept.items} == {
            "dish-a": 40, "dish-b": 25}
    await engine.dispose()
