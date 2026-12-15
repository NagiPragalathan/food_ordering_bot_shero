"""The shero.us website's orders in the Shero connector: its website_* tools.

Each tool is a GET on the website's read-only Orders API (edge function
orders-api) with SHERO_ORDERS_API_KEY, which stays on this server. The
figures are the website's Admin -> Order Management cards. website_reconcile
sets the website's copy of SMO US orders beside this bot's own, order by
order. Added 15 Dec 2026.
"""

# No `from __future__ import annotations` (as app/connector.py): the MCP SDK
# reads each tool's annotations as real types to build its input schema.
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import Field

from app.services import website_orders

INSTRUCTIONS = """The shero.us website's own orders are here too, read-only,
in the website_* tools (USD, days are US Eastern): website_summary for the
website Order Management cards (completed, cancelled, open) and per day;
website_orders_list for the orders behind them. Channels: website (ordered on
shero.us), smo (the website's copy of SMO US orders) and party. These are
the website's numbers, counted on the delivery day: never add them to
daily_report's. website_reconcile checks the website's SMO copy against SMO
US's own orders and lists every order that is missing or differs."""

Day = Annotated[str, Field(description="YYYY-MM-DD, a US Eastern day")]
Channel = Annotated[Literal["all", "website", "smo", "party"],
                    Field(description="all, website, smo or party")]


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text.strip())
    except (AttributeError, ValueError):
        return None


def register(mcp, read_only) -> None:
    """Adds the website_* tools to the Shero connector."""
    tool = mcp.tool

    @tool(annotations=read_only)
    async def website_summary(date_from: Day, date_to: Day, channel: Channel = "all") -> Any:
        """The website's Order Management cards for a range (at most 93 days):
        completed and cancelled orders, items, list price, discount, total
        paid, open orders, by channel and per day."""
        return await website_orders.api_get("/v1/summary", channel=channel,
                                            **{"from": date_from, "to": date_to})

    @tool(annotations=read_only)
    async def website_orders_list(
            date_from: Day, date_to: Day, channel: Channel = "all",
            bucket: Annotated[Literal["completed", "cancelled", "open"] | None,
                              Field(description="completed, cancelled or open")] = None,
            limit: Annotated[int, Field(ge=1, le=500, description="Rows (1-500)")] = 200,
            offset: Annotated[int, Field(ge=0, description="Start row")] = 0) -> Any:
        """The website's orders behind website_summary: id, channel, status,
        day counted, kitchen, items, list price, discount, fees, tax, total
        and payment. has_more says whether to ask again with a higher offset."""
        return await website_orders.api_get("/v1/orders", channel=channel, bucket=bucket,
                                            limit=limit, offset=offset,
                                            **{"from": date_from, "to": date_to})

    @tool(annotations=read_only)
    async def website_reconcile(date_from: Day, date_to: Day) -> Any:
        """SMO US's own orders against the website's copy of them (its smo
        channel), order by order, for a range of US Eastern days: how many
        match, orders only one side has, and every order whose status,
        total, day or customer differ."""
        first, last = _day(date_from), _day(date_to)
        if first is None or last is None or first > last:
            return {"error": "Send date_from and date_to as YYYY-MM-DD, from not after to."}
        if (last - first).days > 92:
            return {"error": "At most 93 days at a time."}
        from app.core import tenants
        from app.db.session import factory_for
        async with factory_for(tenants.US)() as session:
            return await website_orders.reconcile(session, first, last)
