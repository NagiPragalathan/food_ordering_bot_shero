"""KOB CRM (kob.shero.website) in the Shero connector: its kob_* tools.

Each tool is a GET through KOB's read-only door, /api/connector/<path>
(KOB backend: claudeConnector.middleware.ts), with KOB_CONNECTOR_KEY. KOB
answers as its configured connector user would see the dashboard, so the
figures are the KOB dashboard's own. Nothing here can change KOB: the door
takes GET only, on an allowlist (figures, funnels, leads, follow-ups, team
performance, Meta). Added 15 Dec 2026.

Dates are KOB's own days, in India time, as its dashboard counts them: a
YYYY-MM-DD "from" is that day's 00:00 IST, a "to" its 23:59:59.999 IST, sent
as UTC instants the way the KOB web app sends them.
"""

# No `from __future__ import annotations` (as app/connector.py): the MCP SDK
# reads each tool's annotations as real types to build its input schema.
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from pydantic import Field

from app.core import tenants
from app.core.config import is_unset, settings

IST = timezone(timedelta(hours=5, minutes=30))
TIMEOUT = 60

# The figures a kob_report can ask for: name -> (KOB path, what it is, extra params).
REPORTS: dict[str, tuple[str, str, str]] = {
    # The KOB dashboard (kob-dashboard page)
    "kpis": ("kob/get-dashboard-kpis", "Headline KPIs of the dashboard", ""),
    "kpi_snapshot": ("kob/get-kpi-snapshot", "KPI cards with targets and the previous period", ""),
    "summary_counts": ("kob/dashboard-summary-counts", "Summary counts (leads, follow-ups, stages)", ""),
    "lead_inbox_count": ("kob/get-lead-inbox-count", "Leads in the Lead Inbox", ""),
    "contracts_count": ("kob/get-contracts-count", "Contracts signed", ""),
    "contract_amount": ("kob/get-contract-amount", "Contract amount (revenue)", ""),
    "contracts_retargeting_split": ("kob/get-contracts-retargeting-split",
                                    "Contracts split by retargeted or not", ""),
    "eoi2_count": ("kob/get-eoi2-count", "Leads at EOI 2", ""),
    "fee_paid_count": ("kob/get-fee-paid-count", "Leads who paid the fee", ""),
    "total_leads": ("kob/get-control-tower-total-leads", "Total leads (Control Tower)", ""),
    "stage_distribution": ("kob/get-stage-distribution", "Leads by stage now", ""),
    "state_summary": ("kob/get-state-summary", "Leads by Indian state", ""),
    "funnel_by_source": ("kob/get-funnel-by-source", "Funnel by lead source", ""),
    "funnel_by_language": ("kob/get-funnel-by-language", "Funnel by language", ""),
    "funnel_by_brand": ("kob/get-funnel-by-brand", "Funnel by brand", ""),
    "kpi_trend": ("kob/kpi-trend", "One KPI over time", "metric"),
    "marketing_kpis": ("kob/marketing-kpis", "Marketing KPIs", ""),
    "metric_drilldown": ("kob/metric-drilldown", "The leads behind one KPI", "metric"),
    "kpi_targets": ("kob/list-kpi-targets", "The KPI targets set", ""),
    # Funnels and splits (dashboard cards)
    "manual_funnel": ("dashboard/manual-funnel", "Manual conversion funnel", ""),
    "auto_funnel": ("dashboard/auto-funnel", "Auto conversion funnel", ""),
    "combined_funnel": ("dashboard/combined-funnel", "Combined conversion funnel", "by"),
    "retargeting_funnel": ("dashboard/retargeting-funnel", "Retargeting funnel", ""),
    "abandoned_funnel": ("dashboard/abandoned-funnel", "Abandoned funnel", ""),
    "abandoned_split": ("dashboard/abandoned-split", "Abandoned leads split", "asOf"),
    "retargeting_split": ("dashboard/retargeting-split", "Retargeting split", "asOf"),
    "source_funnel": ("dashboard/source-funnel", "Funnel by source (Leads by Source card)", ""),
    "channel_conversion": ("dashboard/channel-conversion", "Conversion by channel", ""),
    "brand_performance": ("dashboard/brand-performance", "Brand performance", ""),
    "leads_trend": ("dashboard/leads-trend", "Leads per day", ""),
    "state_spread": ("dashboard/state-spread", "State-wise spread", ""),
    "stage_response_split": ("dashboard/stage-response-split", "Responses at one funnel stage",
                             "stageKey"),
    "funnel_stage_leads": ("dashboard/funnel-stage-leads", "The leads at one funnel stage",
                           "stageKey, mode"),
    "meta_leads_report": ("dashboard/meta-leads-report", "Meta leads report", ""),
    # Team performance
    "executive_performance_summary": ("dashboard/executive-performance-summary",
                                      "Executive performance (dashboard card)", ""),
    "executive_overall_performance": ("kob/executive-overall-performance",
                                      "Overall executive performance, weekly trend, TAT",
                                      "scope (active or all)"),
    "executive_stage_summary": ("kob/executive-stage-summary", "Leads by stage per executive",
                                "executiveId"),
    "executives": ("kob/executives-with-stats", "Executives with their lead counts", ""),
    "active_executives": ("kob/active-executives", "Active executives", ""),
    "tl_overview": ("kob/tl-overview", "Team leader overview", ""),
    "tl_executive_performance": ("kob/tl-executive-performance", "Team leader: executives' performance", ""),
    "tl_brand_performance": ("kob/tl-brand-performance", "Team leader: by brand", ""),
    "tl_language_performance": ("kob/tl-language-performance", "Team leader: by language", ""),
    "tl_retargeting": ("kob/tl-retargeting", "Team leader: retargeting", ""),
    "tat_breaches": ("kob/tl-tat-breach", "TAT breaches", ""),
    "tat_breaches_detailed": ("kob/tat-breach-detailed", "TAT breaches, lead by lead", ""),
    "allocation_by_tl": ("kob/allocation-breakdown-by-tl", "Lead allocation per team leader", ""),
    "scv_leaderboard": ("kob/scv-leaderboard", "SCV leaderboard", "month (YYYY-MM)"),
    "scv_incentives": ("kob/scv-mode-incentives", "SCV incentives per executive",
                       "month (YYYY-MM), mode (AUTO or MANUAL)"),
    "tl_scv_incentives": ("kob/tl-scv-incentives", "Team leader SCV incentives", "month (YYYY-MM)"),
    "sos_tickets": ("kob/sos-tickets", "SOS tickets", ""),
    # Lead queues
    "untouched_leads": ("kob/untouched-leads", "Leads nobody has touched yet", ""),
    "unallocated_leads": ("kob/unallocated-leads", "Leads not given to an executive", ""),
    "abandoned_leads": ("kob/abandoned-leads", "Abandoned leads", ""),
    "retargeting_queue": ("kob/retargeting-queue", "The retargeting queue", ""),
    "follow_ups_due": ("kob/follow-ups-due", "Follow-ups due", ""),
    "follow_ups_count": ("kob/follow-ups-count", "How many follow-ups", ""),
    # Meta ads (KOB's own campaigns)
    "meta_cpl": ("meta/cpl", "Meta spend, real Meta leads and CPL of the enabled KOB campaigns", ""),
    "meta_spend": ("meta/spend-kpis", "Meta spend and CPL of the whole KOB ad account", ""),
    "meta_campaigns": ("meta/campaigns", "KOB's Meta campaigns with spend and leads", ""),
    "meta_state_spread": ("kob/meta-state-spread", "Meta leads by Indian state", ""),
    # Reference lists
    "brands": ("kob/list-brands", "Brands", ""),
    "sources": ("kob/list-sources", "Lead sources", ""),
    "states": ("kob/list-states", "Indian states with their scope", ""),
}
ReportName = Literal[tuple(REPORTS)]  # type: ignore[valid-type]

INSTRUCTIONS = """KOB CRM (kob.shero.website: the kitchen-owner partner programme
in India) is here too, read-only, in the kob_* tools: kob_report for every
dashboard figure, funnel, team-performance table and Meta number (its
`report` list says what each is and which extra params it takes); kob_leads
for the leads list; kob_lead for one lead in full. KOB's dates are India
days (YYYY-MM-DD), its money is INR. These are the KOB dashboard's own
numbers: never add them up from kob_leads."""


def _key() -> str:
    with tenants.use(tenants.US):
        return (settings.kob_connector_key or "").strip()


def _base() -> str:
    with tenants.use(tenants.US):
        return (settings.kob_connector_url or "").rstrip("/")


def instant(day: str | None, *, end: bool) -> str | None:
    """A KOB date for its API: YYYY-MM-DD as that India day's start (or end)
    in UTC; anything else (an ISO date-time) passed on as it is."""
    text = (day or "").strip()
    if not text:
        return None
    try:
        d = date.fromisoformat(text)
    except ValueError:
        return text
    local = datetime.combine(d, time(23, 59, 59, 999000) if end else time(0), tzinfo=IST)
    return local.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def get(path: str, **params: Any) -> Any:
    key = _key()
    if is_unset(key):
        return {"error": "KOB is not connected yet (KOB_CONNECTOR_KEY is not set)."}
    query = {k: v for k, v in params.items() if v is not None and v != ""}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            answer = await client.get(f"{_base()}/api/connector/{path}", params=query,
                                      headers={"x-connector-key": key})
    except httpx.HTTPError as exc:
        return {"error": f"KOB could not be reached: {type(exc).__name__}"}
    try:
        body = answer.json()
    except ValueError:
        body = {"detail": answer.text[:300]}
    if answer.status_code != 200:
        detail = body.get("error") or body.get("message") if isinstance(body, dict) else body
        return {"error": detail or f"HTTP {answer.status_code}", "status": answer.status_code}
    # A list would reach Claude as one message per row: kept whole, counted.
    if isinstance(body, list):
        return {"rows": body, "count": len(body)}
    return body


def register(mcp, read_only) -> None:
    """Adds the kob_* tools to the Shero connector."""
    tool = mcp.tool
    Day = Annotated[str | None, Field(description="YYYY-MM-DD, an India day (KOB's own)")]

    @tool(annotations=read_only)
    async def kob_report(
            report: Annotated[ReportName, Field(description="Which figure: " + "; ".join(
                f"{name} = {what}" + (f" (also: {extra})" if extra else "")
                for name, (_, what, extra) in REPORTS.items()))],
            date_from: Day = None, date_to: Day = None,
            params: Annotated[dict[str, str] | None, Field(
                description="The report's extra params named in its description, e.g. "
                            "{\"month\": \"2026-12\"} or {\"stageKey\": \"EOI_1\"}")] = None) -> Any:
        """A KOB CRM figure, funnel, team-performance table or Meta number for a
        date range, exactly as the KOB dashboard shows it (default range:
        KOB's own, usually this month)."""
        path = REPORTS[report][0]
        return await get(path, **{"from": instant(date_from, end=False),
                                  "to": instant(date_to, end=True)}, **(params or {}))

    @tool(annotations=read_only)
    async def kob_leads(
            stage: Annotated[str | None, Field(description="A KOB stage, e.g. NEW_LEAD, EOI_1, "
                                                           "WEBINAR, EOI_2, FEE_PAID, KTN_CS")] = None,
            date_from: Day = None, date_to: Day = None,
            limit: Annotated[int, Field(ge=1, le=500, description="Rows (1-500)")] = 100) -> Any:
        """KOB leads, newest first: stage, source, campaign, executive, dates.
        For counts use kob_report, not this list."""
        return await get("kob/leads", stage=stage, limit=limit,
                         **{"from": instant(date_from, end=False), "to": instant(date_to, end=True)})

    @tool(annotations=read_only)
    async def kob_lead(lead_id: Annotated[str, Field(description="The lead's id (from kob_leads)")]) -> Any:
        """One KOB lead in full: details, stage history, and its follow-ups."""
        detail = await get("kob/lead-detail", leadId=lead_id)
        follow_ups = await get(f"kob/leads/{quote(lead_id.strip(), safe='')}/follow-ups")
        return {"lead": detail, "follow_ups": follow_ups}
