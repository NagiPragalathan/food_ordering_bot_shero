"""Meta Conversions API for Party Orders (app/services/capi.py, hooked in
app/party): a party lead that came from a Click-to-WhatsApp ad is a lead,
an order, a checkout and a purchase for Meta, on SMO India's ad account."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core import tenants
from app.core.config import settings_for
from app.db.models.capi import CapiEvent
from app.party import flow, orders, payments
from app.schemas.inbound import InboundEvent, InboundKind
from app.services import capi
from tests.party.conftest import NUMBER, say, to_link
from tests.party.test_payments import _awaiting_payment, razorpay  # noqa: F401 - fixture
from tests.party.test_web import _planned

CLID = "ARAkLkA8rmlFeiCktEJQ-QTwRiyYHAFDLMNDBH0CD3qpjd0HR4irJ6LEkR7JwFF4XvnO2E4Nx0"
REFERRAL = {"source_type": "ad", "source_id": "120210000000009", "ctwa_clid": CLID}


@pytest.fixture
def on(monkeypatch):
    cfg = settings_for(tenants.DST)
    monkeypatch.setattr(cfg, "meta_capi_waba_id", "104000000000009")
    monkeypatch.setattr(cfg, "meta_capi_token", "EAAtest-token-000000000000")
    return cfg


async def _events(session):
    return (await session.execute(select(CapiEvent).order_by(CapiEvent.created_at))).scalars().all()


async def _from_ad(session, cfg):
    first = InboundEvent(whatsapp_number=NUMBER, kind=InboundKind.TEXT, text="Party Order",
                         contact_name="priya r", message_id="p-capi-1", referral=dict(REFERRAL))
    await flow.handle(session, first, cfg, await orders.current(session, NUMBER))
    return await orders.current(session, NUMBER)


async def test_a_party_lead_from_an_ad_is_a_lead_once(session, cfg, rec, on):
    order = await _from_ad(session, cfg)
    assert order.ctwa_clid == CLID
    await say(session, cfg, button="party:start", title="Start Party Order")     # no ad on this one
    rows = await _events(session)
    assert [(r.name, r.event_id, r.ctwa_clid, r.content) for r in rows] == [
        ("LeadSubmitted", f"party-lead:{order.number}", CLID, "Party order")]
    assert (await orders.current(session, NUMBER)).ctwa_clid == CLID            # kept


async def test_a_paid_party_order_from_an_ad_is_a_purchase_with_its_amount(session, cfg, rec, on):
    order = await _from_ad(session, cfg)
    order.total = Decimal("12500.00")
    assert await payments.mark_paid(session, order, cfg, payment_id="pay_capi_1",
                                    amount=Decimal("12500.00"))
    assert await payments.mark_paid(session, order, cfg, payment_id="pay_capi_1") is False
    purchase = [r for r in await _events(session) if r.name == "Purchase"]
    assert [(r.event_id, r.value, r.currency, r.order_id) for r in purchase] == [
        (f"party-purchase:{order.number}", Decimal("12500.00"), "INR", order.number)]


async def test_a_test_payment_or_a_lead_without_an_ad_sends_nothing(session, cfg, rec, on):
    order = await _from_ad(session, cfg)
    assert await payments.mark_paid(session, order, cfg, test=True)
    assert [r.name for r in await _events(session)] == ["LeadSubmitted"]        # no purchase


async def test_a_party_order_that_did_not_come_from_an_ad(session, cfg, rec, on):
    order = await to_link(session, cfg)
    assert order.ctwa_clid is None
    assert await payments.mark_paid(session, order, cfg, payment_id="pay_capi_2")
    assert await _events(session) == []


async def test_placing_the_order_then_opening_the_payment_from_an_ad(
        session, cfg, rec, on, client, dishes, kitchen, razorpay_keys, razorpay):
    """Confirming the order on the page is OrderCreated; pressing Pay opens
    Razorpay's checkout, which is InitiateCheckout, once per order."""
    _recorded, answers = razorpay
    answers[("POST", "/payment_links")] = {"id": "plink_capi", "short_url": "https://rzp.io/i/capi"}
    order, _ = await _awaiting_payment(session, cfg, client)
    order.ctwa_clid = CLID                       # (the page's own steps carry no ad)
    await session.flush()
    # Placed before the click id was known here: nothing yet. Place it as an ad lead does.
    assert await capi.record(session, capi.ORDER, f"party-order:{order.number}", order.ctwa_clid,
                             value=order.total, currency=order.currency, order_id=order.number)
    went = client.post(f"/dst/party/pay/{order.token}/go")
    assert went.status_code == 303 and went.headers["location"] == "https://rzp.io/i/capi"
    client.post(f"/dst/party/pay/{order.token}/go")                     # pressed again
    rows = await _events(session)
    checkout = [r for r in rows if r.name == "InitiateCheckout"]
    assert [(r.event_id, r.ctwa_clid, r.currency, r.value) for r in checkout] == [
        (f"party-checkout:{order.number}", CLID, "INR", order.total)]


async def test_confirming_the_order_on_the_page_is_order_created(session, cfg, rec, on, client,
                                                                 dishes, kitchen):
    order = await _planned(session, cfg, client)
    order.ctwa_clid = CLID
    await session.flush()
    answer = client.post(f"/dst/party/{order.token}/confirm", json={}).json()
    assert answer["ok"], answer
    created = [r for r in await _events(session) if r.name == "OrderCreated"]
    assert [(r.event_id, r.currency, r.ctwa_clid) for r in created] == [
        (f"party-order:{order.number}", "INR", CLID)]
    assert created[0].value == order.total


async def _click_through_the_webhook(session, monkeypatch):
    """An ad click the bot leaves to Gallabox's own bot (no keyword)."""
    from app.api.routes import webhooks_gallabox
    from app.services import allowlist, reply_triggers

    async def decide(session, event):
        return reply_triggers.Decision(False, "test")

    monkeypatch.setattr(reply_triggers, "decide", decide)
    monkeypatch.setattr(allowlist, "permits", lambda number: True)
    monkeypatch.setattr(webhooks_gallabox, "verify_gallabox_token", lambda t: True)
    body = {"id": "p-capi-click", "contact": {"name": "priya r"}, "whatsapp": {
        "from": NUMBER, "type": "text", "text": {"body": "Hi"}, "referral": dict(REFERRAL)}}

    class FakeRequest:
        headers: dict = {}

        async def json(self):
            return body

    return await webhooks_gallabox.gallabox_webhook(
        FakeRequest(), session=session, authorization="t", x_gallabox_token=None,
        x_webhook_secret=None, token=None)


async def test_an_ad_click_answered_by_gallabox_s_bot_still_makes_the_party_lead_the_ad_s(
        session, cfg, rec, on, monkeypatch):
    """The click went to Gallabox's own bot (kept by the webhook); the later
    "Party Order" tap on that bot's menu carries no ad."""
    result = await _click_through_the_webhook(session, monkeypatch)
    assert result["status"] == "ignored"                     # left to Gallabox's bot
    tap = InboundEvent(whatsapp_number=NUMBER, kind=InboundKind.TEXT, text="Party Order",
                       contact_name="priya r", message_id="p-capi-tap")
    await flow.handle(session, tap, cfg, await orders.current(session, NUMBER))
    order = await orders.current(session, NUMBER)
    assert order.ctwa_clid == CLID
    assert [(r.name, r.event_id) for r in await _events(session)] == [
        ("LeadSubmitted", f"party-lead:{order.number}")]


async def test_a_party_tap_without_a_kept_click_is_no_ad_lead(session, cfg, rec, on):
    tap = InboundEvent(whatsapp_number=NUMBER, kind=InboundKind.TEXT, text="Party Order",
                       contact_name="priya r", message_id="p-capi-tap2")
    await flow.handle(session, tap, cfg, await orders.current(session, NUMBER))
    assert (await orders.current(session, NUMBER)).ctwa_clid is None
    assert await _events(session) == []


async def test_nothing_is_recorded_before_it_is_set_up(session, cfg, rec):
    order = await _from_ad(session, cfg)
    assert order.ctwa_clid == CLID                       # the click is still kept
    assert not capi.enabled() and await _events(session) == []
