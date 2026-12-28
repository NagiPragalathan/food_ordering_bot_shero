"""Offers and coupon codes on a party order: Party Orders' own codes (its
Offers tab, app/party/offers.py), with the same money rules as everyday
ordering. SMO's codes do not work on a party order (owner, 16 Dec 2026)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest_asyncio

from app.db.models import DiscountType, Placement, Promotion
from app.party import orders, rules
from app.party import content as c
from app.party import offers as party_offers
from tests.party.conftest import to_link
from tests.party.test_web import _cart, _event, _location, _planned

PAGE = "/dst/admin/party"


async def _promo(session, code, *, kind=DiscountType.PERCENT, value="10", **fields):
    """A party offer, as the Offers tab adds it."""
    return await party_offers.save(session, {
        "title": f"{code} offer", "code": code, "discount_type": str(kind),
        "discount_value": value, **{k: v for k, v in fields.items()}}, "test")


async def _pause(session, offer):
    await party_offers.set_active(session, offer.id, False, "test")


async def _usage(session, offer):
    return (await party_offers.usage(session, [offer.code]))[offer.code]


@pytest_asyncio.fixture
async def party10(session):
    """10% off the dishes, up to ₹500, for orders of ₹5,000 or more."""
    return await _promo(session, "PARTY10", min_order=Decimal("5000"),
                        max_discount=Decimal("500"), description="10% off party orders")


def _coupon(client, order, code):
    return client.post(f"/dst/party/{order.token}/coupon", json={"code": code}).json()


async def test_the_review_lists_the_offers_and_takes_a_code(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client)                    # ₹9,000 of food
    listed = client.get(f"/dst/party/{order.token}/offers").json()
    assert [o["code"] for o in listed["offers"]] == ["PARTY10"]
    assert listed["offers"][0]["eligible"] and listed["applied"] is None

    wrong = _coupon(client, order, "NOSUCH")
    assert not wrong["ok"] and "not a valid code" in wrong["error"]

    applied = _coupon(client, order, " party10 ")
    assert applied["ok"] and applied["coupon"]["code"] == "PARTY10"
    assert applied["coupon"]["applied"] and applied["coupon"]["saving"] == 500.0   # the cap
    assert order.promo_code == "PARTY10"
    assert client.get(f"/dst/party/{order.token}/offers").json()["applied"]["code"] == "PARTY10"


async def test_a_coupon_comes_off_the_dishes_and_tax_is_on_what_is_left(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client)
    _coupon(client, order, "PARTY10")
    found = client.post(f"/dst/party/{order.token}/analyse", json={}).json()
    assert found["kind"] == "standard" and found["coupon"]["applied"]
    assert found["bill"] == {"dish_total": 9000.0, "delivery_fee": 0.0, "tax": 425.0,
                             "total": 8925.0, "discount": 500.0,
                             "discount_label": "Coupon PARTY10"}

    rec.clear()
    sent = client.post(f"/dst/party/{order.token}/confirm",
                       json={"kind": "standard", "total": 8925}).json()
    assert sent["ok"] and sent["state"]["bill"]["discount"] == 500.0
    body = rec.last()[1]
    assert "Coupon PARTY10: -₹500" in body and "₹8,925" in body
    assert order.discount == Decimal("500.00") and order.total == Decimal("8925.00")
    assert order.promotion_id is None and order.promo_title == "PARTY10 offer"

    page = client.get(f"/dst/party/pay/{order.token}").text
    assert "data-party-discount" in page and "Coupon PARTY10" in page and "−₹500" in page
    assert "Pay ₹8,925 (test)" in page
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    assert order.amount_paid == Decimal("8925.00")


async def test_a_coupon_for_the_whole_cart_still_leaves_something_to_pay(
        session, cfg, rec, client, dishes, kitchen):
    await _promo(session, "ALLFREE", value="100")
    order = await _planned(session, cfg, client)
    _coupon(client, order, "ALLFREE")
    bill = client.post(f"/dst/party/{order.token}/analyse", json={}).json()["bill"]
    # A total of 0 cannot be charged: the customer was stuck at checkout.
    assert bill["total"] >= float(rules.MIN_TOTAL) and bill["discount"] < bill["dish_total"]
    assert bill["total"] == round(bill["dish_total"] + bill["delivery_fee"] + bill["tax"]
                                  - bill["discount"], 2)
    sent = client.post(f"/dst/party/{order.token}/confirm", json={}).json()
    assert sent["ok"] and order.total >= rules.MIN_TOTAL
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    assert order.is_paid and order.amount_paid == order.total


async def test_a_code_the_cart_is_too_small_for_waits_until_it_qualifies(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client, quantity=10)       # ₹1,800: below the minimum
    applied = _coupon(client, order, "PARTY10")
    assert applied["ok"] and not applied["coupon"]["applied"]
    assert "Add ₹3,200.00 more to use PARTY10" in applied["coupon"]["message"]
    found = client.post(f"/dst/party/{order.token}/analyse", json={}).json()
    assert found["bill"]["discount"] == 0.0 and found["bill"]["total"] == 1890.0

    _cart(client, order, quantity=30)                               # ₹5,400: it now applies
    found = client.post(f"/dst/party/{order.token}/analyse", json={}).json()
    assert found["coupon"]["applied"] and found["bill"]["discount"] == 500.0

    # Confirmed below the minimum, the code takes nothing and is not used.
    _cart(client, order, quantity=10)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert order.discount == 0 and order.promo_title is None
    assert (await _usage(session, party10)).used == 0


async def test_removing_the_code_puts_the_full_price_back(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client)
    _coupon(client, order, "PARTY10")
    assert client.post(f"/dst/party/{order.token}/coupon/remove").json()["ok"]
    assert order.promo_code is None
    found = client.post(f"/dst/party/{order.token}/analyse", json={}).json()
    assert found["coupon"] is None and found["bill"]["total"] == 9450.0


async def test_free_delivery_and_flat_codes(session, cfg, rec, client, dishes, kitchen):
    from app.party import config

    await _promo(session, "FREEDEL", kind=DiscountType.FREE_DELIVERY, value="0")
    await _promo(session, "FLAT300", kind=DiscountType.FLAT, value="300")
    charged = await config.save(session, {**cfg.model_dump(), "delivery_charge": "400"}, "t")
    order = await _planned(session, charged, client)

    _coupon(client, order, "FREEDEL")
    bill = client.post(f"/dst/party/{order.token}/analyse", json={}).json()["bill"]
    # Free delivery takes off the delivery charge; tax stays on all the food.
    assert (bill["delivery_fee"], bill["discount"], bill["tax"], bill["total"]) == (
        400.0, 400.0, 450.0, 9450.0)

    _coupon(client, order, "FLAT300")
    bill = client.post(f"/dst/party/{order.token}/analyse", json={}).json()["bill"]
    assert (bill["discount"], bill["tax"], bill["total"]) == (300.0, 435.0, 9535.0)


async def test_an_expired_or_paused_code_is_refused_and_dropped(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client)
    expired = await _promo(session, "OLD20", value="20",
                           ends_on=rules.today(cfg) - timedelta(days=1))
    assert "expired" in _coupon(client, order, "OLD20")["error"]
    assert expired.code not in [o["code"] for o in
                                client.get(f"/dst/party/{order.token}/offers").json()["offers"]]

    _coupon(client, order, "PARTY10")
    await _pause(session, party10)                                # paused after they applied it
    found = client.post(f"/dst/party/{order.token}/analyse", json={}).json()
    assert found["coupon"] is None and "removed" in found["coupon_notice"]
    assert order.promo_code is None and found["bill"]["total"] == 9450.0


async def test_confirm_shows_the_order_again_when_the_coupon_stopped_working(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client)
    _coupon(client, order, "PARTY10")
    client.post(f"/dst/party/{order.token}/analyse", json={})
    await _pause(session, party10)
    rec.clear()
    stale = client.post(f"/dst/party/{order.token}/confirm",
                        json={"kind": "standard", "total": 8925}).json()
    assert not stale["ok"] and stale["reanalyse"] and "not active" in stale["error"]
    assert rec.to_customer() == [] and order.payment_status == "not_started"


async def test_a_party_order_counts_as_a_use_of_its_code(
        session, cfg, rec, client, dishes, kitchen):
    once = await _promo(session, "ONCE", value="5", usage_limit=1, per_customer_limit=1)
    first = await _planned(session, cfg, client)
    _coupon(client, first, "ONCE")
    client.post(f"/dst/party/{first.token}/confirm", json={})
    # Pay Now is open: the one use is held, so another customer cannot take it.
    used = await _usage(session, once)
    assert (used.paid, used.held) == (0, 1)
    other = await orders.create(session, "919876500099")
    assert "fully claimed" in _coupon(client, other, "ONCE")["error"]

    client.post(f"/dst/party/pay/{first.token}/test-paid")
    used = await _usage(session, once)
    assert (used.paid, used.held) == (1, 0)
    assert used.discount_given == Decimal("450.00") and used.revenue == first.total
    # Paid once: the same customer's next party order cannot use it again.
    from tests.party.conftest import say
    await say(session, cfg, "Party Order")
    second = await orders.current(session, first.whatsapp_number)
    assert second.number != first.number
    assert "fully claimed" in _coupon(client, second, "ONCE")["error"] or \
        "already used" in _coupon(client, second, "ONCE")["error"]


async def test_changing_the_order_gives_the_use_back_until_it_is_confirmed_again(
        session, cfg, rec, client, dishes, kitchen):
    once = await _promo(session, "ONCE", value="5", usage_limit=1)
    order = await _planned(session, cfg, client)
    _coupon(client, order, "ONCE")
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert (await _usage(session, once)).held == 1
    client.post(f"/dst/party/{order.token}/reopen")
    assert order.promo_title is None and order.promo_code == "ONCE"
    assert (await _usage(session, once)).used == 0
    assert client.post(f"/dst/party/{order.token}/confirm", json={}).json()["ok"]
    assert order.promo_title == "ONCE offer" and (await _usage(session, once)).held == 1


async def test_a_first_order_only_code_is_not_for_someone_who_has_paid_a_party_order(
        session, cfg, rec, client, dishes, kitchen):
    from tests.party.conftest import say

    await _promo(session, "WELCOME", value="15", first_order_only=True)
    first = await _planned(session, cfg, client)
    assert _coupon(client, first, "WELCOME")["ok"]
    client.post(f"/dst/party/{first.token}/coupon/remove")
    client.post(f"/dst/party/{first.token}/confirm", json={})
    client.post(f"/dst/party/pay/{first.token}/test-paid")
    await say(session, cfg, "Party Order")
    second = await orders.current(session, first.whatsapp_number)
    assert "first party order only" in _coupon(client, second, "WELCOME")["error"]


async def test_on_a_bulk_order_the_executives_quote_decides_the_discount(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client, guests=150)
    _coupon(client, order, "PARTY10")
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert order.order_type == "bulk" and order.promo_code == "PARTY10"
    assert order.promo_title is None                                # not a use until quoted
    detail = client.get(f"{PAGE}?order={order.number}").text
    assert "data-party-coupon" in detail and "PARTY10" in detail and "₹500" in detail
    assert 'name="discount" value="500.00"' in detail

    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/quote",
                data={"food": "9000", "discount": "500", "delivery": "0"})
    assert (order.discount, order.tax, order.total) == (
        Decimal("500.00"), Decimal("425.00"), Decimal("8925.00"))
    assert order.promo_title == "PARTY10 offer" and "Coupon PARTY10: -₹500" in rec.last()[1]
    assert order.stage == c.QUOTE_SENT

    # A quote with no discount drops the code.
    client.post(f"{PAGE}/order/{order.number}/quote",
                data={"food": "8500", "discount": "0", "delivery": "0"})
    assert order.discount == 0 and order.promo_title is None and order.promo_code is None
    assert order.total == Decimal("8925.00")


async def test_a_bulk_order_approved_at_its_own_total_counts_as_a_use_of_the_code(
        session, cfg, rec, client, dishes, kitchen, party10):
    """"Approve at this total: send Pay Now" keeps the customer's coupon
    discount in the total, so it is a use of that code (as a quote is)."""
    order = await _planned(session, cfg, client, guests=150)
    _coupon(client, order, "PARTY10")
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert order.promo_title is None and order.discount > 0
    client.post(f"{PAGE}/order/{order.number}/pay_link")
    assert order.stage == c.PAYMENT_PENDING
    assert order.promo_title == "PARTY10 offer" and (await _usage(session, party10)).held == 1


async def test_an_executive_can_give_a_discount_without_a_code(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client, guests=150)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/quote",
                data={"food": "9000", "discount": "1000", "delivery": "200"})
    assert (order.discount, order.tax, order.total) == (
        Decimal("1000.00"), Decimal("400.00"), Decimal("8600.00"))
    assert "Discount: -₹1,000" in rec.last()[1] and order.promotion_id is None
    assert "Discount" in client.get(f"/dst/party/pay/{order.token}").text


async def test_the_csv_and_the_order_page_show_the_coupon(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client)
    _coupon(client, order, "PARTY10")
    client.post(f"/dst/party/{order.token}/confirm", json={})
    rows = client.get(f"{PAGE}/export.csv").text.splitlines()
    assert "Coupon,Discount" in rows[0] and "PARTY10,500.00" in rows[1]
    assert "data-party-discount" in client.get(f"{PAGE}?order={order.number}").text


async def test_the_party_offers_tab_counts_its_uses(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await _planned(session, cfg, client)
    _coupon(client, order, "PARTY10")
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    used = await _usage(session, party10)
    assert used.paid == 1 and used.discount_given == Decimal("500.00")
    page = client.get(f"{PAGE}?tab=offers").text
    assert 'data-party-offer="PARTY10"' in page and "₹500" in page


async def test_an_smo_code_does_not_work_on_a_party_order(
        session, cfg, rec, client, dishes, kitchen):
    """Party Orders' codes are its own: SMO's everyday codes are not taken."""
    session.add(Promotion(title="SMO 20", code="SMO20", discount_type=DiscountType.PERCENT,
                          discount_value=Decimal("20"), placement=Placement.CHECKOUT))
    await session.flush()
    order = await _planned(session, cfg, client)
    assert "not a valid code" in _coupon(client, order, "SMO20")["error"]
    listed = client.get(f"/dst/party/{order.token}/offers").json()["offers"]
    assert "SMO20" not in [o["code"] for o in listed]


async def test_an_unlisted_code_works_when_typed(session, cfg, rec, client, dishes, kitchen):
    await _promo(session, "VIP5", value="5", listed=False)
    order = await _planned(session, cfg, client)
    assert client.get(f"/dst/party/{order.token}/offers").json()["offers"] == []
    assert _coupon(client, order, "vip5")["ok"]


async def test_a_coupon_cannot_be_changed_once_the_order_is_sent(
        session, cfg, rec, client, dishes, kitchen, party10):
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    _location(client, order)
    _cart(client, order)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert _coupon(client, order, "PARTY10")["locked"]
    assert client.post(f"/dst/party/{order.token}/coupon/remove").json()["locked"]
