"""The snack shop page (flow image 6-12), its pay page, and the first payment
(13): the plan goes live and its deliveries are made."""

from __future__ import annotations

import json
import re
from decimal import Decimal

import pytest

from app.snacks import offers, payments, subs
from app.snacks import content as c
from tests.snacks.conftest import BOX, NUMBER, to_shop

pytestmark = pytest.mark.asyncio


def page_state(html: str) -> dict:
    found = re.search(r'<script id="snacks-state" type="application/json">(.*?)</script>', html,
                      re.S)
    assert found, "no state on the page"
    return json.loads(found.group(1))


async def _shop(session, cfg, kitchen, **kw):
    sub = await to_shop(session, cfg, **kw)
    return sub, f"/dst/snacks/{sub.token}"


async def test_the_page_and_its_menu(session, rec, cfg, kitchen, client):
    sub, base = await _shop(session, cfg, kitchen)
    page = client.get(base + "?go=sweets")
    assert page.status_code == 200
    assert 'data-snacks-number' in page.text and sub.number in page.text
    state = page_state(page.text)
    assert state["signing_up"] and state["go"] == "sweets"
    assert state["schedule"]["plan"] == "fortnightly" and state["schedule"]["weeks"] == [1, 3]
    menu = client.get(base + "/menu").json()
    assert menu["ok"] and len(menu["products"]) == 12
    assert {p["category"] for p in menu["products"]} >= {"sweets", "savoury", "festival"}
    # The kitchen's price (PPP) never reaches the customer.
    assert "ppp" not in json.dumps(menu) and '"ppp"' not in page.text


async def test_an_unknown_link(client):
    assert client.get("/dst/snacks/nope").status_code == 404
    assert client.get("/dst/snacks/pay/nope").status_code == 404
    assert client.post("/dst/snacks/nope/box", json={}).json()["gone"]


async def test_box_schedule_review_confirm_and_a_test_payment(session, rec, cfg, kitchen,
                                                              client):
    sub, base = await _shop(session, cfg, kitchen)

    # 7-8. The snack box (prices from the menu, never the browser).
    done = client.post(base + "/box", json={"items": BOX + [
        {"product_id": "mysore-pak", "pack": "200g", "quantity": 1, "unit_price": "1"}]}).json()
    assert done["ok"]
    lines = {i["name"]: i for i in done["state"]["items"]}
    assert lines["Mysore Pak"]["quantity"] == 2 and lines["Mysore Pak"]["price"] == "₹360"
    await session.flush()
    assert sub.stage == c.CART and sub.box_total == Decimal("580.00")

    # 9. Delivery: the 2nd and 4th Saturday, the evening slot.
    bad = client.post(base + "/schedule", json={"weeks": [2], "time_slot": "x"}).json()
    assert not bad["ok"]
    slot = done["state"]["schedule"]["slots"][-1]
    done = client.post(base + "/schedule", json={
        "plan": "fortnightly", "weeks": [2, 4], "time_slot": slot,
        "address": "12, 3rd Street, Anna Nagar, Chennai"}).json()
    assert done["ok"], done
    assert done["state"]["schedule"]["weeks"] == [2, 4]
    assert len(done["state"]["schedule"]["preview"]) == 2
    await session.flush()
    assert sub.stage == c.DELIVERY

    # 10. Review: 2 deliveries of ₹580, 5% off a subscription, free delivery (under ₹999? no: 580).
    bill = done["state"]["bill"]
    assert bill["deliveries"] == 2 and bill["subtotal"] == "₹1,160"
    assert bill["plan_discount"] == "₹58" and bill["delivery_fee"] == "₹98"
    assert bill["total"] == "₹1,200"
    client.post(base + "/review", json={"consent": True})
    await session.flush()
    assert sub.consent and sub.consent_at

    # 11-12. Confirm Plan: Pay Now goes on WhatsApp.
    done = client.post(base + "/confirm", json={}).json()
    assert done["ok"] and done["pay_url"].endswith(f"/snacks/pay/{sub.token}")
    url, label = rec.links()[-1]
    assert url == f"https://bot.example/dst/snacks/pay/{sub.token}" and label == "Pay ₹1,200 Securely"
    await session.flush()
    assert sub.stage == c.PAYMENT

    page = client.get(f"/dst/snacks/pay/{sub.token}")
    assert page.status_code == 200 and 'data-snacks-pay="pay"' in page.text
    assert "₹1,200" in page.text and "data-snacks-test" in page.text

    # A test payment (Test mode): the plan is live.
    rec.clear()
    assert client.post(f"/dst/snacks/pay/{sub.token}/test-paid").status_code == 303
    await session.flush()
    assert sub.status == "active" and sub.stage == c.ACTIVE and sub.activated_at
    cycle = (await subs.cycles(session, sub))[0]
    assert cycle.paid_at and cycle.test_payment and cycle.status == "paid"
    made = await subs.deliveries(session, sub)
    assert [d.number for d in made] == ["SNS-O-2001", "SNS-O-2002"]
    assert all(d.status == "confirmed" and d.outlet_name == "Shero Anna Nagar" for d in made)
    assert sum(d.amount for d in made) == cycle.total
    assert sub.next_delivery_on == made[0].deliver_on and sub.next_review_on
    # 13. Subscription Confirmed, with its two buttons.
    assert rec.buttons() == ["View My Subscription", "Contact Support"]
    assert sub.number in rec.bodies()[-1]
    page = client.get(f"/dst/snacks/pay/{sub.token}")
    assert 'data-snacks-pay="paid"' in page.text
    # The subscriber's own page.
    state = page_state(client.get(f"/dst/snacks/{sub.token}?go=view").text)
    assert state["view"] == "plan" and state["status"] == "active"
    assert [d["number"] for d in state["deliveries"]] == ["SNS-O-2001", "SNS-O-2002"]


async def test_a_box_below_the_smallest_is_not_confirmed(session, rec, cfg, kitchen, client):
    sub, base = await _shop(session, cfg, kitchen)
    client.post(base + "/box", json={"items": [{"product_id": "madras-mixture", "pack": "200g",
                                                "quantity": 1}]})
    slot = cfg.time_slots[0]
    client.post(base + "/schedule", json={"plan": "fortnightly", "weeks": [1, 3],
                                          "time_slot": slot, "address": "12, 3rd Street, Chennai"})
    done = client.post(base + "/confirm", json={}).json()
    assert not done["ok"] and "₹300" in done["error"]
    await session.flush()
    assert sub.stage != c.PAYMENT and not [u for u, _ in rec.links() if "/pay/" in u]


async def test_a_one_time_order(session, rec, cfg, kitchen, client):
    sub, base = await _shop(session, cfg, kitchen, plan="one")
    assert sub.kind == "one_time"
    state = client.post(base + "/box", json={"items": BOX}).json()["state"]
    day = state["schedule"]["one_time_dates"][3]["iso"]
    done = client.post(base + "/schedule", json={
        "plan": "one", "deliver_on": day, "time_slot": cfg.time_slots[0],
        "address": "12, 3rd Street, Anna Nagar, Chennai"}).json()
    assert done["ok"], done
    bill = done["state"]["bill"]
    assert bill["deliveries"] == 1 and not bill["has_plan_discount"]
    assert bill["total"] == "₹449"          # 400 + 49 delivery
    assert client.post(base + "/confirm", json={}).json()["ok"]
    client.post(f"/dst/snacks/pay/{sub.token}/test-paid")
    await session.flush()
    assert sub.status == "active" and sub.kind == "one_time"
    made = await subs.deliveries(session, sub)
    assert len(made) == 1 and made[0].deliver_on.isoformat() == day
    assert "Order" in rec.bodies()[-1] or "order" in rec.bodies()[-1]


async def test_a_coupon_on_the_review_step(session, rec, cfg, kitchen, client):
    await offers.save(session, {"code": "DIWALI10", "title": "Diwali", "discount_type": "percent",
                                "discount_value": "10"}, "ops")
    sub, base = await _shop(session, cfg, kitchen)
    client.post(base + "/box", json={"items": BOX})
    client.post(base + "/schedule", json={"plan": "fortnightly", "weeks": [1, 3],
                                          "time_slot": cfg.time_slots[0],
                                          "address": "12, 3rd Street, Chennai"})
    assert not client.post(base + "/review", json={"promo_code": "NOPE"}).json()["ok"]
    done = client.post(base + "/review", json={"promo_code": "diwali10"}).json()
    assert done["ok"] and done["state"]["notice"].startswith("DIWALI10 applied")
    bill = done["state"]["bill"]
    # 800 - 5% (40) = 760; 10% off that = 76.
    assert bill["has_discount"] and bill["discount"] == "₹76"
    assert done["state"]["offers"][0]["code"] == "DIWALI10"


async def test_the_razorpay_webhook_confirms_only_the_right_amount(session, rec, cfg, kitchen,
                                                                   client, razorpay_keys):
    sub, base = await _shop(session, cfg, kitchen)
    client.post(base + "/box", json={"items": BOX})
    client.post(base + "/schedule", json={"plan": "fortnightly", "weeks": [1, 3],
                                          "time_slot": cfg.time_slots[0],
                                          "address": "12, 3rd Street, Chennai"})
    client.post(base + "/confirm", json={})
    cycle = (await subs.cycles(session, sub))[0]
    cycle.payment_link_id = "plink_1"
    await session.flush()
    wrong = await payments.handle_webhook(session, "payment_link.paid", {"id": "plink_1"},
                                          {"id": "pay_1", "amount": 100})
    assert wrong["check"] and not wrong["paid"]
    await session.flush()
    assert sub.needs_team and sub.status == "lead"
    paid = await payments.handle_webhook(
        session, "payment_link.paid", {"id": "plink_1"},
        {"id": "pay_2", "amount": int(cycle.total * 100)})
    assert paid["paid"] is True
    await session.flush()
    assert sub.status == "active"
    # Twice is once.
    again = await payments.handle_webhook(
        session, "payment_link.paid", {"id": "plink_1"},
        {"id": "pay_2", "amount": int(cycle.total * 100)})
    assert again["paid"] is False
    assert len(await subs.deliveries(session, sub)) == 2


async def test_not_a_test_number_without_razorpay_goes_to_the_team(session, rec, kitchen,
                                                                   client):
    from app.snacks import config

    cfg = await config.save(session, {"mode": "test", "test_numbers": [NUMBER],
                                      "test_payments": False}, "t")
    sub, base = await _shop(session, cfg, kitchen)
    client.post(base + "/box", json={"items": BOX})
    client.post(base + "/schedule", json={"plan": "fortnightly", "weeks": [1, 3],
                                          "time_slot": cfg.time_slots[0],
                                          "address": "12, 3rd Street, Chennai"})
    done = client.post(base + "/confirm", json={}).json()
    assert not done["ok"] and "team" in done["error"]
    await session.flush()
    assert sub.needs_team
