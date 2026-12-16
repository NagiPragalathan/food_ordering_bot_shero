"""The Customers page as a spreadsheet: everyone the page's search and
filters match, one row each, in the page's order.

Laid out for someone who never opened the dashboard: who they are, where
they are in the journey, what they have ordered and paid, where we deliver,
then the bookkeeping (Zoho, nudges). Times are the business's own, written
"2026-12-07 05:54" so a spreadsheet sorts them.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import csv_safe
from app.db.models import Customer, CustomerAddress, Order, PaymentStatus
from app.services import customer_admin, funnel, payments

# The most one download holds; the page's filters narrow it.
LIMIT = 50000
COLUMNS = (
    "Name", "WhatsApp number", "Email",
    "Stage", "First message", "Last active", "Came from", "Ad id", "Campaign id",
    "Paid orders", "Repeat orders", "Total paid", "Currency", "First paid order",
    "Last paid order", "Unpaid orders",
    "Address", "Apartment / unit", "Postal code", "Delivery notes", "Saved addresses",
    "Cuisine", "In Zoho as", "Nudges", "Customer id",
    # 16 Dec 2026: a paid customer's Stage is Converted; the step of a new
    # order they are part-way through is here (funnel.order_step).
    "New order step",
)


def _when(value: datetime | None, tz: ZoneInfo) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:            # SQLite hands back naive UTC
        value = value.replace(tzinfo=dt_timezone.utc)
    return value.astimezone(tz).strftime("%Y-%m-%d %H:%M")


async def _paid(session: AsyncSession, ids: list) -> dict:
    """Per customer: (paid orders, total paid, currency, first, last paid)."""
    out: dict = {}
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        rows = await session.execute(
            select(Order.customer_id, func.count(),
                   func.sum(Order.total - func.coalesce(Order.refund_amount, 0)),
                   func.max(Order.currency), func.min(Order.paid_at), func.max(Order.paid_at))
            # Real payments, after refunds: as the list and the popup count them.
            .where(Order.customer_id.in_(part), Order.payment_status == str(PaymentStatus.PAID),
                   payments.real_payment())
            .group_by(Order.customer_id))
        for cid, count, total, currency, first, last in rows:
            out[cid] = (count, total, currency, first, last)
    return out


async def _counts(session: AsyncSession, column, ids: list, *where) -> dict:
    out: dict = {}
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        out.update(dict((await session.execute(
            select(column, func.count()).where(column.in_(part), *where)
            .group_by(column))).all()))
    return out


async def csv_text(session: AsyncSession, *, timezone: str, query: str | None = None,
                   sort: str = "recent", **filters) -> tuple[str, int]:
    """(the CSV, how many customers are in it). With a BOM, so Excel reads
    names in any script as they are."""
    tz = ZoneInfo(timezone)
    stmt = customer_admin._filtered(select(Customer), query, **filters)
    customers = list((await session.execute(
        stmt.order_by(*customer_admin._ordering(sort)).limit(LIMIT))).scalars())
    ids = [c.id for c in customers]
    paid = await _paid(session, ids)
    unpaid = await _counts(session, Order.customer_id, ids,
                           Order.payment_status != str(PaymentStatus.PAID))
    saved = await _counts(session, CustomerAddress.customer_id, ids)

    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(COLUMNS)
    for c in customers:
        count, total, currency, first, last = paid.get(c.id, (0, None, None, None, None))
        zoho = "Contact" if c.zoho_contact_id else ("Lead" if c.zoho_lead_id else "")
        writer.writerow([
            c.shown_name or "", f"+{c.whatsapp_number}", c.email or "",
            funnel.shown_stage(c.lead_stage, count > 0), _when(c.created_at, tz), _when(c.last_seen_at or c.created_at, tz),
            c.lead_source or "", c.ad_id or "", c.campaign_id or "",
            count, max(count - 1, 0), f"{total:.2f}" if total is not None else "",
            currency or "", _when(first, tz), _when(last, tz), unpaid.get(c.id, 0),
            c.address_line1 or "", c.apartment_unit or "", c.postal_code or "",
            c.delivery_instructions or "", saved.get(c.id, 0),
            c.cuisine_preference or "", zoho,
            "Opted out" if c.nudges_opted_out_at else "", str(c.id),
            funnel.order_step(c.lead_stage, count > 0) or "",
        ])
    return "\ufeff" + out.getvalue(), len(customers)
