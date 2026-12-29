"""The read-only Gallabox connector (app/connector_gallabox.py): only a listed
person's link gets in, it only ever GETs, and a link never reaches a log."""

from __future__ import annotations

import contextlib
import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import connector_gallabox as cg
from app.core import guards, tenants
from app.core.config import settings_for
from app.core.exceptions import IntegrationError

ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
CONTACT = "a" * 24
PERSON = {"id": CONTACT, "name": "Test Person", "phone": ["15550000001"], "tags": [{"name": "vip"}],
          "source": {"type": "click", "platform": "meta", "ad": {"id": "77", "name": "Ad one"}}}
ANSWERS = {
    "/channels": [{"id": "c1", "channelType": "whatsapp", "whatsapp": {
        "whatsappDisplayName": "Shero US", "whatsappNumber": "15550000009", "webhookUrl": "https://secret.example"},
        "account": {"mobile": "private"}},
        {"id": "c2", "channelType": "whatsapp", "whatsapp": {"whatsappDisplayName": "Shero Support"}}],
    "/users": [{"id": "u1", "name": "Agent", "email": "agent@shero.test", "accounts": [{"teamIds": ["t1"]}]}],
    "/teams": {"status": "SUCCESS", "data": [{"id": "t1", "name": "Sales"}]},
    "/tags": [{"id": "g1", "name": "vip"}],
    "/broadcasts": {"data": [{"id": "b1", "name": "Diwali", "channelId": "c1", "status": "COMPLETED",
                              "contactCount": 9, "stats": {"sent": 9, "read": 4}}]},
    "/conversations": [{"contactId": CONTACT, "contact": {"name": "Test Person"}, "user": {"name": "Agent"},
                        "lastMessage": "hi"}],
    "/contacts": [PERSON],
    f"/contacts/{CONTACT}": PERSON,
    "/messages": [
        {"sender": "u1", "whatsapp": {"type": "text", "time": "2026-12-02", "status": "read",
                                      "text": {"body": "Hello back"}}},
        {"log": {"actor": {"type": "system"}, "time": "2026-12-03", "action": {
            "event": "assign", "assign": {"user": {"name": "Agent"}, "type": "user"}}}},
        {"sender": CONTACT, "whatsapp": {"type": "text", "time": "2026-12-01", "text": {"body": "Hi"},
                                         "referral": {"source_id": "77", "headline": "Order"}}},
        {"sender": CONTACT, "whatsapp": {"type": "interactive", "time": "2026-12-04", "interactive": {
            "type": "button_reply", "button_reply": {"id": "x", "title": "Order now"}}}}],
}


@pytest.fixture
def asked(monkeypatch, tmp_path):
    calls = []

    async def request(method, url, **kw):
        calls.append((method, url, kw.get("params")))
        answer = ANSWERS[url.removeprefix("/accounts/acc")]
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(cg.gallabox, "request", request)
    monkeypatch.setattr(settings_for(tenants.US), "gallabox_account_id", "acc")
    monkeypatch.setattr(cg, "TOKENS_FILE", tmp_path / "links.json")
    monkeypatch.setattr(guards.API_KEYS, "_seen", {})
    cg._asked.clear()
    return calls


@pytest.fixture
def web(asked):
    server = cg.Server()

    @contextlib.asynccontextmanager
    async def lifespan(_):
        async with server.running():
            yield
    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    def health():
        return {"ok": True}
    app.add_middleware(cg.Door, server=server)
    app.add_middleware(tenants.TenantPathMiddleware)
    with TestClient(app) as client:
        yield client


def rpc(web, token, method="tools/list", **params):
    return web.post(f"/gallabox/{token}/mcp", headers=ACCEPT,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


def call(web, token, tool, ok=True, **arguments):
    result = rpc(web, token, "tools/call", name=tool, arguments=arguments).json()["result"]
    assert bool(result.get("isError")) is not ok, result
    text = result["content"][0]["text"]
    return json.loads(text) if ok else text


def test_only_a_listed_link_gets_in_and_removing_it_ends_it_at_once(web):
    assert rpc(web, "x" * 43).status_code == 404                 # no file: nobody
    token = cg.add("anand")
    other = cg.add("second")
    assert token not in cg.TOKENS_FILE.read_text()               # only its hash is kept
    assert rpc(web, token).status_code == 200
    assert rpc(web, "x" * 43).status_code == 404
    assert web.get("/gallabox/").status_code == 404
    assert web.get("/health").json() == {"ok": True}
    assert cg.remove("anand") and rpc(web, token).status_code == 404
    assert rpc(web, other).status_code == 200
    newer = cg.add("second")                                     # a new link replaces the old
    assert rpc(web, other).status_code == 404 and rpc(web, newer).status_code == 200
    cg.TOKENS_FILE.write_text("not json")
    assert rpc(web, newer).status_code == 404


def test_guessing_links_is_stopped(web):
    for _ in range(guards.API_KEYS.limit):
        rpc(web, "x" * 43)
    assert rpc(web, "x" * 43).status_code == 429


def test_every_tool_reads_and_nothing_else(web, asked):
    token = cg.add("anand")
    tools = rpc(web, token).json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"list_channels", "list_team", "list_tags", "list_broadcasts",
                                          "list_conversations", "get_contact", "get_messages"}
    assert all(t["annotations"]["readOnlyHint"] and not t["annotations"]["destructiveHint"] for t in tools)
    for tool, args in {"list_channels": {}, "list_team": {}, "list_tags": {}, "list_broadcasts": {},
                       "list_conversations": {"channel": "Shero US"}, "get_contact": {"phone": "+1 555-000-0001"},
                       "get_messages": {"channel": "c1", "contact_id": CONTACT}}.items():
        call(web, token, tool, **args)
    assert asked and {method for method, *_ in asked} == {"GET"}


def test_answers(web, asked):
    token = cg.add("anand")
    channels = call(web, token, "list_channels")
    assert channels["channels"][0]["name"] == "Shero US" and channels["channels"][0]["number"] == "15550000009"
    assert "secret.example" not in json.dumps(channels) and "private" not in json.dumps(channels)
    assert call(web, token, "list_team")["people"][0]["teams"] == ["Sales"]
    assert call(web, token, "list_broadcasts")["broadcasts"][0]["channel"] == "Shero US"
    talks = call(web, token, "list_conversations", channel="shero us", limit=1)
    assert talks["older_ones_not_shown"] is True and talks["conversations"][0]["assigned_to"] == "Agent"
    person = call(web, token, "get_contact", phone="+1 (555) 000-0001")
    assert person["phone"] == ["15550000001"] and person["came_from"]["ad_name"] == "Ad one"   # in full
    assert asked[-1][2] == {"phone": "15550000001"}
    chat = call(web, token, "get_messages", channel="c1", phone="15550000001")["messages"]
    assert [(m.get("from"), m.get("text")) for m in chat if "event" not in m] == [
        ("customer", "Hi"), ("Agent", "Hello back"), ("customer", "Order now")]
    assert chat[0]["ad"]["source_id"] == "77" and chat[2]["assigned_to"] == "Agent"


def test_plain_words_when_it_cannot_answer(web, asked, monkeypatch):
    token = cg.add("anand")
    assert "More than one channel" in call(web, token, "list_conversations", ok=False, channel="Shero")
    assert "24-character" in call(web, token, "get_contact", ok=False, contact_id="../users")
    assert "country code" in call(web, token, "get_contact", ok=False, phone="123")
    monkeypatch.setitem(ANSWERS, "/tags", IntegrationError("gallabox", "apiKey=hidden", status_code=500))
    said = call(web, token, "list_tags", ok=False)
    assert "could not be read" in said and "hidden" not in said
    monkeypatch.setattr(cg, "CALLS_PER_MINUTE", 0)
    assert "wait a minute" in call(web, token, "list_channels", ok=False)


def test_the_access_log_never_holds_a_link():
    record = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4", "POST", "/gallabox/" + "k" * 43 + "/mcp", "1.1", 200), None)
    assert cg.HideLinks().filter(record) and "kkk" not in record.getMessage()
    assert "/gallabox/***/mcp" in record.getMessage()


def test_the_app_serves_it():
    from app import main
    assert any(m.cls is cg.Door for m in main.app.user_middleware)
    assert any(isinstance(f, cg.HideLinks) for f in logging.getLogger("uvicorn.access").filters)
