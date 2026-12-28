"""Party Orders' Offers, Loyalty, Kitchens, Payouts and Customers tabs: its own
codes, its own points and its own orders (the owner, 16 Dec 2026: all of
them are needed on the party dashboard, for India and the US)."""

from __future__ import annotations

from decimal import Decimal

from app.party import loyalty, orders
from app.party import offers as party_offers
from tests.party.test_web import _planned

PAGE = "/dst/admin/party"


def _coupon(client, order, code):
    return client.post(f"/dst/party/{order.token}/coupon", json={"code": code}).json()


async def _paid(session, cfg, client, **kw):
    order = await _planned(session, cfg, client, **kw)
    assert client.post(f"/dst/party/{order.token}/confirm", json={}).json()["ok"]
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    assert order.is_paid
    return order


# --- Offers ------------------------------------------------------------------------
async def test_an_offer_is_added_changed_paused_and_deleted_on_the_offers_tab(
        session, cfg, rec, client, dishes, kitchen):
    page = client.get(f"{PAGE}?tab=offers").text
    assert "data-party-offers-empty" in page and "data-party-offer-form" in page
    client.post(f"{PAGE}/offers", data={
        "code": "bday15", "title": "Birthday 15", "discount_type": "percent",
        "discount_value": "15", "max_discount": "1000", "min_order": "2000",
        "per_customer_limit": "1", "is_active": "1", "listed": "1"})
    [offer] = await party_offers.load(session)
    assert (offer.code, offer.discount_value, offer.max_discount) == (
        "BDAY15", Decimal("15"), Decimal("1000"))
    assert 'data-party-offer="BDAY15"' in client.get(f"{PAGE}?tab=offers").text

    # A customer sees it and it takes 15% off ₹9,000.
    order = await _planned(session, cfg, client)
    listed = client.get(f"/dst/party/{order.token}/offers").json()["offers"]
    assert [o["code"] for o in listed] == ["BDAY15"]
    assert _coupon(client, order, "BDAY15")["coupon"]["saving"] == 1000.0     # the cap

    # Changed: the form opens with its values, and saves over it.
    assert 'value="BDAY15"' in client.get(f"{PAGE}?tab=offers&edit={offer.id}").text
    client.post(f"{PAGE}/offers", data={
        "offer_id": offer.id, "code": "BDAY15", "title": "Birthday 15", "discount_type": "flat",
        "discount_value": "300", "is_active": "1", "listed": "1"})
    [offer] = await party_offers.load(session)
    assert offer.discount_type == "flat" and offer.max_discount is None

    client.post(f"{PAGE}/offers/{offer.id}/pause")
    assert not (await party_offers.load(session))[0].is_active
    assert "not active" in _coupon(client, order, "BDAY15")["error"]
    client.post(f"{PAGE}/offers/{offer.id}/resume")
    assert (await party_offers.load(session))[0].is_active

    client.post(f"{PAGE}/offers/{offer.id}/delete")                  # not ticked: kept
    assert len(await party_offers.load(session)) == 1
    client.post(f"{PAGE}/offers/{offer.id}/delete", data={"sure": "1"})
    assert await party_offers.load(session) == []


async def test_an_offer_with_a_mistake_is_not_saved(session, cfg, client):
    for bad in ({"code": "POINTS", "title": "x", "discount_value": "10"},   # the points' code
                {"code": "OK10", "title": "x", "discount_value": "150"},    # more than 100%
                {"code": "OK10", "title": "x", "discount_value": "10",
                 "starts_on": "2026-12-20", "ends_on": "2026-12-10"}):
        answer = client.post(f"{PAGE}/offers", data={"discount_type": "percent", **bad},
                             follow_redirects=True)
        assert "Not saved" in answer.text, bad
    await party_offers.save(session, {"code": "TWICE", "title": "t", "discount_value": "5"}, "t")
    answer = client.post(f"{PAGE}/offers", data={
        "code": "twice", "title": "again", "discount_type": "percent", "discount_value": "5"},
        follow_redirects=True)
    assert "already has the code TWICE" in answer.text


# --- Loyalty -----------------------------------------------------------------------
async def _rules(client, **changes):
    form = {"enabled": "1", "name": "Party Rewards", "points_per_currency": "0.1",
            "minimum_earn_subtotal": "1000", "first_order_bonus": "50", "point_value": "1",
            "minimum_redeem_points": "100", "maximum_redeem_percent": "10",
            "maximum_redeem_amount": "0", **changes}
    return client.post(f"{PAGE}/loyalty", data={k: v for k, v in form.items() if v is not None},
                       follow_redirects=True)


async def test_loyalty_is_off_until_switched_on(session, cfg, rec, client, dishes, kitchen):
    assert not (await loyalty.policy(session)).enabled
    page = client.get(f"{PAGE}?tab=loyalty").text
    assert "is OFF" in page and "data-party-loyalty-form" in page
    order = await _paid(session, cfg, client)
    assert await loyalty.balance(session, order.whatsapp_number) == 0


async def test_paid_party_orders_earn_points_that_the_next_order_can_use(
        session, cfg, rec, client, dishes, kitchen):
    from tests.party.conftest import say

    assert "is ON" in (await _rules(client)).text
    first = await _paid(session, cfg, client)                       # ₹9,000 of dishes
    # 900 for the dishes (0.1 a rupee) and 50 for a first party order.
    assert await loyalty.balance(session, first.whatsapp_number) == 950
    timeline = client.get(f"{PAGE}?order={first.number}").text
    assert "950 points earned" in timeline

    await say(session, cfg, "Party Order")
    second = await orders.current(session, first.whatsapp_number)
    from tests.party.test_web import _cart, _event, _location
    _event(client, second, cfg)
    _location(client, second)
    _cart(client, second)
    listed = client.get(f"/dst/party/{second.token}/offers").json()["offers"]
    assert listed[0]["code"] == "POINTS" and listed[0]["saving"] == 900.0  # 10% of ₹9,000
    applied = _coupon(client, second, "points")
    assert applied["ok"] and applied["coupon"]["saving"] == 900.0
    bill = client.post(f"/dst/party/{second.token}/analyse", json={}).json()["bill"]
    assert bill["discount"] == 900.0
    assert client.post(f"/dst/party/{second.token}/confirm", json={}).json()["ok"]
    client.post(f"/dst/party/pay/{second.token}/test-paid")
    # 900 used; 810 earned on the ₹8,100 the dishes came to; no second bonus.
    assert await loyalty.balance(session, first.whatsapp_number) == 950 - 900 + 810
    page = client.get(f"{PAGE}?tab=loyalty").text
    assert "data-party-loyalty-balances" in page and "860" in page and "-900" in page


async def test_too_few_points_are_not_offered(session, cfg, rec, client, dishes, kitchen):
    await _rules(client, first_order_bonus="0", minimum_redeem_points="5000")
    order = await _paid(session, cfg, client)
    assert await loyalty.balance(session, order.whatsapp_number) == 900
    other = await _planned(session, cfg, client)
    assert "POINTS" not in [o["code"] for o in
                            client.get(f"/dst/party/{other.token}/offers").json()["offers"]]
    assert "not have enough points" in _coupon(client, other, "POINTS")["error"]


async def test_an_admin_adds_and_takes_points_by_hand(session, cfg, rec, client, dishes, kitchen):
    order = await _paid(session, cfg, client)
    answer = client.post(f"{PAGE}/loyalty/adjust", data={
        "number": order.whatsapp_number, "points": "250", "note": "Sorry for the late van"},
        follow_redirects=True)
    assert "now have 250 points" in answer.text
    assert "Sorry for the late van" in client.get(f"{PAGE}?order={order.number}").text
    refused = client.post(f"{PAGE}/loyalty/adjust", data={
        "number": order.whatsapp_number, "points": "-500", "note": "too many"},
        follow_redirects=True)
    assert "no more than that" in refused.text
    assert await loyalty.balance(session, order.whatsapp_number) == 250
    nobody = client.post(f"{PAGE}/loyalty/adjust", data={
        "number": "919999999999", "points": "10", "note": "x"}, follow_redirects=True)
    assert "No party order from that WhatsApp number" in nobody.text


# --- Customers, Kitchens, Payouts -----------------------------------------------------
async def test_the_customers_tab_lists_party_customers(session, cfg, rec, client, dishes,
                                                       kitchen):
    order = await _paid(session, cfg, client)
    order.test_payment = False                    # what they spent leaves test payments out
    await session.flush()
    page = client.get(f"{PAGE}?tab=customers").text
    assert f'data-party-customer="{order.whatsapp_number[-4:]}"' in page
    assert order.number in page and "₹9,450" in page and "1 customer" in page
    assert "Nobody matches" in client.get(f"{PAGE}?tab=customers&q=zzzz").text
    assert order.number in client.get(f"{PAGE}?tab=customers&q=Priya").text


async def _with_ppp(session, order, ppp="120"):
    """The party menu's PPP on the order's dishes (the test menu has none)."""
    order.items = [{**line, "unit_ppp": ppp} for line in order.items]
    await session.flush()


async def test_kitchens_and_payouts_show_what_each_kitchen_is_owed(
        session, cfg, rec, client, dishes, kitchen):
    order = await _paid(session, cfg, client)
    order.test_payment = False                                    # a real payment, for the sums
    await _with_ppp(session, order)                               # 50 x ₹120
    page = client.get(f"{PAGE}?tab=kitchens").text
    assert f'data-party-kitchen="{kitchen.code}"' in page and "₹6,000" in page

    payouts = client.get(f"{PAGE}?tab=payouts").text
    assert f'data-party-payout-kitchen="{kitchen.code}"' in payouts
    assert "PPP owed ₹6,000" in payouts and order.number in payouts
    csv = client.get(f"{PAGE}/payouts.csv").text.splitlines()
    assert csv[0].startswith("Kitchen,Kitchen code,Party Order ID")
    assert order.number in csv[1] and "6000.00" in csv[1]


async def test_payouts_leave_test_payments_out_unless_asked(
        session, cfg, rec, client, dishes, kitchen):
    order = await _paid(session, cfg, client)                     # a test payment
    assert "data-party-payouts-empty" in client.get(f"{PAGE}?tab=payouts").text
    page = client.get(f"{PAGE}?tab=payouts&tests=1&by=paid").text
    assert order.number in page and "a dish has no PPP" in page
