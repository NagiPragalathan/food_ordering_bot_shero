"""Meta Conversions API for Click-to-WhatsApp ads (app/services/capi.py):
which ad clicks became a lead, an order, a checkout and a purchase. The
click id is the only identity sent; nothing is recorded without one, twice,
or while a business has no Conversions API set up; and nothing here can
fail a customer's message or payment."""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.core import tenants
from app.core.config import settings_for
from app.db.models import Order, OrderStage, PaymentStatus
from app.db.models.capi import CapiEvent
from app.services import capi, payments
from tests.test_ops_api import gateway, sender  # noqa: F401 - fixtures

CLID = "ARAkLkA8rmlFeiCktEJQ-QTwRiyYHAFDLMNDBH0CD3qpjd0HR4irJ6LEkR7JwFF4XvnO2E4Nx0"
REFERRAL = {"source_type": "ad", "source_id": "120210000000001", "headline": "Home food",
            "source_url": "https://fb.me/abc", "ctwa_clid": CLID}
TOKEN = "EAAtest-token-000000000000"


@pytest.fixture
def on(monkeypatch):
    """This business has the Conversions API set up."""
    cfg = settings_for(tenants.US)
    monkeypatch.setattr(cfg, "meta_capi_waba_id", "104000000000001")
    monkeypatch.setattr(cfg, "meta_capi_token", TOKEN)
    monkeypatch.setattr(cfg, "meta_capi_dataset_id", "")
    monkeypatch.setattr(cfg, "meta_capi_test_code", "")
    capi._datasets.clear()
    yield cfg
    capi._datasets.clear()


@pytest.fixture
def meta(session, monkeypatch):
    """Meta, recorded: requests seen, answers to give."""
    seen, answers = [], {"dataset": (200, {"id": "9990001"}), "events": (200, {"events_received": 1})}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        kind = "dataset" if request.url.path.endswith("/dataset") else "events"
        status, body = answers[kind]
        return httpx.Response(status, json=body)

    real = httpx.AsyncClient

    def client(**kw):
        kw.pop("timeout", None)
        return real(transport=httpx.MockTransport(handler))

    @contextlib.asynccontextmanager
    async def scope():
        yield session

    monkeypatch.setattr(capi.httpx, "AsyncClient", client)
    monkeypatch.setattr(capi, "session_scope", scope)
    return seen, answers


async def _events(session):
    return (await session.execute(select(CapiEvent).order_by(CapiEvent.created_at))).scalars().all()


# --- the click id ------------------------------------------------------------------------
def test_the_click_id_is_read_from_an_ad_s_referral_only():
    assert capi.clid_of(REFERRAL) == CLID
    assert capi.clid_of({"source_type": "ad"}) == "" and capi.clid_of(None) == ""
    assert capi.clid_of("not a referral") == ""


def test_a_returning_customer_s_newest_click_is_kept_beside_their_first(customer):
    customer.referral_payload = dict(REFERRAL)
    assert capi.click_of(customer) == CLID
    capi.note_click(customer, {**REFERRAL, "ctwa_clid": "NEWCLICK"})
    assert capi.click_of(customer) == "NEWCLICK"
    assert customer.referral_payload["ctwa_clid"] == CLID          # the first campaign, for the CRM
    capi.note_click(customer, None)                                # a message with no ad
    assert capi.click_of(customer) == "NEWCLICK"


# --- recording ---------------------------------------------------------------------------
async def test_nothing_is_recorded_without_a_click_or_before_it_is_set_up(session, monkeypatch):
    assert not capi.enabled()
    assert not await capi.record(session, capi.PURCHASE, "purchase:X1", CLID, value="10", currency="usd")
    cfg = settings_for(tenants.US)
    monkeypatch.setattr(cfg, "meta_capi_waba_id", "104000000000001")
    monkeypatch.setattr(cfg, "meta_capi_token", TOKEN)
    assert not await capi.record(session, capi.PURCHASE, "purchase:X1", "", value="10", currency="usd")
    assert not await capi.record(session, "SomethingElse", "x:1", CLID)
    assert await _events(session) == []


async def test_an_event_is_recorded_once(session, on):
    assert await capi.record(session, capi.PURCHASE, "purchase:US-1", CLID, value=Decimal("42.50"),
                             currency="usd", order_id="US-1")
    assert not await capi.record(session, capi.PURCHASE, "purchase:US-1", CLID, value="42.50",
                                 currency="usd")                    # the webhook's retry
    row, = await _events(session)
    assert (row.name, row.value, row.currency, row.order_id, row.sent_at) == (
        "Purchase", Decimal("42.50"), "USD", "US-1", None)
    # The caller's transaction is still usable after the refused duplicate.
    assert await capi.record(session, capi.ORDER, "order:US-1", CLID)


async def test_recording_never_raises(session, on, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("the table is gone")

    monkeypatch.setattr(capi, "CapiEvent", boom)
    assert await capi.record(session, capi.PURCHASE, "purchase:US-2", CLID) is False


# --- what Meta is sent -------------------------------------------------------------------
def test_the_event_as_meta_takes_it():
    event = CapiEvent(name="Purchase", event_id="purchase:US-1", ctwa_clid=CLID,
                      event_time=datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc),
                      value=Decimal("42.50"), currency="USD", order_id="US-1", content=None)
    assert capi.payload(event, "104000000000001") == {
        "event_name": "Purchase", "event_time": 1796724000, "event_id": "purchase:US-1",
        "action_source": "business_messaging", "messaging_channel": "whatsapp",
        "user_data": {"whatsapp_business_account_id": "104000000000001", "ctwa_clid": CLID},
        "custom_data": {"value": 42.5, "currency": "USD", "order_id": "US-1"},
    }
    lead = CapiEvent(name="LeadSubmitted", event_id="lead:1", ctwa_clid=CLID,
                     event_time=datetime(2026, 12, 8, 10, 0))          # stored without a zone: UTC
    body = capi.payload(lead, "104000000000001")
    assert "custom_data" not in body and body["event_time"] == 1796724000
    # No name, phone number or message: the click id is the only identity.
    assert set(body["user_data"]) == {"whatsapp_business_account_id", "ctwa_clid"}


async def test_the_job_sends_what_is_waiting_and_keeps_meta_s_answer(session, on, meta):
    seen, _ = meta
    await capi.record(session, capi.LEAD, "lead:1", CLID)
    await capi.record(session, capi.PURCHASE, "purchase:US-1", CLID, value="42.50", currency="usd",
                      order_id="US-1")
    assert await capi.flush() == 2
    lookup, first, second = seen
    assert lookup.method == "GET" and lookup.url.path == "/v21.0/104000000000001/dataset"
    assert first.url.path == "/v21.0/9990001/events" and second.url.path == first.url.path
    sent = json.loads(second.content)
    assert sent["data"][0]["event_name"] == "Purchase" and sent["partner_agent"] == "shero-bot"
    assert "test_event_code" not in sent
    # The token: a header, never in an address or a body.
    for request in seen:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in str(request.url) and TOKEN.encode() not in request.content
    assert all(row.sent_at is not None and row.error is None for row in await _events(session))
    # Nothing left: the next pass calls nobody.
    seen.clear()
    assert await capi.flush() == 0 and seen == []


async def test_a_test_code_sends_to_test_events_only(session, on, meta, monkeypatch):
    seen, _ = meta
    monkeypatch.setattr(on, "meta_capi_test_code", "TEST12345")
    await capi.record(session, capi.LEAD, "lead:1", CLID)
    await capi.flush()
    assert json.loads(seen[-1].content)["test_event_code"] == "TEST12345"


async def test_a_refused_event_is_retried_then_given_up_with_meta_s_reason(session, on, meta):
    seen, answers = meta
    answers["events"] = (400, {"error": {"message": "Invalid parameter", "code": 100,
                                          "error_subcode": 2804003,
                                          "error_user_msg": "ctwa_clid for +1 (732) 555-0101 expired"}})
    await capi.record(session, capi.PURCHASE, "purchase:US-9", CLID, value="5", currency="usd")
    for attempt in range(1, capi.MAX_TRIES + 1):
        assert await capi.flush() == 0
        row, = await _events(session)
        await session.refresh(row)
        assert row.tries == attempt and row.gave_up is (attempt == capi.MAX_TRIES)
    assert row.error.startswith("HTTP 400 (code 100/2804003): Invalid parameter")
    assert TOKEN not in row.error
    assert "555-0101" not in row.error and "[number]" in row.error     # nothing Meta echoed
    seen.clear()
    assert await capi.flush() == 0 and seen == []                      # no more tries


@pytest.mark.parametrize("status, body", [
    (500, {"error": {"message": "Service temporarily unavailable", "code": 2}}),
    (429, {"error": {"message": "Too many calls", "code": 80004}}),
    (401, {"error": {"message": "Error validating access token: Session has expired", "code": 190}}),
    (400, {"error": {"message": "Invalid OAuth access token.", "code": 190}}),
    (502, None),                                                     # not even JSON we know
])
async def test_meta_busy_or_the_token_refused_makes_events_wait_not_give_up(session, on, meta,
                                                                            status, body):
    """Not the event's fault: nothing is counted against it, so an outage or
    an expired token loses no purchase (it goes when Meta takes it again,
    up to Meta's 7 days)."""
    seen, answers = meta
    for n in range(3):
        await capi.record(session, capi.PURCHASE, f"purchase:US-{n}", CLID, value="5", currency="usd")
    answers["events"] = (status, body)
    for _ in range(capi.MAX_TRIES + 3):
        assert await capi.flush() == 0
    rows = await _events(session)
    for row in rows:
        await session.refresh(row)
    assert all(r.tries == 0 and not r.gave_up and r.sent_at is None for r in rows)
    # One call per pass, not one per waiting event: the answer is the same for all.
    assert len([r for r in seen if r.url.path.endswith("/events")]) == capi.MAX_TRIES + 3
    # Meta is back: they all go.
    answers["events"] = (200, {"events_received": 1})
    assert await capi.flush() == 3


async def test_each_result_is_saved_at_once(session, on, meta, monkeypatch):
    """Meta took the first, then the pass broke: the first is not sent again."""
    seen, _ = meta
    await capi.record(session, capi.LEAD, "lead:1", CLID)
    await capi.record(session, capi.LEAD, "lead:2", CLID,
                      at=datetime.now(timezone.utc) + timedelta(seconds=1))
    real, calls = capi.send, []

    async def breaks_on_the_second(client, dataset, events):
        calls.append(events[0]["event_id"])
        if len(calls) == 2:
            raise AttributeError("an answer we cannot read")
        return await real(client, dataset, events)

    monkeypatch.setattr(capi, "send", breaks_on_the_second)
    assert await capi.flush() == 1
    monkeypatch.setattr(capi, "send", real)
    calls.clear()
    seen.clear()
    assert await capi.flush() == 1
    sent = [__import__("json").loads(r.content)["data"][0]["event_id"]
            for r in seen if r.url.path.endswith("/events")]
    assert sent == ["lead:2"]                                         # lead:1 was not sent again


async def test_an_event_too_old_for_meta_is_given_up_without_a_call(session, on, meta):
    seen, _ = meta
    await capi.record(session, capi.PURCHASE, "purchase:OLD", CLID, value="5", currency="usd",
                      at=datetime.now(timezone.utc) - timedelta(days=8))
    assert await capi.flush() == 0 and seen == []
    row, = await _events(session)
    await session.refresh(row)
    assert row.gave_up and "7 days" in row.error


async def test_meta_down_or_no_dataset_never_raises_and_keeps_the_events(session, on, meta, monkeypatch):
    seen, answers = meta
    await capi.record(session, capi.LEAD, "lead:1", CLID)
    answers["dataset"] = (200, {"data": []})                           # the account has none yet
    assert await capi.flush() == 0
    row, = await _events(session)
    assert row.sent_at is None and row.tries == 0
    answers["dataset"] = (200, {"data": [{"id": "9990001"}]})

    def down(**kw):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(capi.httpx, "AsyncClient", down)
    assert await capi.flush() == 0                                     # swallowed


async def test_check_connection_finds_or_makes_the_dataset(on, meta):
    seen, answers = meta
    assert await capi.check() == (True, "Connected: events go to dataset 9990001.")
    # Meta repeats a wrong token back in its message: it is never shown or kept.
    answers["dataset"] = (401, {"error": {"message": f"Malformed access token {TOKEN}", "code": 190}})
    ok, why = await capi.check()
    assert not ok and why == "HTTP 401 (code 190): Malformed access token [token]"
    answers["dataset"] = (400, {"error": {
        "message": "Error validating access token EAAGm0PX4ZCpsBAKZCxyz123ABCdef456 for app",
        "code": 190, "error_subcode": 463}})
    ok, why = await capi.check()
    assert not ok and "EAAGm0" not in why and TOKEN not in why and "(code 190/463)" in why
    assert all(r.url.path.endswith("/dataset") for r in seen)          # no event is sent by a check


async def test_check_connection_says_so_when_not_set_up():
    ok, why = await capi.check()
    assert not ok and "WhatsApp Business Account ID" in why


# --- the real hooks: SMO -----------------------------------------------------------------
async def _order(session, customer, outlet, number="SHO-261208-CP001", **extra):
    order = Order(order_number=number, customer_id=customer.id, outlet_id=outlet.id,
                  total=Decimal("42.50"), dish_total=Decimal("42.50"), currency="USD", items=[],
                  item_count=1, payment_status=PaymentStatus.LINK_SENT,
                  stage=OrderStage.PENDING_PAYMENT, stripe_session_id="cs_cp1",
                  created_at=datetime.now(timezone.utc), **extra)
    session.add(order)
    await session.flush()
    return order


async def test_a_paid_order_from_an_ad_is_a_purchase_once(session, on, customer, outlet, sender):  # noqa: F811
    customer.referral_payload = dict(REFERRAL)
    order = await _order(session, customer, outlet)
    assert await payments.handle_payment_success(session, order, customer, "pi_cp1")
    assert not await payments.handle_payment_success(session, order, customer, "pi_cp1")
    row, = await _events(session)
    assert (row.name, row.event_id, row.value, row.currency, row.order_id, row.ctwa_clid) == (
        "Purchase", "purchase:SHO-261208-CP001", Decimal("42.50"), "USD", "SHO-261208-CP001", CLID)


async def test_a_customer_who_did_not_come_from_an_ad_sends_nothing(session, on, customer, outlet, sender):  # noqa: F811
    order = await _order(session, customer, outlet)
    assert await payments.handle_payment_success(session, order, customer, "pi_cp2")
    assert await _events(session) == []


async def test_a_test_payment_is_nobody_s_purchase(session, on, customer, outlet, sender):  # noqa: F811
    customer.referral_payload = dict(REFERRAL)
    order = await _order(session, customer, outlet, number="SHO-261208-CP003")
    order.stripe_session_id = "mock_cs_test"
    assert await payments.handle_payment_success(session, order, customer)
    assert await _events(session) == []


async def test_the_first_message_from_an_ad_is_a_lead(session, on, sender):  # noqa: F811
    from app.schemas.inbound import InboundEvent, InboundKind
    from app.services.conversation import engine

    first = InboundEvent(whatsapp_number="17325550199", kind=InboundKind.TEXT, text="Hi",
                         message_id="wamid.capi1", referral=dict(REFERRAL), ad_id="120210000000001")
    await engine.handle_event(session, first)
    again = InboundEvent(whatsapp_number="17325550199", kind=InboundKind.TEXT, text="Hello?",
                         message_id="wamid.capi2", referral=dict(REFERRAL))
    await engine.handle_event(session, again)
    rows = await _events(session)
    assert [(r.name, r.ctwa_clid) for r in rows] == [("LeadSubmitted", CLID)]
    assert rows[0].event_id.startswith("lead:")


async def test_a_refused_duplicate_leaves_the_caller_s_own_changes_alone(session, on, customer, outlet):
    """record() runs inside the payment's transaction. A duplicate event is
    rolled back alone: what the caller changed just before (flushed or not)
    is still there, readable, and saved."""
    order = await _order(session, customer, outlet, number="SHO-261208-CP009")
    assert await capi.record(session, capi.PURCHASE, "purchase:SHO-261208-CP009", CLID)
    order.payment_status = PaymentStatus.PAID                 # pending, not flushed yet
    customer.name = "Asha M"
    assert not await capi.record(session, capi.PURCHASE, "purchase:SHO-261208-CP009", CLID)
    # Readable without a database round trip (nothing was expired)...
    assert order.payment_status == PaymentStatus.PAID and customer.name == "Asha M"
    assert order.order_number == "SHO-261208-CP009"
    await session.flush()
    await session.commit()
    # ...and saved.
    await session.refresh(order)
    await session.refresh(customer)
    assert order.payment_status == PaymentStatus.PAID and customer.name == "Asha M"
    assert len(await _events(session)) == 1
