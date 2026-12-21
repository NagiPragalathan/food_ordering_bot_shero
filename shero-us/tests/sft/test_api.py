"""Shero Food Training, read-only, in the integration API (app/sft/api.py)
and through the MCP connector's sft_ tools: the pages' own numbers, behind
Shero US's key, and nothing on SMO India."""

from __future__ import annotations

import contextlib
import json
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import connector
from app.api.routes import integration
from app.core import tenants
from app.core.config import settings_for
from app.db.session import get_session
from app.sft import api as sft_api
from app.sft import leads, payments
from tests.sft.conftest import say

KEY = "shk_us_key"
PRIYA, MEENA, TESTER = "15551230041", "15551230042", "15551230043"


@pytest.fixture
def api(session, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.US), "integration_api_key", KEY)
    monkeypatch.setattr(settings_for(tenants.DST), "integration_api_key", "shk_dst_key")
    app = FastAPI()
    app.include_router(integration.router)
    app.include_router(sft_api.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)
    client.headers["X-Api-Key"] = KEY
    return client


async def _three(session, cfg):
    """Priya paid; Meena is waiting to; a test-chat lead that is in no number."""
    for number, name in ((PRIYA, "Priya"), (MEENA, "Meena"), (TESTER, "Tester")):
        await say(session, cfg, "SFT", number=number)
        await say(session, cfg, name, number=number)
    (await leads.get(session, TESTER)).source = "Test chat"
    priya = await leads.get(session, PRIYA)
    await payments.mark_paid(session, priya, cfg, amount=Decimal("99"), currency="usd",
                             payment_intent="pi_api_1")
    await session.flush()
    return priya


def test_only_shero_us_s_key_opens_it(api):
    assert api.get("/api/v1/sft/leads").status_code == 200
    assert api.get("/api/v1/sft/leads", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert api.get("/api/v1/sft/leads", headers={"X-Api-Key": ""}).status_code == 401
    # SFT is Shero US's: SMO India has none, even with its own key.
    assert api.get("/dst/api/v1/sft/leads", headers={"X-Api-Key": "shk_dst_key"}).status_code == 404


async def test_the_overview_is_the_page_s_numbers(api, session, cfg, rec):
    await _three(session, cfg)
    got = api.get("/api/v1/sft/overview", params={"range": "all"}).json()["data"]
    assert (got["leads"], got["enrolled"], got["revenue"]) == (2, 1, "$99")      # no test chat
    assert got["range"] == "all" and got["timezone"] == "America/Los_Angeles"   # Meta's day
    funnel = {row["stage"]: row["reached"] for row in got["funnel"]}
    assert funnel["New"] == 2 and funnel["Paid (Enrolled)"] == 1
    overall = next(r for r in got["rates"] if r["name"] == "Overall conversion")
    assert (overall["part"], overall["of"], overall["percent"]) == (1, 2, "50%")
    assert got["sources"][0]["leads"] == 2 and sum(d["leads"] for d in got["daily"]) == 2


async def test_the_leads_list_filters_and_pages(api, session, cfg, rec):
    priya = await _three(session, cfg)
    everyone = api.get("/api/v1/sft/leads").json()
    assert everyone["total"] == 2 and {r["name"] for r in everyone["data"]} == {"Priya", "Meena"}
    paid = api.get("/api/v1/sft/leads", params={"paid": "true"}).json()["data"]
    assert [(r["name"], r["amount_paid"], r["currency"], r["stage"]) for r in paid] == [
        ("Priya", "99.00", "USD", "Paid (Enrolled)")]
    assert paid[0]["id"] == str(priya.id) and paid[0]["paid_at"].endswith("Z")
    assert [r["name"] for r in api.get("/api/v1/sft/leads", params={"paid": "false"}).json()["data"]] == ["Meena"]
    assert api.get("/api/v1/sft/leads", params={"stage": "enrolled"}).json()["total"] == 1
    assert api.get("/api/v1/sft/leads", params={"q": "meena"}).json()["total"] == 1
    assert api.get("/api/v1/sft/leads", params={"q": TESTER}).json()["total"] == 0    # test chat
    first = api.get("/api/v1/sft/leads", params={"limit": 1}).json()
    assert len(first["data"]) == 1 and first["next_cursor"] == "1"
    rest = api.get("/api/v1/sft/leads", params={"limit": 1, "cursor": first["next_cursor"]}).json()
    assert rest["next_cursor"] is None and rest["data"][0]["id"] != first["data"][0]["id"]


async def test_one_lead_with_its_timeline(api, session, cfg, rec):
    priya = await _three(session, cfg)
    by_id = api.get(f"/api/v1/sft/leads/{priya.id}").json()["data"]
    by_phone = api.get(f"/api/v1/sft/leads/+1 (555) 123-0041").json()["data"]
    assert by_id["id"] == by_phone["id"] and by_id["whatsapp"] == PRIYA
    kinds = [e["kind"] for e in by_id["timeline"]]
    assert "stage" in kinds and "inbound" in kinds and "sent" in kinds
    assert by_id["timeline"] == sorted(by_id["timeline"], key=lambda e: e["at"])
    assert "Paid (Enrolled)" in by_id["stage_times"]
    assert api.get("/api/v1/sft/leads/15550000000").status_code == 404
    assert api.get(f"/api/v1/sft/leads/{TESTER}").status_code == 404           # a test chat


async def test_the_nudges_report(api, session, cfg, rec):
    await _three(session, cfg)
    got = api.get("/api/v1/sft/nudges/report", params={"range": "all"}).json()["data"]
    assert set(got["total"]) == {"name", "sent", "not_sent", "skipped", "leads_messaged",
                                 "replied_after", "replied_percent", "paid_after", "paid_percent"}
    assert isinstance(got["by_stage"], list) and isinstance(got["by_message"], list)


async def test_through_the_connector_s_sft_tools(api, session, cfg, rec, monkeypatch):
    """Claude's four sft_ tools answer what the API answers."""
    priya = await _three(session, cfg)
    monkeypatch.setattr(settings_for(tenants.US), "mcp_tokens", "ana:" + "a1" * 16)
    monkeypatch.setattr(connector, "target_app", api.app)
    server = connector.Server()

    @contextlib.asynccontextmanager
    async def lifespan(_):
        async with server.running():
            yield

    app = FastAPI(lifespan=lifespan)
    app.add_middleware(connector.Connector, server=server)

    def call(client, tool, **arguments):
        answer = client.post("/mcp", headers={"Accept": "application/json, text/event-stream",
                                              "Authorization": "Bearer " + "a1" * 16},
                             json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": tool, "arguments": arguments}})
        result = answer.json()["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    with TestClient(app) as mcp:
        listed = mcp.post("/mcp", headers={"Accept": "application/json, text/event-stream",
                                           "Authorization": "Bearer " + "a1" * 16},
                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
        tools = {t["name"]: t for t in listed["result"]["tools"]}
        assert {"sft_overview", "sft_leads", "sft_lead", "sft_nudge_report"} <= set(tools)
        assert all(tools[n]["annotations"]["readOnlyHint"] for n in tools if n.startswith("sft_"))

        assert call(mcp, "sft_overview", date_range="all")["data"]["enrolled"] == 1
        assert call(mcp, "sft_leads", paid=True)["data"][0]["name"] == "Priya"
        assert call(mcp, "sft_leads", stage="contacted", search="meena")["total"] == 1
        assert call(mcp, "sft_lead", ref=str(priya.id))["data"]["whatsapp"] == PRIYA
        assert call(mcp, "sft_lead", ref="15550000000")["status"] == 404
        assert "total" in call(mcp, "sft_nudge_report", date_range="all")["data"]
