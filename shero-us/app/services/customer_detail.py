"""Everything about one customer, for the Customers page's detail popup:
who they are, where they came from, what they paid, their chat right now,
and one timeline of what happened (messages, stage changes, nudges, orders,
refunds, loyalty points and what was told to Meta).

Read-only. The bot's own chat replies are not stored, so the timeline has
what the customer sent, not what the bot answered (nudges are stored).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (Conversation, Customer, CustomerAddress, InboundMessage, Order,
                           Outlet, PaymentStatus)
from app.db.models.capi import CapiEvent
from app.db.models.loyalty import LoyaltyAccount, LoyaltyEntry
from app.db.models.nudge import NudgeLead, NudgeSend
from app.integrations.gallabox.client import normalise_phone
from app.schemas.inbound import parse_inbound
from app.services import capi, locations, payments

# The newest events shown; older ones are counted, not listed.
TIMELINE_LIMIT = 200

# What each kind of event is called and how it is coloured in the timeline.
KINDS = {
    "message": "Message", "stage": "Stage", "nudge": "Nudge", "order": "Order",
    "paid": "Paid", "refund": "Refund", "loyalty": "Loyalty", "meta": "Meta",
}


@dataclass
class Event:
    at: datetime
    kind: str
    title: str
    detail: str | None = None
    tone: str = "default"


@dataclass
class CustomerDetail:
    customer: Customer
    state: str | None
    step: str | None
    context: dict
    kitchen: str | None
    addresses: list[CustomerAddress]
    orders: list[Order]
    paid_orders: int
    paid_total: Decimal
    refunded_total: Decimal
    loyalty_balance: int | None
    ad: dict
    nudge_lead: NudgeLead | None
    events: list[Event] = field(default_factory=list)
    older_events: int = 0

    @property
    def repeat_orders(self) -> int:
        return max(self.paid_orders - 1, 0)

    @property
    def average_order(self) -> Decimal | None:
        return self.paid_total / self.paid_orders if self.paid_orders else None


def _aware(when: datetime | None) -> datetime | None:
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)   # SQLite: naive UTC


def _stamp(text) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(str(text).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def _is_real(order: Order) -> bool:
    return not payments.is_test_payment(order) and not order.marked_test


async def load(session: AsyncSession, customer_id: uuid.UUID) -> CustomerDetail | None:
    c = await session.get(Customer, customer_id)
    if c is None:
        return None
    conversation = (await session.execute(
        select(Conversation).where(Conversation.customer_id == c.id))).scalar_one_or_none()
    context = dict((conversation.context if conversation else None) or {})
    addresses = list((await session.execute(
        select(CustomerAddress).where(CustomerAddress.customer_id == c.id)
        .order_by(CustomerAddress.is_default.desc(), CustomerAddress.created_at))).scalars())
    orders = list((await session.execute(
        select(Order).where(Order.customer_id == c.id).order_by(Order.created_at.desc()))).scalars())
    real_paid = [o for o in orders if o.payment_status == PaymentStatus.PAID and _is_real(o)]
    paid_total = sum((Decimal(o.total or 0) - Decimal(o.refund_amount or 0) for o in real_paid),
                     Decimal(0))
    refunded_total = sum((Decimal(o.refund_amount or 0) for o in orders if _is_real(o)), Decimal(0))
    outlet_ids = {o.outlet_id for o in orders if o.outlet_id} | (
        {c.preferred_outlet_id} if c.preferred_outlet_id else set())
    outlets = {o.id: o.name for o in (await session.execute(
        select(Outlet).where(Outlet.id.in_(outlet_ids)))).scalars()} if outlet_ids else {}
    account = await session.get(LoyaltyAccount, c.id)
    nudge_lead = (await session.execute(
        select(NudgeLead).where(NudgeLead.customer_id == c.id))).scalar_one_or_none()
    referral = c.referral_payload or {}
    latest = referral.get("latest_click") if isinstance(referral.get("latest_click"), dict) else {}
    ad = {"headline": referral.get("headline"), "body": referral.get("body"),
          "url": referral.get("source_url"), "ad_id": c.ad_id, "campaign_id": c.campaign_id,
          "latest_headline": (latest or {}).get("headline")}

    detail = CustomerDetail(
        customer=c, state=locations.state_of(c.postal_code, locations.country_code()),
        step=conversation.step if conversation else None, context=context,
        kitchen=outlets.get(c.preferred_outlet_id), addresses=addresses, orders=orders,
        paid_orders=len(real_paid), paid_total=paid_total, refunded_total=refunded_total,
        loyalty_balance=account.balance if account else None, ad=ad, nudge_lead=nudge_lead)
    for order in orders:
        order.kitchen_name = outlets.get(order.outlet_id)          # for the Orders tab
    events = await _timeline(session, c, orders, referral, latest or {})
    events.sort(key=lambda e: e.at, reverse=True)
    detail.events = events[:TIMELINE_LIMIT]
    detail.older_events = max(len(events) - TIMELINE_LIMIT, 0)
    return detail


async def _timeline(session: AsyncSession, c: Customer, orders: list[Order],
                    referral: dict, latest: dict) -> list[Event]:
    events: list[Event] = []
    first = _aware(c.created_at)
    if first:
        source = c.lead_source or "WhatsApp"
        headline = referral.get("headline")
        events.append(Event(first, "stage", f"Came in: {source}",
                            f"Ad: {headline}" if headline else None, "info"))
    for stage, text in (c.stage_timestamps or {}).items():
        at = _stamp(text)
        if at:
            events.append(Event(at, "stage", f"Stage: {stage}", None,
                                "good" if stage == "Converted" else "default"))

    number = normalise_phone(c.whatsapp_number)
    for row in (await session.execute(select(InboundMessage).where(
            InboundMessage.whatsapp_number == number))).scalars():
        event = parse_inbound(row.payload or {})
        text = event.text or event.reply_title
        if not text and event.latitude is not None and event.longitude is not None:
            text = "Shared a location"
        kind = str(getattr(event.kind, "value", event.kind) or "message")
        ad = (event.referral or {}).get("headline") if capi.clid_of(event.referral) else None
        events.append(Event(_aware(row.created_at), "message",
                            "Clicked an ad and wrote" if ad else "Wrote",
                            (f"{text}" if text else f"({kind.replace('_', ' ')})")
                            + (f" · Ad: {ad}" if ad else ""), "info" if ad else "default"))

    for send in (await session.execute(select(NudgeSend).where(
            NudgeSend.customer_id == c.id))).scalars():
        status = send.delivery_status or send.status
        parts = [f"{send.stage}, try {send.attempt}" if send.stage else None, status,
                 f"replied {send.reply}" if send.reply else None,
                 send.error[:120] if send.error else None]
        events.append(Event(_aware(send.sent_at), "nudge", f"Nudge sent: {send.template}",
                            " · ".join(p for p in parts if p),
                            "bad" if send.status == "failed" else "default"))

    for o in orders:
        test = " (test payment)" if not _is_real(o) else ""
        events.append(Event(_aware(o.created_at), "order", f"Order {o.order_number} created",
                            f"{o.item_count} item(s) · {o.total} {o.currency}", "default"))
        if o.paid_at:
            events.append(Event(_aware(o.paid_at), "paid", f"Paid {o.order_number}{test}",
                                f"{o.total} {o.currency}" + (f" · code {o.promo_code}" if o.promo_code else ""),
                                "good" if not test else "default"))
        if o.refund_amount:
            events.append(Event(_aware(o.refunded_at or o.paid_at or o.created_at), "refund",
                                f"Refunded {o.order_number}",
                                f"{o.refund_amount} {o.currency}" + (f" · {o.refund_reason}" if o.refund_reason else ""),
                                "bad"))
        if o.delivered_at:
            events.append(Event(_aware(o.delivered_at), "order", f"Delivered {o.order_number}", None, "good"))
        if o.cancelled_at:
            events.append(Event(_aware(o.cancelled_at), "order", f"Cancelled {o.order_number}",
                                o.cancel_reason, "bad"))

    for entry in (await session.execute(select(LoyaltyEntry).where(
            LoyaltyEntry.customer_id == c.id))).scalars():
        events.append(Event(_aware(entry.created_at), "loyalty",
                            f"Loyalty {'+' if entry.points > 0 else ''}{entry.points} points",
                            entry.note, "default"))

    clids = {capi.clid_of(referral), capi.clid_of(latest)} - {""}
    if clids:
        for ev in (await session.execute(select(CapiEvent).where(
                CapiEvent.ctwa_clid.in_(clids)))).scalars():
            state = ("sent" if ev.sent_at else "gave up" if ev.gave_up else "waiting to send")
            events.append(Event(_aware(ev.sent_at or ev.event_time), "meta",
                                f"Told Meta: {ev.name}", state + (f" · {ev.error[:120]}" if ev.error and not ev.sent_at else ""),
                                "bad" if ev.gave_up else "default"))
    return [e for e in events if e.at is not None]
