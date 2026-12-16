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
US's own orders and lists every order that is missing or differs.
us_orders is the SMO US Dashboard's "Whole US business" block: the
WhatsApp bot's orders plus the website's website and party channels (never
its smo copy, which is the bot's own orders again), completed on the
delivery day (US Eastern), revenue (what customers paid, tips in) per channel, kitchen and
day, with repeat customers and what needs attention. Use it for "the whole
US business" questions."""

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


    @tool(annotations=read_only)
    async def us_orders(date_from: Day, date_to: Day,
                        channel: Annotated[Literal["all", "smo", "website", "party"], Field(
                            description="all (default), smo (WhatsApp bot), website or party")] = "all",
                        include_orders: Annotated[bool, Field(
                            description="Also list every order (id, channel, day, bucket, "
                                        "kitchen, totals)")] = False) -> Any:
        """The SMO US Dashboard's "Whole US business" figures for a range of
        US Eastern days (at most 93): completed orders and revenue (tips in;
        tips and revenue without tips beside it), average order, discounts,
        delivery fees, tax, cancelled, open (paid awaiting delivery / unpaid),
        per channel, revenue by kitchen, day by day, repeat customers across
        channels (same phone), and the Needs attention list."""
        from app.core import tenants
        from app.db.session import factory_for
        from app.services import all_orders

        first, last = _day(date_from), _day(date_to)
        if first is None or last is None or first > last:
            return {"error": "Send date_from and date_to as YYYY-MM-DD, from not after to."}
        if (last - first).days > 92:
            return {"error": "At most 93 days at a time."}
        async with factory_for(tenants.US)() as session:
            loaded = await all_orders.load(session, first, last)
        rows = loaded.rows
        c = all_orders.combine(rows, channel, first, last, loaded.prior)
        attention = all_orders.needs_attention(
            all_orders.pick(rows, channel), loaded.reconcile if channel in ("all", "smo") else None)

        def m(v):
            return None if v is None else f"{v:.2f}"

        def figures(f):
            return {"orders_booked": f.orders, "completed_orders": f.completed,
                    "new_customer_orders": f.new_customers,
                    "existing_customer_orders": f.existing_customers,
                    "revenue": m(f.revenue), "tips": m(f.tips),
                    "dishes_sold": f.items, "list_price": m(f.mrp), "kitchen_payout": m(f.ppp),
                    "revenue_after_kitchens": m(f.after_kitchens),
                    "revenue_without_tips": m(f.revenue_without_tips), "average_order": m(f.average),
                    "discounts": m(f.discount), "delivery_fees": m(f.delivery_fees), "tax": m(f.tax),
                    "cancelled": {"orders": f.cancelled, "total": m(f.cancelled_total)},
                    "open": {"orders": f.open,
                             "paid_awaiting_delivery": {"orders": f.open_paid, "total": m(f.open_paid_total)},
                             "unpaid": {"orders": f.open_unpaid, "total": m(f.open_unpaid_total)}}}

        out = {
            "range": {"from": first.isoformat(), "to": last.isoformat(), "days": "US Eastern"},
            "channel": channel, "currency": "USD",
            "website": ("not connected" if not loaded.website_on else
                        f"unavailable: {loaded.website_error}" if loaded.website_error else "included"),
            "total": figures(c.total),
            "by_channel": {k: figures(v) for k, v in c.by_channel.items()
                           if channel == "all" or k == channel},
            "orders_listed": c.orders,
            "by_cuisine": [{"cuisine": r["cuisine"], "orders": r["orders"], "revenue": m(r["revenue"]),
                            "kitchen_payout": m(r["ppp"]), "after_kitchens": m(r["after_kitchens"])}
                           for r in c.by_cuisine],
            "by_kitchen": [{"kitchen": r["kitchen"], "cuisine": r["cuisine"], "orders": r["orders"],
                            "revenue": m(r["revenue"]), "kitchen_payout": m(r["ppp"]),
                            "after_kitchens": m(r["after_kitchens"])} for r in c.by_kitchen],
            "daily": [{"day": d["day"].isoformat(), "orders": d["orders"], "revenue": m(d["revenue"]),
                       "cancelled": d["cancelled"], "cancelled_total": m(d["cancelled_total"]),
                       "channels": {k: {"orders": v["orders"], "revenue": m(v["revenue"])}
                                    for k, v in d["channels"].items()}}
                      for d in c.by_day if d["orders"] or d["cancelled"]],
            "repeat_customers": c.repeat_customers,
            "needs_attention": attention,
            "meanings": {
                "completed": "Paid and delivered, on its delivery day (US Eastern)",
                "revenue": "What customers paid for completed orders (delivery fees, tax and tips in; part refunds off): the website's total paid",
                "orders_booked": "Every order in these dates: completed (on its delivery day), cancelled and open (on the day placed)",
                "new_customer_orders": "Completed orders that were the customer's first completed order ever, any channel, matched on the phone's last 10 digits",
                "kitchen_payout": "What Shero pays the kitchens for the completed orders' dishes (the website's PPP)",
                "money": "Added up exactly and rounded once, half up, as the website rounds",
                "not_added": "The website's smo channel: its copy of the WhatsApp bot's orders",
                "repeat_customers": "2+ completed orders in these dates, any channel, matched on the phone's last 10 digits",
            },
        }
        if include_orders:
            out["orders"] = [{"id": r.id, "channel": r.channel, "day": r.counted_on.isoformat()
                              if r.counted_on else None, "bucket": r.bucket, "status": r.status,
                              "customer": r.customer, "kitchen": r.kitchen, "cuisine": r.cuisine,
                              "items": r.items, "discount": m(r.discount), "tip": m(r.tip),
                              "total": m(r.total), "refunded": m(r.refunded),
                              "payment_status": r.payment_status}
                             for r in sorted(all_orders.pick(rows, channel),
                                             key=lambda r: (str(r.counted_on), r.id))]
        return out
