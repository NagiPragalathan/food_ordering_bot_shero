"""Party Orders (PO- orders, the WhatsApp party-catering bot) in the Shero
connector: party_orders for counts and the list, party_order for one order
in full with its timeline. Read-only, straight from the business's own
database. Added 17 Dec 2026 (owner).

Party Orders India runs on its own server (india.shero.in), which this
connector does not reach: these tools cover the businesses on this one.
"""

# No `from __future__ import annotations` (as app/connector.py): the MCP SDK
# reads each tool's annotations as real types to build its input schema.
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field
from sqlalchemy import func, select

INSTRUCTIONS = """Party Orders (catering for events, orders numbered PO-...)
are here too, read-only: party_orders gives how many party orders are at each
stage, how many were paid and for how much, and the orders themselves, for
a range of days by lead date (when they first messaged), event date or paid
date; party_order gives one order in full with its timeline. Test payments
are left out of the paid figures. Only smo_us runs Party Orders on this
connector (Party Orders India is not connected)."""

PartyBusiness = Annotated[Literal["smo_us", "smo_india"],
                          Field(description="smo_us (default) or smo_india")]
Day = Annotated[str | None, Field(description="YYYY-MM-DD, the business's own day")]
By = Annotated[Literal["lead", "event", "paid"],
               Field(description="Count days by lead (first messaged, default), event or paid")]


def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text.strip()) if text else None
    except (AttributeError, ValueError):
        return None


def _money(value) -> str | None:
    return None if value is None else f"{Decimal(value):.2f}"


def _when(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return value.isoformat()


def _row(order, labels: dict) -> dict:
    return {"number": order.number, "stage": order.stage, "stage_label": labels.get(order.stage, order.stage),
            "customer_name": order.customer_name or order.profile_name,
            "whatsapp_number": order.whatsapp_number, "source": order.source,
            "event_type": order.event_type, "event_date": _when(order.event_date),
            "guest_count": order.guest_count, "kitchen": order.outlet_name,
            "total": _money(order.total), "currency": order.currency,
            "payment_status": order.payment_status, "paid_at": _when(order.paid_at),
            "amount_paid": _money(order.amount_paid), "test_payment": bool(order.test_payment),
            "needs_team": bool(order.needs_executive), "with_team": bool(order.with_team),
            "closed": order.closed_at is not None, "closed_reason": order.closed_reason,
            "lead_at": _when(order.created_at), "last_activity_at": _when(order.last_activity_at)}


def register(mcp, read_only, businesses: dict) -> None:
    """Adds party_orders and party_order to the Shero connector."""
    tool = mcp.tool

    async def _open(business: str):
        from app.core import tenants
        from app.db.session import factory_for
        tenant = businesses[business]
        return tenant, factory_for(tenant)

    @tool(annotations=read_only)
    async def party_orders(business: PartyBusiness = "smo_us", date_from: Day = None,
                           date_to: Day = None, by: By = "lead",
                           stage: Annotated[str | None, Field(
                               description="Only this stage code, e.g. PO_PAID")] = None,
                           limit: Annotated[int, Field(ge=0, le=500, description="Orders to list (0: counts only)")] = 100,
                           offset: Annotated[int, Field(ge=0, description="Start row")] = 0) -> Any:
        """Party Orders for a range of the business's own days (none: all
        time): orders at each stage, paid orders and amount (test payments
        left out), and the orders themselves, newest first."""
        from app.core import tenants
        from app.db.models import PartyOrder
        from app.party import config as party_config
        from app.party import content

        first, last = _day(date_from), _day(date_to)
        if (date_from and first is None) or (date_to and last is None) or \
                (first and last and first > last):
            return {"error": "Send date_from and date_to as YYYY-MM-DD, from not after to."}
        tenant, factory = await _open(business)
        with tenants.use(tenant):
            async with factory() as session:
                # Party Orders' own days, as its Dashboard counts them.
                zone = (await party_config.load(session)).tz
            column = {"lead": PartyOrder.created_at, "event": PartyOrder.event_date,
                      "paid": PartyOrder.paid_at}[by]
            where = []
            if by == "event":
                where += [column >= first] if first else []
                where += [column <= last] if last else []
            else:
                if first:
                    where.append(column >= datetime.combine(first, time(), zone).astimezone(timezone.utc))
                if last:
                    where.append(column < datetime.combine(last + timedelta(days=1), time(), zone)
                                 .astimezone(timezone.utc))
            if stage:
                where.append(PartyOrder.stage == stage.strip().upper())
            labels = dict(content.STAGES)
            async with factory() as session:
                stages = dict((await session.execute(
                    select(PartyOrder.stage, func.count()).where(*where)
                    .group_by(PartyOrder.stage))).all())
                real_paid = [*where, PartyOrder.paid_at.is_not(None),
                             PartyOrder.test_payment.is_not(True)]
                paid, amount = (await session.execute(
                    select(func.count(), func.coalesce(func.sum(
                        func.coalesce(PartyOrder.amount_paid, PartyOrder.total)), 0))
                    .where(*real_paid))).one()
                total = sum(stages.values())
                rows = (await session.execute(
                    select(PartyOrder).where(*where).order_by(PartyOrder.created_at.desc())
                    .offset(offset).limit(limit))).scalars().all() if limit else []
                currency = rows[0].currency if rows else None
        return {"business": business, "days": {"from": date_from, "to": date_to, "by": by,
                                               "time_zone": str(zone)},
                "orders": total,
                "by_stage": [{"stage": s, "label": labels.get(s, s), "orders": n}
                             for s, n in sorted(stages.items(), key=lambda kv: -kv[1])],
                "paid": {"orders": paid, "amount": _money(amount), "currency": currency,
                         "note": "test payments left out"},
                "list": [_row(o, labels) for o in rows],
                "has_more": offset + len(rows) < total}

    @tool(annotations=read_only)
    async def party_order(number: Annotated[str, Field(description="e.g. PO-261211-AB12C")],
                          business: PartyBusiness = "smo_us") -> Any:
        """One party order in full: customer, event, address, dishes, bill,
        payment, delivery and its timeline (newest first)."""
        from app.core import tenants
        from app.party import content
        from app.party import orders as party_orders_service

        tenant, factory = await _open(business)
        with tenants.use(tenant):
            async with factory() as session:
                order = await party_orders_service.by_number(session, number)
                if order is None:
                    return {"error": f"No party order {number.strip().upper()}."}
                events = await party_orders_service.timeline(session, order, limit=100)
                labels = dict(content.STAGES)
                found = _row(order, labels)
                found.update({
                    "email": order.email, "serving_time": order.serving_time,
                    "address": order.address, "postal_code": order.postal_code,
                    "serviceable": order.serviceable, "items": order.items,
                    "special_instructions": order.special_instructions,
                    "order_type": order.order_type, "dish_total": _money(order.dish_total),
                    "delivery_fee": _money(order.delivery_fee), "tax": _money(order.tax),
                    "discount": _money(order.discount), "promo_code": order.promo_code,
                    "quoted_at": _when(order.quoted_at), "quote_note": order.quote_note,
                    "submitted_at": _when(order.submitted_at),
                    "executive_reason": order.executive_reason,
                    "response_tag": order.response_tag, "retarget_tag": order.retarget_tag,
                    "timeline": [{"at": _when(e.at), "kind": e.kind, "stage": e.stage,
                                  "detail": e.detail} for e in events]})
                return found
