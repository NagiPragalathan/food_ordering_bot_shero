"""Read-only MCP connector at /mcp: lets Claude (or any MCP client) look up
SMO US and SMO India - kitchens, menu, orders, customers, nudges,
offers and payouts - and Shero Food Training (SFT): its
overview, leads and follow-up report.

Each tool is a GET on the business's own integration API (/api/v1 and
/dst/api/v1), called inside this process with that business's key, so no
key leaves the server. The answers are what the API gives its partners; for
SMO US also its customers, nudges, offers and payouts, which its API key
alone does not get (integration.from_connector). Nothing here writes: there is no tool that changes an order, a
customer or a setting.

Who may call: a Shero admin signed in through OAuth (the Claude app's "Add
custom connector", app/connector_oauth.py), or a bearer token from
MCP_TOKENS ("name:token" pairs, comma separated, one per person, so one can
be withdrawn alone). Wrong tokens count towards the same 20-per-15-minutes limit as
wrong API keys (app/core/guards.py). Calls are logged with the caller's
name and the tool, never the arguments (they can hold a phone number).
"""

# No `from __future__ import annotations` here: the MCP SDK reads each tool's
# annotations as real types to build its input schema.
import json
import logging
from typing import Annotated, Any, Literal
from urllib.parse import quote

import anyio
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from app import connector_kob, connector_oauth, connector_party, connector_website
from app.api.routes import integration
from app.core import guards, tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import same_secret

log = get_logger(__name__)


class _QuietRouter(logging.Filter):
    """The SDK (1.12) logs "Error in message router" with a ClosedResourceError
    traceback after every stateless request: the request's stream closes
    once answered, which is how stateless mode ends. Harmless, fixed in later
    SDKs (which need a newer FastAPI); dropped here so a real traceback stays
    rare enough to notice. Any other error still logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.getMessage() == "Error in message router" and record.exc_info
                    and isinstance(record.exc_info[1], anyio.ClosedResourceError))


logging.getLogger("mcp.server.streamable_http").addFilter(_QuietRouter())
# Per-request info lines ("Processing request of type ...") add nothing.
logging.getLogger("mcp").setLevel(logging.WARNING)

PATH = "/mcp"
Business = Literal["smo_us", "smo_india"]
BUSINESSES = {"smo_us": tenants.US, "smo_india": tenants.DST}
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                            openWorldHint=False)

INSTRUCTIONS = """Shero Home Food's ordering data, read-only.
Two businesses: smo_us (Shero My Order, USA, prices in USD) and smo_india
(SMO India / DST, prices in INR). Every tool that takes a business works for
both; those for customers, nudges, offers and payouts use smo_india unless
told smo_us. Shero Food Training (SFT) is the online course sold on
WhatsApp in the USA: its tools start with sft_ and take no business. Dates are
YYYY-MM-DD (a whole UTC day) or ISO date-times; all times returned are UTC.
Lists are paged: pass a page's next_cursor as cursor to get the next page.

How to answer: reply in the chat itself, with the figures asked for (a short
table when there are several). Do not build a dashboard, artifact, page,
file or chart unless the user explicitly asks for one; if one might help,
offer it in a line and wait. Ask before fetching many pages (for example
every customer one by one): start with totals and a first page.
For leads, orders, revenue or conversion over a period use daily_report: it
gives the admin Dashboard's own figures (its dates are the business's own days,
not UTC), so never add them up from list_customers or list_orders.
system_errors is for developers: use it only when asked about errors."""
INSTRUCTIONS += "\n\n" + connector_kob.INSTRUCTIONS + "\n\n" + connector_website.INSTRUCTIONS
INSTRUCTIONS += "\n\n" + connector_party.INSTRUCTIONS

# The app the tools call: app.main.app, looked up on first use (it imports
# this module). Tests point it at their own app.
target_app: Any = None

BusinessArg = Annotated[Business, Field(description="smo_us (USA) or smo_india (SMO India)")]
Limit = Annotated[int, Field(ge=1, le=500, description="Rows per page (1-500)")]
Cursor = Annotated[str | None, Field(description="next_cursor from the page before")]
Day = Annotated[str | None, Field(description="YYYY-MM-DD or an ISO date-time")]


async def _get(business: str, path: str, **params: Any) -> dict:
    tenant = BUSINESSES[business]
    with tenants.use(tenant):
        key = (settings.integration_api_key or "").strip()
    if not key:
        return {"error": f"{tenant.name} has no integration key yet: generate one on its "
                         "admin Settings page."}
    app = target_app
    if app is None:
        from app.main import app
    query = {k: v for k, v in params.items() if v is not None and v != ""}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://connector.internal", timeout=60) as client:
        answer = await client.get(f"{tenant.url_prefix}/api/v1{path}", params=query,
                                  headers={"X-Api-Key": key,
                                           integration.CONNECTOR_HEADER: integration.CONNECTOR_PASS})
    try:
        body = answer.json()
    except ValueError:
        body = {"detail": answer.text[:300]}
    if answer.status_code != 200:
        detail = body.get("detail") if isinstance(body, dict) else body
        return {"error": detail or f"HTTP {answer.status_code}", "status": answer.status_code}
    return body


def _ref(value: str) -> str:
    return quote(value.strip(), safe="")


def _tools() -> MCPServer:
    # MCP SDK 2 (17 Dec 2026): it speaks the Claude app's protocol 2026-07-28;
    # 1.12 answered that with a 400 and the app fell back to an older one.
    mcp = MCPServer("Shero", instructions=INSTRUCTIONS, log_level="WARNING")
    tool = mcp.tool

    # --- both businesses ----------------------------------------------------------------
    @tool(annotations=READ_ONLY)
    async def list_kitchens(business: BusinessArg) -> dict:
        """The kitchens (outlets): name, address, whether taking orders."""
        return await _get(business, "/kitchens")

    @tool(annotations=READ_ONLY)
    async def list_cuisines(business: BusinessArg, active_only: bool = False) -> dict:
        """The cuisines on the menu and their categories."""
        return await _get(business, "/cuisines", active_only=active_only)

    @tool(annotations=READ_ONLY)
    async def get_menu(business: BusinessArg,
                       search: Annotated[str | None, Field(description="Words in the dish name")] = None,
                       cuisine: str | None = None, category: str | None = None,
                       available: bool | None = None, updated_since: Day = None,
                       limit: Limit = 100, cursor: Cursor = None) -> dict:
        """Dishes with price and availability (SMO India also shows PPP and margin)."""
        return await _get(business, "/menu", q=search, cuisine=cuisine, category=category,
                          available=available, updated_since=updated_since, limit=limit,
                          cursor=cursor)

    @tool(annotations=READ_ONLY)
    async def list_orders(business: BusinessArg,
                          payment_status: Annotated[
                              Literal["paid", "not_started", "link_sent", "failed", "expired",
                                      "refunded", "all"],
                              Field(description="paid (default), or all")] = "paid",
                          stage: str | None = None, kitchen: str | None = None,
                          phone: Annotated[str | None, Field(description="Customer's phone")] = None,
                          date_from: Day = None, date_to: Day = None, updated_since: Day = None,
                          limit: Limit = 100, cursor: Cursor = None) -> dict:
        """Orders, newest first: items, totals, delivery, payment and stage."""
        return await _get(business, "/orders", payment_status=payment_status, stage=stage,
                          kitchen=kitchen, phone=phone, updated_since=updated_since,
                          limit=limit, cursor=cursor, **{"from": date_from, "to": date_to})

    @tool(annotations=READ_ONLY)
    async def get_order(business: BusinessArg,
                        order_number: Annotated[str, Field(description="e.g. DST-261204-AB12C")]) -> dict:
        """One order in full."""
        return await _get(business, f"/orders/{_ref(order_number)}")

    @tool(annotations=READ_ONLY)
    async def daily_report(business: BusinessArg,
                           date_range: Annotated[str | None, Field(
                               description="yesterday (default), today, 7, 30, 90, month, "
                                           "last_month, all, or custom with date_from/date_to")] = None,
                           date_from: Annotated[str | None, Field(
                               description="YYYY-MM-DD, the business's own day (with custom)")] = None,
                           date_to: Annotated[str | None, Field(
                               description="YYYY-MM-DD, the business's own day (with custom)")] = None,
                           count_by: Annotated[
                               Literal["converted", "lead"],
                               Field(description="converted: each sale on the day it happened; "
                                                 "lead: the leads who came in during the range")
                           ] = "converted") -> dict:
        """The Dashboard's figures for a date range, the same numbers as the
        admin Dashboard and its Download report: total_leads (the
        Total leads card), leads who messaged (with Meta ad leads, food leads
        and Shero Food Training enquiries), paid orders, revenue after
        refunds, discounts, refunds, converted, lead conversion, repeat
        customers, ad spend and costs, the funnel, buyers by when they came in,
        and a day-by-day list. Dates are the business's own days (US: Pacific).
        SMO US counts orders and revenue on DELIVERY: completed orders (paid
        and delivered) on their delivery day in US Eastern time, as the
        shero.us website does, with awaiting_delivery and unpaid beside them;
        leads stay on Pacific days. SMO India counts orders on the day paid and
        revenue on the day DELIVERED (revenue_orders: how many orders it is
        from); paid_revenue is what the orders paid in the range came to.
        Use this for any "how many leads / orders / revenue" question."""
        return await _get(business, "/report", range=date_range, by=count_by,
                          **{"from": date_from, "to": date_to})

    # --- customers, nudges, offers, payouts: each business's own -------------------------
    # (SMO India when no business is named, as before these took one.)
    Biz = Annotated[Business, Field(description="smo_india (default) or smo_us")]
    Ref = Annotated[str, Field(description="Customer id or phone number")]

    @tool(annotations=READ_ONLY)
    async def list_customers(business: Biz = "smo_india", stage: str | None = None, has_ordered: bool | None = None,
                             has_paid: bool | None = None,
                             repeat: Annotated[bool | None, Field(
                                 description="true: only repeat customers (2+ real paid orders); "
                                             "false: everyone else")] = None,
                             search: Annotated[str | None, Field(description="Name or phone")] = None,
                             last_active_from: Day = None, last_active_to: Day = None,
                             sort: str | None = None, limit: Limit = 100,
                             cursor: Cursor = None) -> dict:
        """Customers: stage, orders, spend, last active, and their repeat
        buying: paid orders, reorders, first and last paid date, every
        reorder date, days between orders and the average gap, total paid
        and average order (real paid orders only, as the Dashboard counts)."""
        return await _get(business, "/customers", stage=stage, has_ordered=has_ordered,
                          has_paid=has_paid, repeat=repeat, q=search,
                          last_active_from=last_active_from,
                          last_active_to=last_active_to, sort=sort, limit=limit, cursor=cursor)

    @tool(annotations=READ_ONLY)
    async def get_customer(ref: Ref, business: Biz = "smo_india") -> dict:
        """One customer: details, addresses, cart, orders, and every real
        paid order (number, date paid, amount, stage) with their reorders."""
        return await _get(business, f"/customers/{_ref(ref)}")

    @tool(annotations=READ_ONLY)
    async def customer_stage_history(ref: Ref, business: Biz = "smo_india", date_from: Day = None, date_to: Day = None) -> dict:
        """When a customer reached each lead stage."""
        return await _get(business, f"/customers/{_ref(ref)}/stage-history",
                          **{"from": date_from, "to": date_to})

    @tool(annotations=READ_ONLY)
    async def customer_messages(ref: Ref, business: Biz = "smo_india", date_from: Day = None, date_to: Day = None,
                                limit: Limit = 100, cursor: Cursor = None) -> dict:
        """A customer's WhatsApp chat with the bot."""
        return await _get(business, f"/customers/{_ref(ref)}/messages", limit=limit, cursor=cursor,
                          **{"from": date_from, "to": date_to})

    @tool(annotations=READ_ONLY)
    async def customer_retarget_state(ref: Ref, business: Biz = "smo_india") -> dict:
        """Which nudges a customer has had and is due next."""
        return await _get(business, f"/customers/{_ref(ref)}/retarget-state")

    @tool(annotations=READ_ONLY)
    async def nudge_rules(business: Biz = "smo_india") -> dict:
        """The business's follow-up (nudge) rules: stage, delay, template."""
        return await _get(business, "/nudges/rules")

    @tool(annotations=READ_ONLY)
    async def nudge_templates(business: Biz = "smo_india") -> dict:
        """The WhatsApp templates the business's nudges use."""
        return await _get(business, "/nudges/templates")

    @tool(annotations=READ_ONLY)
    async def nudge_sends(business: Biz = "smo_india",
                          customer: Annotated[str | None, Field(description="Customer id or phone")] = None,
                          stage: str | None = None, template: str | None = None,
                          status: str | None = None, date_from: Day = None, date_to: Day = None,
                          updated_since: Day = None, limit: Limit = 100,
                          cursor: Cursor = None) -> dict:
        """Nudges the business sent: to whom, which template, when, and the result."""
        return await _get(business, "/nudges/sends", customer=customer, stage=stage,
                          template=template, status=status, updated_since=updated_since,
                          limit=limit, cursor=cursor, **{"from": date_from, "to": date_to})

    @tool(annotations=READ_ONLY)
    async def list_offers(business: Biz = "smo_india",
                          status: Annotated[str, Field(description="all, active, scheduled or ended")] = "all",
                          updated_since: Day = None) -> dict:
        """The business's offers and coupon codes."""
        return await _get(business, "/offers", status=status, updated_since=updated_since)

    @tool(annotations=READ_ONLY)
    async def get_offer(ref: Annotated[str, Field(description="Offer id or code")],
                        business: Biz = "smo_india") -> dict:
        """One offer, with its use so far."""
        return await _get(business, f"/offers/{_ref(ref)}")

    @tool(annotations=READ_ONLY)
    async def offer_redemptions(ref: Annotated[str, Field(description="Offer id or code")],
                                business: Biz = "smo_india",
                                date_from: Day = None, date_to: Day = None,
                                limit: Limit = 100, cursor: Cursor = None) -> dict:
        """The orders that used an offer."""
        return await _get(business, f"/offers/{_ref(ref)}/redemptions", limit=limit, cursor=cursor,
                          **{"from": date_from, "to": date_to})

    @tool(annotations=READ_ONLY)
    async def payout_split(business: Biz = "smo_india") -> dict:
        """How the business splits each order's money between kitchen and Shero."""
        return await _get(business, "/payouts/split")

    @tool(annotations=READ_ONLY)
    async def payout_summary(business: Biz = "smo_india",
                             period: Annotated[str | None, Field(description="e.g. this_week, last_month")] = None,
                             date_from: Day = None, date_to: Day = None,
                             kitchen: str | None = None) -> dict:
        """Payouts per kitchen for a period."""
        return await _get(business, "/payouts/summary", period=period, kitchen=kitchen,
                          **{"from": date_from, "to": date_to})

    @tool(annotations=READ_ONLY)
    async def payout_orders(business: Biz = "smo_india", period: str | None = None, date_from: Day = None, date_to: Day = None,
                            kitchen: str | None = None, limit: Limit = 100,
                            cursor: Cursor = None) -> dict:
        """The orders behind the business's payouts, each with its split."""
        return await _get(business, "/payouts/orders", period=period, kitchen=kitchen, limit=limit,
                          cursor=cursor, **{"from": date_from, "to": date_to})

    # --- for the developers: the bot's own errors (never shown on the dashboard) ----------
    @tool(annotations=READ_ONLY)
    async def system_errors(business: BusinessArg, include_read: bool = False,
                            limit: Limit = 100) -> dict:
        """Technical errors of the bot itself for a business (a failed job, a
        service that refused a call), newest first, each with how many times
        it happened. For developers: these are kept off the admin dashboard.
        SMO US's list includes Shero Food Training's."""
        return await _get(business, "/system-errors", include_read=include_read, limit=limit)

    # --- Shero Food Training (the course bot, on SMO US's server) -------------------------
    us = "smo_us"
    Range = Annotated[str | None, Field(
        description="today, yesterday, 7, 30, 90, month, last_month, all, or custom with "
                    "date_from/date_to")]
    DateOnly = Annotated[str | None, Field(description="YYYY-MM-DD (with range=custom)")]

    @tool(annotations=READ_ONLY)
    async def sft_overview(date_range: Range = None, date_from: DateOnly = None,
                           date_to: DateOnly = None,
                           count_by: Annotated[
                               Literal["converted", "lead"],
                               Field(description="converted: each step on the day it happened; "
                                                 "lead: the leads who came in during the range")
                           ] = "converted") -> dict:
        """Shero Food Training's numbers: leads, enrollments, revenue, funnel,
        conversion rates, sources and the daily chart (default: last 30 days)."""
        return await _get(us, "/sft/overview", range=date_range, by=count_by,
                          **{"from": date_from, "to": date_to})

    @tool(annotations=READ_ONLY)
    async def sft_leads(stage: Annotated[
                            Literal["new", "contacted", "interested", "brochure_sent", "questions",
                                    "payment_pending", "enrolled", "nurture", "lost"] | None,
                            Field(description="Where the lead is now")] = None,
                        view: Annotated[Literal["attention", "team"] | None, Field(
                            description="attention: needs the team; team: with the team")] = None,
                        source: Annotated[str | None, Field(
                            description="e.g. Meta Ad, WhatsApp, Upload: Facebook ad")] = None,
                        search: Annotated[str | None, Field(description="Name, phone or email")] = None,
                        paid: bool | None = None, date_range: Range = None,
                        date_from: DateOnly = None, date_to: DateOnly = None,
                        limit: Limit = 100, cursor: Cursor = None) -> dict:
        """Shero Food Training leads, newest first: stage, goal, source, when
        they came in, payment link and payment (default: all time)."""
        return await _get(us, "/sft/leads", stage=stage, view=view, source=source, q=search,
                          paid=paid, range=date_range, limit=limit, cursor=cursor,
                          **{"from": date_from, "to": date_to})

    @tool(annotations=READ_ONLY)
    async def sft_lead(ref: Annotated[str, Field(description="Lead id or WhatsApp number")]) -> dict:
        """One Shero Food Training lead with its timeline: stage moves, what
        the bot sent, what the lead wrote, follow-ups and team tasks."""
        return await _get(us, f"/sft/leads/{_ref(ref)}")

    @tool(annotations=READ_ONLY)
    async def sft_nudge_report(date_range: Range = None, date_from: DateOnly = None,
                               date_to: DateOnly = None) -> dict:
        """Shero Food Training follow-ups: per stage and per message, how many
        were sent or failed, and how many leads replied or paid afterwards."""
        return await _get(us, "/sft/nudges/report", range=date_range,
                          **{"from": date_from, "to": date_to})

    # --- KOB CRM (kob.shero.website), through its read-only door ----------------------
    connector_kob.register(mcp, READ_ONLY)
    # --- The shero.us website's orders, through its read-only Orders API ---------------
    connector_website.register(mcp, READ_ONLY)
    # --- Party Orders (PO- orders), from the business's own database ---------------------
    connector_party.register(mcp, READ_ONLY, BUSINESSES)

    return mcp


def callers() -> dict[str, str]:
    """name -> token, from MCP_TOKENS ("name:token,name2:token2")."""
    with tenants.use(tenants.US):
        raw = settings.mcp_tokens or ""
    found = {}
    for part in raw.split(","):
        name, _, token = part.strip().partition(":")
        if name.strip() and len(token.strip()) >= 24:
            found[name.strip()] = token.strip()
    return found


def _bearer(scope) -> str:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"authorization":
            text = value.decode("latin-1").strip()
            if text[:7].lower() == "bearer ":
                return text[7:].strip()
    return ""


async def _refuse(send, status: int, message: str) -> None:
    body = json.dumps({"error": message}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if status == 401:
        # Where a client finds out how to sign in (MCP spec: RFC 9728).
        meta = connector_oauth.base_url() + "/.well-known/oauth-protected-resource"
        headers.append((b"www-authenticate",
                        f'Bearer realm="shero-mcp", resource_metadata="{meta}"'.encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _what(body: bytes) -> dict:
    """The request's method and, for a tool call, the tool's name: for the log."""
    try:
        asked = json.loads(body[:20000])
        method = str(asked.get("method") or "")[:40]
        params = asked.get("params") if isinstance(asked.get("params"), dict) else {}
        tool = str(params.get("name") or "")[:60] if method == "tools/call" else ""
        business = ""
        if tool and isinstance(params.get("arguments"), dict):
            business = str(params["arguments"].get("business") or "")[:12]
    except Exception:  # noqa: BLE001 - a body we cannot read is still served
        return {"method": "?"}
    return {"method": method, **({"tool": tool} if tool else {}),
            **({"business": business} if business else {})}


class Server:
    """The MCP server and its ASGI app. The SDK's session manager runs once
    per instance: main.py runs it for the app's life (running())."""

    def __init__(self) -> None:
        self.mcp = _tools()
        # How it is served (SDK 2 takes these here, not on MCPServer). The SDK's
        # Host check (DNS rebinding) is for servers on localhost: this one is
        # behind nginx at smo.shero.us and every request must carry a listed
        # bearer token (Connector), as with SDK 1, which had no Host check.
        self.asgi = self.mcp.streamable_http_app(
            streamable_http_path=PATH, stateless_http=True, json_response=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    def running(self):
        return self.mcp.session_manager.run()


class Connector:
    """ASGI middleware: /mcp (with a valid token) goes to the MCP server,
    everything else to the app."""

    def __init__(self, app, server: Server) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") not in (PATH, PATH + "/"):
            return await self.app(scope, receive, send)
        people = callers()
        client = scope.get("client") or ("unknown", 0)
        who = "mcp|" + (client[0] or "unknown")
        if guards.API_KEYS.blocked(who):
            return await _refuse(send, 429, "Too many wrong tokens; wait.")
        given = _bearer(scope)
        name = next((n for n, t in people.items() if same_secret(given, t)), None)
        if name is None and given:
            user = await connector_oauth.user_of_token(given)
            name = (user.name or user.email) if user is not None else None
        if name is None:
            guards.API_KEYS.failed(who)
            return await _refuse(send, 401, "Missing or wrong bearer token.")
        told = {"done": False}

        async def listen():
            # Which tool was asked for (its name only, never what was asked
            # of it): so "it is not working" can be traced to a call.
            message = await receive()
            if not told["done"] and message.get("type") == "http.request":
                told["done"] = True
                log.info("mcp_call", caller=name, **_what(message.get("body") or b""))
            return message
        version = next((v.decode("latin-1") for k, v in scope.get("headers") or []
                        if k.lower() == b"mcp-protocol-version"), "")
        refused = {}

        async def watch(message):
            # Why the SDK refused a request (400): its own error text, never
            # what the request carried.
            if message["type"] == "http.response.start" and message["status"] >= 400:
                refused["status"] = message["status"]
            elif message["type"] == "http.response.body" and refused and "said" not in refused:
                refused["said"] = (message.get("body") or b"")[:300].decode("utf-8", "replace")
                log.warning("mcp_request_refused", caller=name, status=refused["status"],
                            protocol=version[:20], reason=refused["said"])
            await send(message)

        await self.server.asgi(dict(scope, path=PATH, raw_path=PATH.encode()), listen, watch)
