"""The connector's kob_* tools (app/connector_kob.py): KOB CRM read through its
read-only door with the connector key, India days turned into KOB's instants."""

import httpx
import pytest

from app import connector_kob
from app.core import tenants
from app.core.config import settings_for
from tests.test_connector import call, mcp, rpc  # noqa: F401  (fixture + helpers)

KEY = "kob-test-000000000000000000"


@pytest.fixture
def kob(monkeypatch):
    """A fake KOB: records each request, answers by path."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get("x-connector-key") != KEY:
            return httpx.Response(401, json={"error": "Unauthorized"})
        if request.url.path.endswith("/kob/get-dashboard-kpis"):
            return httpx.Response(200, json={"totalLeads": 412, "contracts": 9})
        if request.url.path.endswith("/kob/lead-detail"):
            return httpx.Response(200, json={"id": "L1", "stage": "EOI_2"})
        if request.url.path.endswith("/follow-ups"):
            return httpx.Response(200, json=[{"due": "2026-12-16"}])
        if request.url.path.endswith("/kob/leads"):
            return httpx.Response(200, json=[{"id": "L1"}])
        return httpx.Response(404, json={"error": "Not available to the connector"})

    real = httpx.AsyncClient
    monkeypatch.setattr(connector_kob.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    monkeypatch.setattr(settings_for(tenants.US), "kob_connector_key", KEY)
    return seen


def test_the_kob_tools_are_listed_and_read_only(mcp):
    tools = {t["name"]: t for t in rpc(mcp, "tools/list").json()["result"]["tools"]}
    assert {"kob_report", "kob_leads", "kob_lead"} <= set(tools)
    for name in ("kob_report", "kob_leads", "kob_lead"):
        assert tools[name]["annotations"]["readOnlyHint"] is True
    reports = tools["kob_report"]["inputSchema"]["properties"]["report"]
    assert "kpis" in str(reports) and "meta_cpl" in str(reports) and "scv_incentives" in str(reports)


def test_a_report_reads_the_kob_dashboard_figure_for_india_days(mcp, kob):
    got = call(mcp, "kob_report", report="kpis", date_from="2026-12-01", date_to="2026-12-15")
    assert got == {"totalLeads": 412, "contracts": 9}
    sent = kob[-1]
    assert sent.url.path == "/api/connector/kob/get-dashboard-kpis" and sent.method == "GET"
    # 1 Dec 00:00 IST and 15 Dec 23:59:59.999 IST, as the KOB web app sends them.
    assert sent.url.params["from"] == "2026-11-30T18:30:00.000Z"
    assert sent.url.params["to"] == "2026-12-15T18:29:59.999Z"


def test_extra_params_and_one_lead(mcp, kob):
    call(mcp, "kob_report", report="scv_incentives", params={"month": "2026-12"})
    assert kob[-1].url.params["month"] == "2026-12"
    got = call(mcp, "kob_lead", lead_id="L1")
    assert got == {"lead": {"id": "L1", "stage": "EOI_2"},
                   "follow_ups": {"rows": [{"due": "2026-12-16"}], "count": 1}}
    assert call(mcp, "kob_leads", stage="EOI_2", limit=5) == {"rows": [{"id": "L1"}], "count": 1}
    assert kob[-1].url.params["limit"] == "5" and kob[-1].url.params["stage"] == "EOI_2"


def test_without_a_key_kob_says_it_is_not_connected(mcp, kob, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.US), "kob_connector_key", "")
    assert "not connected" in call(mcp, "kob_report", report="kpis")["error"]
    assert kob == []                                     # nothing was sent to KOB


def test_kob_refusing_is_said_not_raised(mcp, kob, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.US), "kob_connector_key", "kob-wrong-00000000000000")
    got = call(mcp, "kob_report", report="kpis")
    assert got["status"] == 401 and got["error"] == "Unauthorized"


def test_claude_is_told_about_kob(mcp):
    hello = rpc(mcp, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "1"}})
    assert "KOB CRM" in hello.json()["result"]["instructions"]
