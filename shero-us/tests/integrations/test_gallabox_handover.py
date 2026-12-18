"""'Talk to us' assigns the chat in Gallabox (owner, 18 Dec 2026: "assign to
agent not working"): the customer's open conversation is found by phone and
POSTed to /accounts/{acc}/conversations/{id}/assign for the agent (by email)
or team (by name) set in Settings; anything going wrong is logged, never
raised."""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.integrations.gallabox.client import GallaboxClient

ACC, CHAN = "acc000000000000000000001", "chan00000000000000000001"
USERS = [{"id": "u-anand", "email": "Anand@Shero.test", "name": "Anand"},
         {"id": "u-other", "email": "other@shero.test", "name": "Other"}]
TEAMS = {"status": "success", "data": [{"id": "t-us", "name": "SMO US Support", "channelIds": [CHAN]}]}
CONVERSATIONS = [
    {"id": "c-someone-else", "contact": {"formattedPhone": ["+1 410 555 0100"]}},
    {"id": "c-customer", "contact": {"formattedPhone": ["+1 (301) 555-0142"]}},
]


@pytest.fixture
def gallabox(monkeypatch):
    monkeypatch.setattr(settings, "gallabox_account_id", ACC)
    monkeypatch.setattr(settings, "gallabox_channel_id", CHAN)
    client = GallaboxClient()
    calls = []

    async def get(url, **kw):
        calls.append(("GET", url, kw.get("params")))
        if url.endswith("/users"):
            return USERS
        if url.endswith("/teams"):
            return TEAMS
        if url.endswith("/conversations"):
            return CONVERSATIONS
        raise AssertionError(url)

    async def post(url, **kw):
        calls.append(("POST", url, kw.get("json")))
        return {"ok": True}

    monkeypatch.setattr(client, "get", get)
    monkeypatch.setattr(client, "post", post)
    client.calls = calls
    return client


async def test_talk_to_us_assigns_the_chat_to_the_agent(gallabox, monkeypatch):
    monkeypatch.setattr(settings, "gallabox_handover_to", "anand@shero.test")
    await gallabox.handover_to_agent("13015550142", note="Requested at step MAIN_MENU")
    post = [c for c in gallabox.calls if c[0] == "POST"]
    assert post == [("POST", f"/accounts/{ACC}/conversations/c-customer/assign", {"userId": "u-anand"})]
    listed = next(c for c in gallabox.calls if c[1].endswith("/conversations"))
    assert listed[2] == {"channelId": CHAN, "status": "OPEN", "limit": 100}


async def test_or_to_a_team_by_name(gallabox, monkeypatch):
    monkeypatch.setattr(settings, "gallabox_handover_to", "smo us support")
    await gallabox.handover_to_agent("+1 301 555 0142")
    assert gallabox.calls[-1] == ("POST", f"/accounts/{ACC}/conversations/c-customer/assign", {"teamId": "t-us"})


@pytest.mark.parametrize("target, phone", [("", "13015550142"), ("nobody@shero.test", "13015550142"),
                                           ("anand@shero.test", "13019999999")])
async def test_nothing_is_assigned_without_an_agent_or_a_conversation(gallabox, monkeypatch, target, phone):
    monkeypatch.setattr(settings, "gallabox_handover_to", target)
    assert await gallabox.handover_to_agent(phone) == {}
    assert not [c for c in gallabox.calls if c[0] == "POST"]


async def test_a_gallabox_failure_never_breaks_the_chat(gallabox, monkeypatch):
    monkeypatch.setattr(settings, "gallabox_handover_to", "anand@shero.test")

    async def broken(url, **kw):
        raise RuntimeError("Gallabox is down")
    monkeypatch.setattr(gallabox, "post", broken)
    assert await gallabox.handover_to_agent("13015550142") == {}


def _chats(*rows):
    return [{"id": cid, "assigneeType": kind, "assigneeId": who, "contact": {"formattedPhone": [phone]}}
            for cid, phone, kind, who in rows]


async def test_a_new_lead_goes_to_the_lead_agent(gallabox, monkeypatch):
    """Owner, 18 Dec 2026: SMO US leads sat in Unassigned from 17 Dec; each
    goes to SHF - US now."""
    monkeypatch.setattr(settings, "gallabox_lead_agents", "anand@shero.test")
    chats = _chats(("c-new", "+1 301 555 0142", None, None), ("c-taken", "+1 410 555 0100", "user", "u-other"))

    async def get(url, **kw):
        gallabox.calls.append(("GET", url, kw.get("params")))
        return USERS if url.endswith("/users") else chats
    monkeypatch.setattr(gallabox, "get", get)
    assert await gallabox.assign_lead("13015550142") == "anand@shero.test"
    assert gallabox.calls[-1] == ("POST", f"/accounts/{ACC}/conversations/c-new/assign", {"userId": "u-anand"})
    # Someone already on it, or a Gallabox bot: left alone.
    gallabox.calls.clear()
    assert await gallabox.assign_lead("14105550100") is None
    assert not [c for c in gallabox.calls if c[0] == "POST"]


async def test_several_lead_agents_share_them_out(gallabox, monkeypatch):
    monkeypatch.setattr(settings, "gallabox_lead_agents", "anand@shero.test, other@shero.test")
    users = [{**u, "accounts": [{"availability": "Available"}]} for u in USERS]
    chats = _chats(("c-new", "+1 301 555 0142", None, None), ("c1", "1", "user", "u-anand"), ("c2", "2", "user", "u-anand"))

    async def get(url, **kw):
        return users if url.endswith("/users") else chats
    monkeypatch.setattr(gallabox, "get", get)
    assert await gallabox.assign_lead("13015550142") == "other@shero.test"      # fewer open chats


async def test_no_lead_agents_means_nothing_is_called(gallabox, monkeypatch):
    monkeypatch.setattr(settings, "gallabox_lead_agents", "")
    assert await gallabox.assign_lead("13015550142") is None and gallabox.calls == []


async def test_the_webhook_hands_each_customer_to_the_assigner_once(monkeypatch):
    from app.api.routes import webhooks_gallabox as hook
    from app.core import tenants
    started = []

    class Loop:
        def create_task(self, coro):
            started.append(coro)
            coro.close()
    monkeypatch.setattr("asyncio.get_running_loop", lambda: Loop())
    monkeypatch.setattr(settings, "gallabox_lead_agents", "anand@shero.test")
    hook._lead_checked.clear()
    hook._assign_lead_later(tenants.US, "13015550142")
    hook._assign_lead_later(tenants.US, "13015550142")      # within 30 minutes: not again
    hook._assign_lead_later(None, "13015550199")            # another team's number: never
    assert len(started) == 1


async def test_the_chat_is_found_through_the_contact_when_the_list_has_no_phone(gallabox, monkeypatch):
    """Live, 18 Dec 2026: Gallabox's conversation list leaves formattedPhone
    empty; the contact is looked up by phone and its chat matched by contactId."""
    monkeypatch.setattr(settings, "gallabox_lead_agents", "anand@shero.test")
    chats = [{"id": "c-1", "contactId": "k-other", "assigneeType": None, "contact": {"formattedPhone": []}},
             {"id": "c-2", "contactId": "k-customer", "assigneeType": None, "contact": {"formattedPhone": []}}]

    async def get(url, **kw):
        gallabox.calls.append(("GET", url, kw.get("params")))
        if url.endswith("/users"):
            return USERS
        if url.endswith("/contacts"):
            return [{"id": "k-customer"}] if kw["params"] == {"phone": "13015550142"} else []
        return chats
    monkeypatch.setattr(gallabox, "get", get)
    assert await gallabox.assign_lead("+1 301 555 0142") == "anand@shero.test"
    assert gallabox.calls[-1] == ("POST", f"/accounts/{ACC}/conversations/c-2/assign", {"userId": "u-anand"})
