""""Talk to Us" assigns the customer's own Gallabox chat, by its id, to the
business's handover person (integrations/gallabox/client.py)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.core import tenants
from app.core.config import settings_for
from app.integrations.gallabox import client as gb
from app.schemas.inbound import parse_inbound

CUSTOMER = "14435550101"


@pytest.fixture
def calls(monkeypatch):
    us = settings_for(tenants.US)
    monkeypatch.setattr(us, "gallabox_account_id", "acct1")
    monkeypatch.setattr(us, "gallabox_handover_user_id", "user7")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"id": "conv9", "assigneeId": "user7", "assigneeType": "user"})

    client = gb.GallaboxClient()
    client._client = httpx.AsyncClient(base_url="https://gallabox.test/devapi",
                                       transport=httpx.MockTransport(handler))
    return client, seen


async def test_talk_to_us_assigns_this_chat_by_its_id(calls):
    client, seen = calls
    gb.remember_conversation("+1 443-555-0101", "conv9")
    result = await client.handover_to_agent(CUSTOMER, note="Requested at step menu")
    assert seen == [("POST", "/devapi/accounts/acct1/conversations/conv9/assign", {"userId": "user7"})]
    assert result["assigneeId"] == "user7"
    # Never Gallabox's "by phone" routes: one changed another customer's chat.
    assert not any("/phone/" in path for _, path, _ in seen)


async def test_another_customers_chat_is_never_touched(calls):
    client, seen = calls
    gb.remember_conversation("14435550202", "conv-of-someone-else")
    assert await client.handover_to_agent(CUSTOMER) == {}
    assert seen == []


async def test_without_a_handover_person_nothing_is_changed(calls, monkeypatch):
    client, seen = calls
    monkeypatch.setattr(settings_for(tenants.US), "gallabox_handover_user_id", "")
    gb.remember_conversation(CUSTOMER, "conv9")
    assert await client.handover_to_agent(CUSTOMER) == {}
    assert seen == []


async def test_dst_india_uses_its_own_handover_person(calls, monkeypatch):
    client, seen = calls
    dst = settings_for(tenants.DST)
    monkeypatch.setattr(dst, "gallabox_account_id", "acct1")
    monkeypatch.setattr(dst, "gallabox_handover_user_id", "user-india")
    with tenants.use(tenants.DST):
        await client.handover_to_agent(CUSTOMER, conversation_id="conv5")
    assert seen == [("POST", "/devapi/accounts/acct1/conversations/conv5/assign", {"userId": "user-india"})]


def test_the_webhook_carries_the_chat_id():
    event = parse_inbound({"conversationId": "conv9", "channelId": "ch1",
                           "whatsapp": {"from": CUSTOMER, "type": "text", "text": {"body": "hi"}}})
    assert event.conversation_id == "conv9" and event.whatsapp_number == CUSTOMER
