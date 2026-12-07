"""The read-only MCP connector at /mcp (app/connector.py): only a listed
token gets in, every tool is read-only, and each answers what the business's
own integration API answers."""

from __future__ import annotations

import contextlib
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import connector
from app.api.routes import integration, integration_crm
from app.core import tenants
from app.core.config import settings_for
from app.db.session import get_session

TOKEN = "ana:" + "a1" * 16
GOOD = {"Authorization": "Bearer " + "a1" * 16}
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def mcp(session, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.US), "integration_api_key", "shk_us_key")
    monkeypatch.setattr(settings_for(tenants.DST), "integration_api_key", "shk_dst_key")
    monkeypatch.setattr(settings_for(tenants.US), "mcp_tokens", TOKEN)
    api = FastAPI()
    api.include_router(integration.router)
    api.include_router(integration_crm.router)
    api.add_middleware(tenants.TenantPathMiddleware)
    api.dependency_overrides[get_session] = lambda: session
    monkeypatch.setattr(connector, "target_app", api)

    server = connector.Server()

    @contextlib.asynccontextmanager
    async def lifespan(_):
        async with server.running():
            yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    def health():
        return {"ok": True}

    app.add_middleware(connector.Connector, server=server)
    app.add_middleware(tenants.TenantPathMiddleware)
    with TestClient(app) as client:
        yield client


def rpc(client, method, params=None, headers=GOOD):
    answer = client.post("/mcp", headers={**ACCEPT, **headers},
                         json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    return answer


def call(client, tool, **arguments):
    answer = rpc(client, "tools/call", {"name": tool, "arguments": arguments})
    assert answer.status_code == 200, answer.text
    result = answer.json()["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def test_only_a_listed_token_gets_in(mcp, monkeypatch):
    assert rpc(mcp, "tools/list", headers={}).status_code == 401
    wrong = rpc(mcp, "tools/list", headers={"Authorization": "Bearer " + "b2" * 16})
    assert wrong.status_code == 401 and "bearer" in wrong.headers["www-authenticate"].lower()
    # The 401 says where to sign in (the Claude app follows it).
    assert "/.well-known/oauth-protected-resource" in wrong.headers["www-authenticate"]
    assert rpc(mcp, "tools/list").status_code == 200
    # Too short a token in MCP_TOKENS is ignored: only OAuth sign-in is left.
    monkeypatch.setattr(settings_for(tenants.US), "mcp_tokens", "ana:short")
    assert rpc(mcp, "tools/list").status_code == 401
    # Everything else passes straight through.
    assert mcp.get("/health").json() == {"ok": True}


def test_it_starts_like_any_mcp_server(mcp):
    hello = rpc(mcp, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "1"}})
    assert hello.status_code == 200
    assert hello.json()["result"]["serverInfo"]["name"] == "Shero"
    assert rpc(mcp, "tools/list").status_code == 200
    assert mcp.post("/mcp/", headers={**ACCEPT, **GOOD},
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).status_code == 200


def test_every_tool_is_read_only(mcp):
    tools = rpc(mcp, "tools/list").json()["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"list_orders", "get_order", "get_menu", "list_customers", "nudge_sends",
            "payout_summary"} <= names
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True, tool["name"]
        assert tool["annotations"]["destructiveHint"] is False, tool["name"]
    assert not any(word in name for name in names
                   for word in ("cancel", "refund", "mark", "update", "delete", "send_"))


async def test_tools_answer_what_the_api_answers(mcp, menu):
    india = call(mcp, "get_menu", business="smo_india", limit=2)
    assert len(india["data"]) == 2 and "ppp" in india["data"][0]
    us = call(mcp, "get_menu", business="smo_us")
    assert us["data"] and "ppp" not in us["data"][0]
    assert call(mcp, "list_orders", business="smo_india")["data"] == []
    assert "data" in call(mcp, "list_customers")
    missing = call(mcp, "get_order", business="smo_us", order_number="NOPE / 1")
    assert missing["status"] == 404


def test_a_business_without_a_key_says_so(mcp, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.DST), "integration_api_key", "")
    answer = call(mcp, "nudge_rules")
    assert "no integration key" in answer["error"]


def test_wrong_tokens_are_limited(mcp):
    for _ in range(20):
        rpc(mcp, "tools/list", headers={"Authorization": "Bearer nope"})
    assert rpc(mcp, "tools/list", headers={"Authorization": "Bearer nope"}).status_code == 429


def test_not_under_the_india_prefix(mcp):
    assert rpc(mcp, "tools/list").status_code == 200
    answer = mcp.post("/dst/mcp", headers={**ACCEPT, **GOOD}, json={})
    assert answer.status_code == 404


def test_only_the_sdk_s_harmless_stream_close_is_kept_out_of_the_log():
    import logging
    import sys

    import anyio

    quiet = connector._QuietRouter()

    def record(message, exc):
        try:
            raise exc
        except Exception:
            info = sys.exc_info()
        return logging.LogRecord("mcp.server.streamable_http", logging.ERROR, __file__, 1,
                                 message, None, info)

    assert not quiet.filter(record("Error in message router", anyio.ClosedResourceError()))
    assert quiet.filter(record("Error in message router", RuntimeError("real")))
    assert quiet.filter(record("Something else", anyio.ClosedResourceError()))


def test_a_refused_request_is_logged_with_the_sdk_s_reason(mcp, monkeypatch):
    seen = []
    monkeypatch.setattr(connector.log, "warning", lambda event, **kw: seen.append((event, kw)))
    answer = mcp.post("/mcp", headers={**ACCEPT, **GOOD, "mcp-protocol-version": "1999-01-01"},
                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert answer.status_code == 400
    event, said = seen[-1]
    assert event == "mcp_request_refused" and said["protocol"] == "1999-01-01"
    assert "Unsupported protocol version" in said["reason"]
