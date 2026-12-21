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
from tests.admin.test_dashboard_range import admin  # noqa: F401  (signed-in client)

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
    # The SDK's own words (they changed with SDK 2), as it answered them.
    assert said["reason"] and said["reason"][:40] in answer.text


def test_the_claude_app_s_current_protocol_is_spoken(mcp):
    """17 Dec 2026: SDK 1.12 answered protocol 2026-07-28 with a 400 and the
    Claude app fell back to an older one. SDK 2 speaks it."""
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"}}
    answer = mcp.post("/mcp", headers={**ACCEPT, **GOOD, "mcp-protocol-version": "2026-07-28",
                                       "mcp-method": "tools/list"},
                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                            "params": {"_meta": meta}})
    assert answer.status_code == 200, answer.text
    names = {t["name"] for t in answer.json()["result"]["tools"]}
    assert {"daily_report", "party_orders", "us_orders"} <= names


# --- SMO US's customers, nudges, offers and payouts: the connector's, not its API key's ----
def test_the_us_key_alone_still_gets_orders_and_menu_only(mcp):
    """Shero USA holds SMO US's key: it was given orders and the menu."""
    api = TestClient(connector.target_app)
    key = {"X-Api-Key": "shk_us_key"}
    assert api.get("/api/v1/menu", headers=key).status_code == 200
    for path in ("/api/v1/customers", "/api/v1/nudges/rules", "/api/v1/offers",
                 "/api/v1/payouts/split"):
        assert api.get(path, headers=key).status_code == 404, path
        # Saying "I am the connector" without this process's own pass changes nothing.
        for guess in ("", "1", "true", "0" * 48):
            assert api.get(path, headers={**key, "X-Shero-Connector": guess}).status_code == 404
    # ...and the pass is no way round the key.
    from app.api.routes import integration
    assert api.get("/api/v1/customers", headers={
        "X-Api-Key": "wrong", "X-Shero-Connector": integration.CONNECTOR_PASS}).status_code == 401


async def test_the_connector_reads_them_for_smo_us_too(mcp, session, customer):
    us = call(mcp, "list_customers", business="smo_us")
    assert "data" in us and "error" not in us
    assert call(mcp, "list_customers")["total"] == us["total"]            # one test database
    for tool in ("nudge_rules", "nudge_templates", "list_offers", "payout_split", "payout_summary",
                 "nudge_sends", "payout_orders"):
        got = call(mcp, tool, business="smo_us")
        assert "error" not in got, (tool, got)
    one = call(mcp, "get_customer", ref=str(customer.id), business="smo_us")
    assert "error" not in one and one["data"]["id"] == str(customer.id)
    for tool in ("customer_stage_history", "customer_messages", "customer_retarget_state"):
        assert "error" not in call(mcp, tool, ref=str(customer.id), business="smo_us"), tool


def test_every_business_tool_names_its_business(mcp):
    tools = {t["name"]: t for t in rpc(mcp, "tools/list").json()["result"]["tools"]}
    for name, tool in tools.items():
        if name.startswith(("sft_", "kob_", "website_", "us_")):  # one business each
            continue
        assert "business" in tool["inputSchema"]["properties"], name


def test_each_call_is_logged_by_tool_name_never_by_what_was_asked(mcp, monkeypatch):
    seen = []
    monkeypatch.setattr(connector.log, "info", lambda event, **kw: seen.append((event, kw)))
    call(mcp, "list_orders", business="smo_us", phone="17325550142")
    call(mcp, "nudge_rules")
    rpc(mcp, "tools/list")
    calls = [kw for event, kw in seen if event == "mcp_call"]
    assert calls == [
        {"caller": "ana", "method": "tools/call", "tool": "list_orders", "business": "smo_us"},
        {"caller": "ana", "method": "tools/call", "tool": "nudge_rules"},
        {"caller": "ana", "method": "tools/list"}]
    assert "17325550142" not in str(seen)
    assert connector._what(b"not json") == {"method": "?"} and connector._what(b"[1]") == {"method": "?"}


async def test_the_bot_s_own_errors_are_read_through_the_connector_only(mcp, session, monkeypatch):
    import contextlib

    from app.core import alerts
    from app.services import notify

    @contextlib.asynccontextmanager
    async def scope():
        yield session

    monkeypatch.setattr(notify, "session_scope", scope)
    alerts.QUEUE.clear()
    alerts.QUEUE.append(alerts.entry("handover_failed", "error", {"error": "returned 404"}))
    alerts.QUEUE.append(alerts.entry("handover_failed", "error", {"error": "returned 404"}))
    await notify.flush()
    got = call(mcp, "system_errors", business="smo_us")
    assert [(e["event"], e["times"], e["detail"]) for e in got["data"]] == [
        ("handover_failed", 2, "Error: returned 404")]
    # No API key alone opens it: not Shero USA's, not SMO India's.
    api = TestClient(connector.target_app)
    assert api.get("/api/v1/system-errors", headers={"X-Api-Key": "shk_us_key"}).status_code == 404
    assert api.get("/dst/api/v1/system-errors",
                   headers={"X-Api-Key": "shk_dst_key_for_its_crm"}).status_code in (401, 404)


def test_claude_is_told_to_answer_in_the_chat_not_build_a_dashboard(mcp):
    """The team asked for figures and Claude went off and built a dashboard."""
    hello = rpc(mcp, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "1"}}).json()["result"]
    told = " ".join(hello["instructions"].split())
    assert "reply in the chat itself" in told
    assert "Do not build a dashboard, artifact, page, file or chart unless the user explicitly asks" in told


async def test_daily_report_gives_the_dashboard_s_figures(mcp, admin, session, outlet):  # noqa: F811
    """The team's numbers come from one calculation (services/metrics.py):
    the connector, the Dashboard and its Download report agree."""
    from tests.admin.test_dashboard_range import stat
    from tests.admin.test_report import _mix

    await _mix(session, outlet)
    got = call(mcp, "daily_report", business="smo_us", date_range="7")["data"]
    page = admin.get("/admin/?range=7").text
    assert str(got["leads"]) == stat(page, "Leads")
    assert str(got["paid_orders"]) == stat(page, "Paid orders") == "2"
    assert "$" + got["revenue"] == stat(page, "Revenue") == "$36.00"
    assert "$" + got["refunded"] == stat(page, "Refunded")
    assert str(got["converted"]) == stat(page, "Converted")
    assert (got["converted_new_leads"], got["converted_earlier_leads"]) == (1, 1)
    assert f"{got['lead_conversion']['percent']}%" == stat(page, "Lead conversion")
    assert got["counted_by"] == "converted" and got["timezone"] and got["currency"] == "USD"
    # Day by day adds up to the same totals.
    assert len(got["daily"]) == 7
    assert sum(d["paid_orders"] for d in got["daily"]) == got["paid_orders"]
    assert sum(float(d["revenue"]) for d in got["daily"]) == float(got["revenue"])
    assert sum(d["leads"] for d in got["daily"]) == got["leads"]
    # Yesterday by default: one whole day.
    default = call(mcp, "daily_report", business="smo_us")["data"]
    assert default["range"] == "yesterday" and default["from"] == default["to"]
    assert call(mcp, "daily_report", business="smo_india", date_range="30")["data"]["currency"]
    # It holds ad spend: no API key alone opens it.
    api = TestClient(connector.target_app)
    assert api.get("/api/v1/report", headers={"X-Api-Key": "shk_us_key"}).status_code == 404


@pytest.fixture(autouse=True)
def _orders_on_the_day_paid(monkeypatch):
    """These tests cover the paid basis (orders and revenue on the day paid,
    SMO India's rule). SMO US counts on delivery: see
    tests/services/test_delivery_basis.py."""
    from app.core import tenants as _tenants
    from app.core.config import settings_for as _settings_for
    monkeypatch.setattr(_settings_for(_tenants.US), "order_basis", "paid")


async def test_party_orders_are_read_through_the_connector(mcp, session, monkeypatch):
    """Owner, 17 Dec 2026: the Party Orders bot's PO- orders in the MCP."""
    from datetime import datetime, timezone
    from decimal import Decimal

    from app.db import session as db_session
    from app.db.models import PartyEvent, PartyOrder

    @contextlib.asynccontextmanager
    async def same_session():
        yield session

    monkeypatch.setattr(db_session, "factory_for", lambda tenant: same_session)
    when = datetime(2026, 12, 12, 15, tzinfo=timezone.utc)
    for n, (stage, paid, test) in enumerate([("PO_PAID", True, False), ("PO_PAID", True, True),
                                             ("PO_NEW_LEAD", False, False)]):
        order = PartyOrder(number=f"PO-261212-MCP{n}", token=f"mcp-token-{n}",
                           whatsapp_number=f"1732555010{n}", customer_name=f"Guest {n}",
                           stage=stage, total=Decimal("150.00"), currency="USD",
                           paid_at=when if paid else None,
                           amount_paid=Decimal("150.00") if paid else None, test_payment=test,
                           created_at=when, last_activity_at=when)
        session.add(order)
        await session.flush()
        session.add(PartyEvent(party_id=order.id, at=when, kind="stage", stage=stage,
                               detail="Paid" if paid else "New lead"))
    await session.flush()

    got = call(mcp, "party_orders", date_from="2026-12-01", date_to="2026-12-15")
    assert got["orders"] == 3
    assert {r["stage"]: r["orders"] for r in got["by_stage"]} == {"PO_PAID": 2, "PO_NEW_LEAD": 1}
    assert got["paid"]["orders"] == 1 and got["paid"]["amount"] == "150.00"   # test left out
    assert {r["number"] for r in got["list"]} == {"PO-261212-MCP0", "PO-261212-MCP1", "PO-261212-MCP2"}
    assert call(mcp, "party_orders", date_from="2026-12-13", date_to="2026-12-15")["orders"] == 0
    assert "error" in call(mcp, "party_orders", date_from="15 Dec")

    one = call(mcp, "party_order", number="po-261212-mcp0")
    assert one["number"] == "PO-261212-MCP0" and one["timeline"][0]["detail"] == "Paid"
    assert "error" in call(mcp, "party_order", number="PO-NOPE")
