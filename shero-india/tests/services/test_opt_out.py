"""STOP means stop, from every flow (services/opt_out.py, owner 2 Jan 2027)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.models import Customer, PartyOrder, SftLead, WhatsappOptOut
from app.integrations.gallabox.client import gallabox
from app.integrations.gallabox.templates import PAYMENT_LINK
from app.services import opt_out

CUSTOMER = "918925832867"
OTHER = "15550001234"
OURS_ID = "ours-channel"
OTHER_ID = "another-teams-channel"


# -- words -----------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["STOP", "stop", " Stop! ", "🛑 STOP", "Stop Messages",
                                  "Stop promotions", "UNSUBSCRIBE", "opt-out", "Opt out",
                                  "don't message me", "Stop all"])
def test_stop_words(text):
    assert opt_out.is_stop(text)


@pytest.mark.parametrize("text", ["", "hi", "stop at the gate please", "don't stop",
                                  "stopped", "bus stop", "Order Food", "no"])
def test_not_stop(text):
    assert not opt_out.is_stop(text)


@pytest.mark.parametrize("text", ["START", "start", "Unstop", "subscribe", "Start messages"])
def test_start_words(text):
    assert opt_out.is_start(text)


def test_the_key_is_the_last_ten_digits():
    assert opt_out.key("+91 89258 32867") == opt_out.key("918925832867") == "8925832867"
    assert opt_out.key("12345") == ""


# -- the send-time block -----------------------------------------------------------------
@pytest.fixture
def posted(monkeypatch):
    """What reached Gallabox's send API."""
    sent: list[dict] = []

    async def post(url, json=None, **_):
        sent.append(json)
        return {"id": "m"}

    monkeypatch.setattr(gallabox, "post", post)
    return sent


async def test_nothing_is_sent_to_a_number_that_said_stop(session, posted):
    await opt_out.record_stop(session, CUSTOMER, word="stop")
    with pytest.raises(opt_out.OptedOut) as raised:
        await gallabox.send_text("+" + CUSTOMER, "Your order is on its way")
    assert not raised.value.is_retryable
    values = ("Asha", "SMO-1", "20.00", "7-8 PM")
    with pytest.raises(opt_out.OptedOut):                     # no text fallback either
        await gallabox.send_template(CUSTOMER, PAYMENT_LINK, *values, button_value="tok")
    with pytest.raises(opt_out.OptedOut):                     # the nudges' send
        await gallabox.send_template_only(CUSTOMER, PAYMENT_LINK, *values, button_value="tok")
    assert posted == []


async def test_everyone_else_still_gets_messages(session, posted):
    await opt_out.record_stop(session, CUSTOMER, word="stop")
    await gallabox.send_text(OTHER, "Hello")
    assert len(posted) == 1 and posted[0]["recipient"]["phone"] == OTHER


async def test_start_lets_messages_through_again(session, posted):
    await opt_out.record_stop(session, CUSTOMER, word="stop")
    assert await opt_out.record_start(session, CUSTOMER) is True
    await gallabox.send_text(CUSTOMER, "Welcome back")
    assert len(posted) == 1


async def test_stop_sets_every_flows_own_flag_and_is_saved(session):
    now = datetime.now(timezone.utc)
    session.add_all([
        Customer(whatsapp_number=CUSTOMER),
        PartyOrder(number="PO-STOP-1", token="stop-token-1", whatsapp_number=CUSTOMER,
                   last_activity_at=now),
        SftLead(whatsapp_number=CUSTOMER, name="Asha", source="Meta Ad", pay_token="stop-pay-1"),
        Customer(whatsapp_number=OTHER),
    ])
    await session.flush()

    assert await opt_out.record_stop(session, "+" + CUSTOMER, word="Stop Messages") is True
    assert await opt_out.record_stop(session, CUSTOMER, word="stop") is False   # already

    customers = {c.whatsapp_number: c for c in (await session.execute(select(Customer))).scalars()}
    assert customers[CUSTOMER].nudges_opted_out_at is not None
    assert customers[OTHER].nudges_opted_out_at is None
    assert (await session.execute(select(PartyOrder.opted_out))).scalar_one() is True
    assert (await session.execute(select(SftLead.opted_out))).scalar_one() is True
    row = (await session.execute(select(WhatsappOptOut))).scalar_one()
    assert (row.phone_key, row.word) == ("8925832867", "stop messages")

    await opt_out.record_start(session, CUSTOMER)
    assert (await session.execute(select(WhatsappOptOut))).first() is None
    assert customers[CUSTOMER].nudges_opted_out_at is None


# -- the webhook ---------------------------------------------------------------------------
def _body(text: str, channel_id: str = OURS_ID, number: str = CUSTOMER, n: int = 1) -> dict:
    return {"accountId": "acc", "channelType": "whatsapp", "id": f"m{n}", "channelId": channel_id,
            "contact": {"name": "Asha"},
            "whatsapp": {"from": number, "type": "text", "text": {"body": text}}}


@pytest.fixture
def webhook(session, monkeypatch, posted):
    from app.api.routes import webhooks_gallabox

    monkeypatch.setattr(settings, "gallabox_channel_id", OURS_ID)
    handled: list = []

    async def spy(session, event, **_):
        handled.append(event.text)
        return True

    monkeypatch.setattr(webhooks_gallabox, "handle_event", spy)
    monkeypatch.setattr(webhooks_gallabox, "verify_gallabox_token", lambda t: True)
    counter = iter(range(1, 100))

    async def call(text: str, channel_id: str = OURS_ID) -> dict:
        class FakeRequest:
            headers: dict = {}

            async def json(self):
                return _body(text, channel_id, n=next(counter))

        return await webhooks_gallabox.gallabox_webhook(
            FakeRequest(), session=session, authorization="t",
            x_gallabox_token=None, x_webhook_secret=None, token=None)

    call.handled = handled
    call.posted = posted
    return call


def _texts(posted: list[dict]) -> list[str]:
    return [p["whatsapp"]["text"]["body"] for p in posted]


async def test_stop_on_our_number_is_answered_once_and_goes_to_no_flow(webhook):
    assert await webhook("STOP") == {"status": "ok", "reason": "opted out"}
    assert await webhook("Stop") == {"status": "ok", "reason": "opted out"}   # Gallabox resend
    assert _texts(webhook.posted) == [opt_out.STOP_REPLY]
    assert webhook.handled == []
    assert await opt_out.blocked(CUSTOMER)


async def test_an_opted_out_number_reaches_no_bot_until_start(webhook):
    await webhook("Stop Messages")
    assert await webhook("hi") == {"status": "ignored", "reason": "opted out"}
    assert await webhook("Order Food") == {"status": "ignored", "reason": "opted out"}
    assert webhook.handled == []

    assert await webhook("START") == {"status": "ok", "reason": "opted back in"}
    assert _texts(webhook.posted) == [opt_out.STOP_REPLY, opt_out.START_REPLY]
    result = await webhook("hi")
    assert result["status"] == "ok" and webhook.handled == ["hi"]


async def test_start_from_someone_never_opted_out_is_an_ordinary_message(webhook):
    await webhook("start")
    assert webhook.handled == ["start"] and webhook.posted == []


async def test_stop_on_another_teams_number_is_not_ours(webhook):
    assert await webhook("STOP", channel_id=OTHER_ID) == {"status": "ignored",
                                                         "reason": "another channel"}
    assert webhook.posted == [] and not await opt_out.blocked(CUSTOMER)


# -- who said STOP before this existed (services/opt_out_backfill.py) ----------------------
async def test_past_stops_are_found_and_marketing_off_is_not(session):
    from app.db.models import InboundMessage, NudgeSend, SftEvent
    from app.services.opt_out_backfill import past_stops

    now = datetime.now(timezone.utc)
    typed, tapped, sft, marketing_off, chatty = ("911111111111", "912222222222", "15553333333",
                                                 "914444444444", "915555555555")
    session.add_all([
        InboundMessage(provider_message_id="p1", whatsapp_number=typed,
                       payload=_body("Stop", number=typed)),
        InboundMessage(provider_message_id="p2", whatsapp_number=chatty,
                       payload=_body("hi, when does the bus stop?", number=chatty)),
        Customer(whatsapp_number=marketing_off, nudges_opted_out_at=now),
    ])
    customer = Customer(whatsapp_number=tapped)
    lead = SftLead(whatsapp_number=sft, name="Ravi", source="Meta Ad", pay_token="stop-pay-2")
    session.add_all([customer, lead])
    await session.flush()
    session.add_all([
        NudgeSend(customer_id=customer.id, kind="stage", template="smo_nudge", status="sent",
                  sent_at=now, reply="STOP"),
        SftEvent(lead_id=lead.id, at=now, kind="stage", detail="New → Lost: asked to stop"),
    ])
    await session.flush()

    found = await past_stops(session)
    assert set(found) == {opt_out.key(typed), opt_out.key(tapped), opt_out.key(sft)}
