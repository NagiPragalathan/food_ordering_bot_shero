"""A party order's money on Razorpay: the link behind the pay page, the
webhook, the signed return, and a link that lapses unpaid. Nothing reaches
Razorpay or WhatsApp."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal

import pytest

from app.integrations.razorpay_gw import checkout as rzp
from app.party import config, nudges, orders, payments
from app.party import content as c
from tests.party.conftest import to_link
from tests.party.test_web import _planned


@pytest.fixture
def razorpay(monkeypatch):
    """Razorpay answers from a script; every call is recorded."""
    recorded, answers = [], {}

    async def api(method, path, *, json_body=None, params=None):
        recorded.append((method, path, json_body))
        return answers.get((method, path))

    monkeypatch.setattr(rzp, "_api", api)
    return recorded, answers


async def _live(session, cfg):
    """Live mode: a real customer, who pays through Razorpay."""
    return await config.save(session, {**cfg.model_dump(), "mode": "live",
                                       "test_numbers": [], "team_numbers": ["919000000001"]},
                             "t")


async def _awaiting_payment(session, cfg, client):
    live = await _live(session, cfg)
    order = await _planned(session, live, client)
    assert client.post(f"/dst/party/{order.token}/confirm", json={}).json()["kind"] == "standard"
    return order, live


def _signed(payload: dict) -> tuple[bytes, dict]:
    body = json.dumps(payload).encode()
    signature = hmac.new(b"hook_secret", body, hashlib.sha256).hexdigest()
    return body, {"X-Razorpay-Signature": signature, "Content-Type": "application/json"}


async def test_pay_opens_a_razorpay_link_for_the_orders_total(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    recorded, answers = razorpay
    answers[("POST", "/payment_links")] = {"id": "plink_1", "short_url": "https://rzp.io/i/abc"}
    order, _ = await _awaiting_payment(session, cfg, client)

    page = client.get(f"/dst/party/pay/{order.token}")
    assert "Pay ₹9,450 securely" in page.text and "data-party-test" not in page.text
    assert f'action="/dst/party/pay/{order.token}/go"' in page.text

    went = client.post(f"/dst/party/pay/{order.token}/go")
    assert went.status_code == 303 and went.headers["location"] == "https://rzp.io/i/abc"
    method, path, body = recorded[-1]
    assert (method, path) == ("POST", "/payment_links")
    assert body["amount"] == 945000 and body["currency"] == "INR"
    assert body["notes"] == {"party_order": order.number}
    assert body["callback_url"] == f"https://bot.example/dst/party/pay/{order.token}/done"
    assert body["customer"]["contact"] == "+919876500001" and body["notify"]["sms"] is False
    assert order.number in body["description"] and "50 x Chicken Biryani" in body["description"]
    assert order.payment_link_id == "plink_1"

    # A second tap reuses the open link.
    client.post(f"/dst/party/pay/{order.token}/go")
    assert len([r for r in recorded if r[1] == "/payment_links"]) == 1


async def test_razorpays_webhook_confirms_the_order_once(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    _, answers = razorpay
    answers[("POST", "/payment_links")] = {"id": "plink_2", "short_url": "https://rzp.io/i/x"}
    order, _ = await _awaiting_payment(session, cfg, client)
    client.post(f"/dst/party/pay/{order.token}/go")
    rec.clear()

    body, headers = _signed({"event": "payment_link.paid", "payload": {
        "payment_link": {"entity": {"id": "plink_2", "notes": {"party_order": order.number}}},
        "payment": {"entity": {"id": "pay_9", "amount": 945000}}}})
    answer = client.post("/dst/webhooks/razorpay", content=body, headers=headers).json()
    assert answer == {"status": "ok", "type": "payment_link.paid",
                      "party_order": order.number, "paid": True}
    assert order.is_paid and not order.test_payment and order.payment_id == "pay_9"
    assert order.amount_paid == Decimal("9450.00") and order.stage == c.CONFIRMED
    assert "Payment received" in rec.bodies()[0]
    # The team is told too.
    assert any("PAID" in s[1] for s in rec.sent if s[3] == "919000000001")

    again = client.post("/dst/webhooks/razorpay", content=body, headers=headers).json()
    assert again["paid"] is False and len(rec.bodies()) == 1          # told once


async def test_a_payment_that_is_not_the_orders_total_goes_to_a_person(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    _, answers = razorpay
    answers[("POST", "/payment_links")] = {"id": "plink_7", "short_url": "https://rzp.io/i/x"}
    order, _ = await _awaiting_payment(session, cfg, client)
    client.post(f"/dst/party/pay/{order.token}/go")
    rec.clear()
    body, headers = _signed({"event": "payment_link.paid", "payload": {
        "payment_link": {"entity": {"id": "plink_7", "notes": {"party_order": order.number}}},
        "payment": {"entity": {"id": "pay_short", "amount": 500000, "currency": "INR"}}}})
    answer = client.post("/dst/webhooks/razorpay", content=body, headers=headers).json()
    assert answer["paid"] is False and answer["check"] is True
    assert not order.is_paid and order.stage != c.CONFIRMED
    assert order.needs_executive and "₹5,000" in order.executive_reason
    assert rec.to_customer() == []                     # no "Payment received" for half of it
    alerts = [s for s in rec.sent if s[3] == "919000000001"]
    assert len(alerts) == 1 and "PAYMENT TO CHECK" in alerts[0][1]
    client.post("/dst/webhooks/razorpay", content=body, headers=headers)
    assert len([s for s in rec.sent if s[3] == "919000000001"]) == 1      # told once
    # The executive checks it and marks it paid.
    client.post(f"/dst/admin/party/order/{order.number}/paid", data={"sure": "1"})
    assert order.is_paid


async def test_the_webhook_and_the_return_page_together_confirm_once(
        session, cfg, rec, client, dishes, kitchen):
    """Each request loaded the order unpaid; the other one got there first."""
    from sqlalchemy import update

    from app.db.models import PartyOrder

    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    await session.flush()
    await session.execute(
        update(PartyOrder).where(PartyOrder.id == order.id).values(paid_at=orders.now())
        .execution_options(synchronize_session=False))
    assert order.paid_at is None                       # this request's copy is the old one
    rec.clear()
    assert await payments.mark_paid(session, order, cfg, payment_id="pay_2") is False
    assert rec.sent == [] and order.paid_at is not None and order.payment_id != "pay_2"


async def test_a_webhook_with_a_bad_signature_is_refused(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    order, _ = await _awaiting_payment(session, cfg, client)
    body, headers = _signed({"event": "payment_link.paid", "payload": {
        "payment_link": {"entity": {"id": "x", "notes": {"party_order": order.number}}}}})
    headers["X-Razorpay-Signature"] = "0" * 64
    assert client.post("/dst/webhooks/razorpay", content=body, headers=headers).status_code == 401
    assert not order.is_paid


async def test_coming_back_from_razorpay_asks_razorpay_and_confirms(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    _, answers = razorpay
    answers[("POST", "/payment_links")] = {"id": "plink_3", "short_url": "https://rzp.io/i/y"}
    order, _ = await _awaiting_payment(session, cfg, client)
    client.post(f"/dst/party/pay/{order.token}/go")

    answers[("GET", "/payment_links/plink_3")] = {"status": "created", "payments": []}
    waiting = client.get(f"/dst/party/pay/{order.token}/done")
    assert 'data-party-pay="pending"' in waiting.text and not order.is_paid

    answers[("GET", "/payment_links/plink_3")] = {
        "status": "paid", "payments": [{"payment_id": "pay_3", "status": "captured"}]}
    done = client.get(f"/dst/party/pay/{order.token}/done")
    assert 'data-party-pay="paid"' in done.text and order.is_paid
    assert order.payment_id == "pay_3"


async def test_a_link_that_lapses_unpaid_goes_to_an_executive(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    recorded, answers = razorpay
    answers[("POST", "/payment_links")] = {"id": "plink_4", "short_url": "https://rzp.io/i/z"}
    order, live = await _awaiting_payment(session, cfg, client)
    client.post(f"/dst/party/pay/{order.token}/go")
    answers[("GET", "/payment_links/plink_4")] = {"status": "created", "payments": []}

    later = orders.now() + timedelta(hours=live.payment_link_hours, minutes=5)
    assert await nudges.run(session, at=later) >= 1
    assert order.payment_status == payments.EXPIRED and not order.is_paid
    assert order.needs_executive and "expired" in order.executive_reason
    assert ("POST", "/payment_links/plink_4/cancel", None) in recorded
    assert 'data-party-pay="expired"' in client.get(f"/dst/party/pay/{order.token}").text


async def test_a_link_paid_in_its_last_minute_is_confirmed_not_expired(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    _, answers = razorpay
    answers[("POST", "/payment_links")] = {"id": "plink_5", "short_url": "https://rzp.io/i/w"}
    order, live = await _awaiting_payment(session, cfg, client)
    client.post(f"/dst/party/pay/{order.token}/go")
    answers[("GET", "/payment_links/plink_5")] = {
        "status": "paid", "payments": [{"payment_id": "pay_5", "status": "captured"}]}
    later = orders.now() + timedelta(hours=live.payment_link_hours, minutes=5)
    await nudges.run(session, at=later)
    assert order.is_paid and order.payment_status == payments.PAID


async def test_the_pay_page_before_anything_is_sent_has_nothing_to_pay(session, cfg, rec, client):
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/pay/{order.token}")
    assert 'data-party-pay="not_ready"' in page.text
    assert client.post(f"/dst/party/pay/{order.token}/test-paid").status_code == 303
    assert not order.is_paid
    assert client.get("/dst/party/pay/unknown").status_code == 404
