"""Read-only API for SMO India's own CRM (the DST CRM): its customers and
where they are in the funnel, their chat, the retargeting, the offers and
the kitchen payouts. Asked for in "SMO India to DST CRM: API Endpoint
Specification" (04 Dec 2026).

    GET /dst/api/v1/customers                            customers, most recently active first
    GET /dst/api/v1/customers/{id or phone}              one, with addresses, open cart, last order
    GET /dst/api/v1/customers/{id}/stage-history         when they entered each stage
    GET /dst/api/v1/customers/{id}/messages              their WhatsApp messages, and our nudges
    GET /dst/api/v1/customers/{id}/retarget-state        where they are in the retargeting
    GET /dst/api/v1/nudges/rules                         the retargeting rules (Nudges page)
    GET /dst/api/v1/nudges/templates                     the messages those rules send
    GET /dst/api/v1/nudges/sends                         every nudge sent, and what came of it
    GET /dst/api/v1/offers                               coupon codes, with how often they were used
    GET /dst/api/v1/offers/{id or code}                  one
    GET /dst/api/v1/offers/{id or code}/redemptions      the orders that used it
    GET /dst/api/v1/payouts/split                        the kitchen / Shero split (Payouts page)
    GET /dst/api/v1/payouts/summary                      the totals for a period, by kitchen
    GET /dst/api/v1/payouts/orders                       each paid order's split

SMO India only, with its own X-Api-Key (Settings, Integration API). On SMO US
these answer 404: the key Shero USA holds opens nothing new. Nothing here
changes anything. Times are UTC, ISO 8601 with Z; money is a string with two
places, in the business's currency. Lists page like the rest of the API
(?limit=, ?offset= or ?cursor=), and take ?updated_since= where a reader keeps
a copy, then come oldest change first.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.integration import (CRM_BUSINESSES, MAX_LIMIT, from_connector, moment, page,
                                        require_api_key, start_at, when)
from app.core import tenants
from app.core.config import settings
from app.db.models import (Conversation, Customer, CustomerAddress, InboundMessage, LeadStage,
                           Order, OrderStage, Outlet, PaymentStatus)
from app.db.models.nudge import NudgeLead, NudgeSend
from app.db.models.promotion import Promotion
from app.db.session import get_session
from app.integrations.gallabox.client import normalise_phone
from app.schemas.inbound import parse_inbound
from app.services import funnel, metrics, payments, payouts, promotions, repeat
from app.services.nudges import config as nudge_config
from app.services.nudges import messages as nudge_messages

def require_crm_business(request: Request) -> None:
    """SMO India's key only (CRM_BUSINESSES): SMO US's is with Shero USA,
    who asked for orders and the menu. This server's own MCP connector, for a
    signed-in admin, reads them for every business (integration.from_connector)."""
    if tenants.current().key not in CRM_BUSINESSES and not from_connector(request):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not available for this business.")


router = APIRouter(prefix="/api/v1", tags=["integration"],
                   dependencies=[Depends(require_api_key), Depends(require_crm_business)])

STAGES = {s.value.lower(): s.value for s in LeadStage}
SORTS = ("last_active", "newest", "oldest", "name", "updated")
# How long after a nudge a paid order still counts as recovered by it.
RECOVERY_DAYS = 30
PERIOD_ALIASES = {"last_30_days": "last_30"}


# --- helpers ------------------------------------------------------------------------------------
def _money(value) -> str | None:
    try:
        return f"{Decimal(str(value)):.2f}" if value not in (None, "") else None
    except ArithmeticError:
        return None


def _stamp(text) -> str | None:
    """A time kept as ISO text (customers.stage_timestamps), as this API gives times."""
    if not text:
        return None
    try:
        return when(datetime.fromisoformat(str(text).replace("Z", "+00:00")))
    except ValueError:
        return None


def _aware(moment_: datetime | None) -> datetime | None:
    if moment_ is None:
        return None
    return moment_ if moment_.tzinfo else moment_.replace(tzinfo=timezone.utc)


def _e164(number: str | None) -> str | None:
    digits = normalise_phone(number or "")
    return f"+{digits}" if digits else None


def _currency() -> str:
    return (settings.currency or "").upper()


def _is_uuid(text: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(text.strip())
    except (ValueError, AttributeError):
        return None


async def _customer(session: AsyncSession, ref: str) -> Customer:
    """A customer by id, or by WhatsApp number (with or without +91)."""
    found = None
    cid = _is_uuid(ref)
    if cid is not None:
        found = await session.get(Customer, cid)
    else:
        digits = normalise_phone(ref)
        if len(digits) >= 10:
            found = (await session.execute(select(Customer).where(
                Customer.whatsapp_number == digits))).scalar_one_or_none()
            if found is None:
                rows = (await session.execute(select(Customer).where(
                    Customer.whatsapp_number.like(f"%{digits[-10:]}")).limit(2))).scalars().all()
                found = rows[0] if len(rows) == 1 else None
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No customer with that id or number.")
    return found


async def _kitchen_id(session: AsyncSession, code: str | None) -> uuid.UUID | None:
    if not code or not code.strip():
        return None
    found = (await session.execute(select(Outlet.id).where(
        func.lower(Outlet.code) == code.strip().lower()))).scalar_one_or_none()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No kitchen with that code.")
    return found


async def _kitchen_codes(session: AsyncSession, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {i: (code, name) for i, code, name in (await session.execute(
        select(Outlet.id, Outlet.code, Outlet.name).where(Outlet.id.in_(ids)))).all()}


async def _counts(session: AsyncSession, column, ids, *conditions) -> dict:
    if not ids:
        return {}
    rows = await session.execute(
        select(column, func.count()).where(column.in_(ids), *conditions).group_by(column))
    return dict(rows.all())


def _stage(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    found = STAGES.get(value.strip().lower())
    if found is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "stage: one of " + ", ".join(s.value for s in LeadStage))
    return found


# --- customers ------------------------------------------------------------------------------------
def _customer_row(c: Customer, *, step: str | None, orders: int, history: "repeat.History",
                  addresses: int) -> dict:
    stamps = c.stage_timestamps or {}
    paid = history.paid_orders
    return {
        "id": str(c.id),
        "phone": c.whatsapp_number,                 # as in the orders: digits with the country code
        "phone_e164": _e164(c.whatsapp_number),
        "name": (c.name or "").strip() or None,     # None: they have not given it yet
        "whatsapp_profile_name": c.whatsapp_profile_name,
        "email": c.email,
        # A paid customer is Converted; a new order's step is order_step
        # (funnel.shown_stage, owner 16 Dec 2026).
        "stage": funnel.shown_stage(c.lead_stage, paid > 0),
        "order_step": funnel.order_step(c.lead_stage, paid > 0),
        "stage_entered_at": _stamp(stamps.get(c.lead_stage)),
        "converted": bool(c.is_converted),
        "bot_state": step,                          # where the chat is: await_name, cuisine_menu...
        "orders_count": orders,
        "paid_orders_count": paid,
        # Repeat buying (services/repeat.py, the one rule everywhere): real
        # paid orders on the day paid; reorders = paid orders - 1.
        "repeat_customer": history.repeat,
        "reorders": history.reorders,
        "first_paid_at": when(history.first_paid_at),
        "last_paid_at": when(history.last_paid_at),
        "reorder_dates": [when(d) for d in history.reorder_dates],
        "days_between_orders": history.days_between,
        "average_days_between_orders": history.average_days_between,
        "total_paid": _money(history.total_kept) if paid else None,
        "average_order": _money(history.average_order) if paid else None,
        "addresses_count": addresses,
        "pincode": c.postal_code,
        "lead_source": c.lead_source, "ad_id": c.ad_id, "campaign_id": c.campaign_id,
        "first_message_at": when(c.created_at),
        "last_active_at": when(c.last_seen_at or c.created_at),
        "nudges_opted_out_at": when(c.nudges_opted_out_at),
        "zoho_status": ("contact" if c.zoho_contact_id else "lead" if c.zoho_lead_id else None),
        "created_at": when(c.created_at), "updated_at": when(c.updated_at),
    }


async def customers_out(session: AsyncSession, customers: list[Customer]) -> list[dict]:
    """Customers as GET /customers gives them (also the webhook's `customer`)."""
    for c in customers:
        if inspect(c).expired_attributes:          # changed earlier in this session
            await session.refresh(c)
    ids = [c.id for c in customers]
    if not ids:
        return []
    steps = dict((await session.execute(select(Conversation.customer_id, Conversation.step)
                                        .where(Conversation.customer_id.in_(ids)))).all())
    orders = await _counts(session, Order.customer_id, ids)
    # Real payments only, as the admin pages count them.
    histories = await repeat.histories(session, ids)
    addresses = await _counts(session, CustomerAddress.customer_id, ids)
    return [_customer_row(c, step=steps.get(c.id), orders=orders.get(c.id, 0),
                          history=histories.get(c.id, repeat.History()),
                          addresses=addresses.get(c.id, 0))
            for c in customers]


@router.get("/customers")
async def customers(stage: str | None = None, has_ordered: bool | None = None,
                    has_paid: bool | None = None, repeat_only: bool | None = Query(None, alias="repeat"),
                    q: str | None = None,
                    last_active_from: str | None = None, last_active_to: str | None = None,
                    updated_since: str | None = None, sort: str | None = None,
                    limit: int = Query(100, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0),
                    cursor: str | None = None,
                    session: AsyncSession = Depends(get_session)) -> dict:
    """Every customer who has messaged the bot, with their stage, where the
    chat is, when they were last active and how many orders they have.

    sort: last_active (the default, most recent first), newest, oldest, name,
    or updated (oldest change first; the default with updated_since)."""
    offset = start_at(offset, cursor)
    where = []
    wanted = _stage(stage)
    if wanted:
        where.append(funnel.shown_stage_sql() == wanted)
    any_order = select(Order.id).where(Order.customer_id == Customer.id)
    if has_ordered is not None:
        where.append(any_order.exists() if has_ordered else ~any_order.exists())
    # Paid = a real paid order (test-page and marked-test orders are not), the
    # same rule as paid_orders_count; it used to count test payments here.
    real_paid = select(Order.id).where(Order.customer_id == Customer.id, *metrics.real_paid())
    if has_paid is not None:
        where.append(real_paid.exists() if has_paid else ~real_paid.exists())
    if repeat_only is not None:
        # Repeat customer: 2 or more real paid orders in all (services/repeat.py).
        twice = select(func.count()).where(Order.customer_id == Customer.id,
                                           *metrics.real_paid()).scalar_subquery() >= 2
        where.append(twice if repeat_only else ~twice)
    if q and q.strip():
        term = f"%{q.strip().lstrip('+')}%"
        where.append(or_(Customer.whatsapp_number.ilike(term), Customer.name.ilike(term),
                         Customer.email.ilike(term)))
    last_active = func.coalesce(Customer.last_seen_at, Customer.created_at)
    start = moment(last_active_from, "last_active_from")
    end = moment(last_active_to, "last_active_to", end=True)
    if start is not None:
        where.append(last_active >= start)
    if end is not None:
        where.append(last_active <= end)
    since = moment(updated_since, "updated_since")
    if since is not None:
        where.append(Customer.updated_at >= since)

    chosen = (sort or ("updated" if since is not None else "last_active")).strip().lower()
    if chosen not in SORTS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "sort: one of " + ", ".join(SORTS))
    ordering = {
        "last_active": (last_active.desc(), Customer.id),
        "newest": (Customer.created_at.desc(), Customer.id),
        "oldest": (Customer.created_at.asc(), Customer.id),
        "name": (Customer.name.is_(None), func.lower(Customer.name), Customer.id),
        "updated": (Customer.updated_at.asc(), Customer.id),
    }[chosen]
    total = await session.scalar(select(func.count()).select_from(Customer).where(*where)) or 0
    rows = (await session.execute(select(Customer).where(*where).order_by(*ordering)
                                  .limit(limit).offset(offset))).scalars().all()
    return page(await customers_out(session, list(rows)), total, limit, offset)


def _cart(lines) -> list[dict]:
    out = []
    for line in lines or []:
        if not isinstance(line, dict) or int(line.get("quantity") or 0) < 1:
            continue
        out.append({"sku": line.get("retailer_id"), "name": line.get("name"),
                    "quantity": int(line.get("quantity") or 0),
                    "unit_price": _money(line.get("unit_price"))})
    return out


@router.get("/customers/{ref}")
async def customer(ref: str, session: AsyncSession = Depends(get_session)) -> dict:
    """One customer by id or WhatsApp number: everything in the list, plus
    their saved addresses, what is in their cart now, what they chose in the
    chat, their last order and what they have paid in all."""
    c = await _customer(session, ref)
    body = (await customers_out(session, [c]))[0]
    conversation = (await session.execute(select(Conversation).where(
        Conversation.customer_id == c.id))).scalar_one_or_none()
    context = (conversation.context if conversation else None) or {}
    addresses = (await session.execute(
        select(CustomerAddress).where(CustomerAddress.customer_id == c.id)
        .order_by(CustomerAddress.is_default.desc(), CustomerAddress.created_at))).scalars().all()
    kitchen_id = _is_uuid(str(context.get("outlet_id") or "")) or c.preferred_outlet_id
    kitchens = await _kitchen_codes(session, [kitchen_id])
    last = (await session.execute(select(Order).where(Order.customer_id == c.id)
                                  .order_by(Order.created_at.desc()).limit(1))).scalar_one_or_none()
    # Real paid orders only (it used to count test payments in this total).
    history = (await repeat.histories(session, [c.id])).get(c.id, repeat.History())
    code, name = kitchens.get(kitchen_id, (None, None))
    body.update({
        "address": {"line": c.address_line1, "apartment_unit": c.apartment_unit,
                    "pincode": c.postal_code, "latitude": c.latitude, "longitude": c.longitude,
                    "instructions": c.delivery_instructions,
                    "contact_number": c.contact_number},
        "addresses": [{"id": str(a.id), "label": a.label, "line": a.address_line1,
                       "apartment_unit": a.apartment_unit, "pincode": a.postal_code,
                       "latitude": a.latitude, "longitude": a.longitude,
                       "instructions": a.delivery_instructions, "is_default": a.is_default,
                       "updated_at": when(a.updated_at)} for a in addresses],
        "cart": _cart(context.get("cart")),
        "selected_cuisine": context.get("cuisine") or c.cuisine_preference,
        "selected_kitchen": {"code": code, "name": name} if code else None,
        "selected_slot": ({"label": context.get("slot_label"),
                           "starts_at": _stamp(context.get("slot_starts_at")),
                           "ends_at": _stamp(context.get("slot_ends_at"))}
                          if context.get("slot_label") else None),
        "distance_km": c.distance_km,
        "last_order": ({"number": last.order_number, "stage": last.stage,
                        "payment_status": str(last.payment_status), "total": _money(last.total),
                        "created_at": when(last.created_at)} if last else None),
        "last_order_number": last.order_number if last else None,
        "lifetime_paid_amount": _money(history.total_kept),
        # Every real paid order, oldest first: the reorder history in full.
        "paid_orders": [{"number": o.number, "paid_at": when(o.paid_at), "amount": _money(o.kept),
                         "stage": o.stage} for o in history.orders],
        "currency": _currency(),
    })
    return {"data": body}


@router.get("/customers/{ref}/stage-history")
async def stage_history(ref: str, created_from: str | None = Query(None, alias="from"),
                        created_to: str | None = Query(None, alias="to"),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """When the customer entered each stage, oldest first.

    One entry per stage: the last time they entered it (a customer who goes
    back to a stage has the later time). What moved them is not recorded."""
    c = await _customer(session, ref)
    start, end = moment(created_from, "from"), moment(created_to, "to", end=True)
    entries = []
    for stage_, text in (c.stage_timestamps or {}).items():
        try:
            at = _aware(datetime.fromisoformat(str(text).replace("Z", "+00:00")))
        except ValueError:
            continue
        entries.append((at, stage_))
    entries.sort()
    out, previous = [], None
    for at, stage_ in entries:
        if (start is None or at >= start) and (end is None or at <= end):
            out.append({"stage_from": previous, "stage_to": stage_, "entered_at": when(at)})
        previous = stage_
    paid = await _really_paid(session, c)
    return {"customer_id": str(c.id), "current_stage": funnel.shown_stage(c.lead_stage, paid),
            "order_step": funnel.order_step(c.lead_stage, paid), "data": out,
            "total": len(out)}


async def _really_paid(session: AsyncSession, c: Customer) -> bool:
    """A real paid order (funnel.has_real_paid_order), for one customer."""
    return bool((await session.execute(select(funnel.has_real_paid_order()).where(
        Customer.id == c.id))).scalar())


def _inbound(row: InboundMessage) -> dict:
    event = parse_inbound(row.payload or {})
    kind = str(getattr(event.kind, "value", event.kind) or "unknown")
    body = event.text or event.reply_title or None
    if body is None and event.latitude is not None and event.longitude is not None:
        body = f"{event.latitude},{event.longitude}"
    return {"message_id": row.provider_message_id, "direction": "in", "type": kind,
            "body": body, "button_id": event.reply_id or None, "template_name": None,
            "status": "received", "timestamp": when(row.created_at), "_at": row.created_at}


def _outbound(send: NudgeSend) -> dict:
    return {"message_id": send.provider_message_id or str(send.id), "direction": "out",
            "type": "template", "body": None, "button_id": None, "template_name": send.template,
            "status": send.delivery_status or send.status, "error": send.error,
            "nudge_stage": send.stage, "timestamp": when(send.sent_at), "_at": send.sent_at}


@router.get("/customers/{ref}/messages")
async def customer_messages(ref: str, created_from: str | None = Query(None, alias="from"),
                            created_to: str | None = Query(None, alias="to"),
                            limit: int = Query(100, ge=1, le=MAX_LIMIT),
                            offset: int = Query(0, ge=0), cursor: str | None = None,
                            session: AsyncSession = Depends(get_session)) -> dict:
    """The customer's WhatsApp messages to the bot (text, button taps,
    locations), and the nudges sent to them, oldest first.

    The bot's own replies in the chat are not stored, so they are not here;
    the nudges are, with WhatsApp's delivery status."""
    offset = start_at(offset, cursor)
    c = await _customer(session, ref)
    start, end = moment(created_from, "from"), moment(created_to, "to", end=True)
    number = normalise_phone(c.whatsapp_number)
    inbound = select(InboundMessage).where(InboundMessage.whatsapp_number == number)
    nudges = select(NudgeSend).where(NudgeSend.customer_id == c.id)
    if start is not None:
        inbound = inbound.where(InboundMessage.created_at >= start)
        nudges = nudges.where(NudgeSend.sent_at >= start)
    if end is not None:
        inbound = inbound.where(InboundMessage.created_at <= end)
        nudges = nudges.where(NudgeSend.sent_at <= end)
    items = [_inbound(r) for r in (await session.execute(inbound)).scalars()]
    items += [_outbound(s) for s in (await session.execute(nudges)).scalars()]
    items.sort(key=lambda m: _aware(m["_at"]) or datetime.min.replace(tzinfo=timezone.utc))
    for item in items:
        item.pop("_at")
    chunk = items[offset:offset + limit]
    return {**page(chunk, len(items), limit, offset), "customer_id": str(c.id)}


def _sequence_status(c: Customer, lead: NudgeLead | None) -> str:
    if c.nudges_opted_out_at:
        return "opted_out"
    if lead is None:
        return "not_started"
    if lead.bucket == "dead":
        return "completed"
    if lead.bucket:
        return lead.bucket                      # no_response, later or no
    return "watching_stage"


@router.get("/customers/{ref}/retarget-state")
async def retarget_state(ref: str, session: AsyncSession = Depends(get_session)) -> dict:
    """Where the customer is in the retargeting: the stage being watched and
    whether its message went, or the follow-up sequence they are in (No
    response, Later, No), what went last and what is due next.

    "No response" is a sequence, not a stage: their stage stays as it was."""
    c = await _customer(session, ref)
    lead = (await session.execute(select(NudgeLead).where(
        NudgeLead.customer_id == c.id))).scalar_one_or_none()
    last = (await session.execute(select(NudgeSend).where(NudgeSend.customer_id == c.id)
                                  .order_by(NudgeSend.sent_at.desc()).limit(1))).scalar_one_or_none()
    cfg = await nudge_config.load(session)
    stamps = c.stage_timestamps or {}
    paid = await _really_paid(session, c)
    return {"data": {
        "customer_id": str(c.id),
        "current_stage": funnel.shown_stage(c.lead_stage, paid),
        "order_step": funnel.order_step(c.lead_stage, paid),
        "stage_entered_at": _stamp(stamps.get(c.lead_stage)),
        "nudges_enabled": cfg.enabled,
        "sequence_status": _sequence_status(c, lead),
        "watched_stage": lead.stage if lead else None,
        "watched_stage_entered_at": when(lead.stage_entered_at) if lead else None,
        "stage_message_sent_at": when(lead.stage_sent_at) if lead else None,
        "sequence": lead.bucket if lead else None,
        "sequence_label": (nudge_config.BUCKETS.get(lead.bucket, "Ended")
                           if lead and lead.bucket else None),
        "sequence_from_stage": lead.bucket_from if lead else None,
        "sequence_entered_at": when(lead.bucket_at) if lead else None,
        "sequence_messages_sent": lead.attempts if lead else 0,
        "last_nudge_template": last.template if last else None,
        "last_nudge_at": when(last.sent_at) if last else None,
        "last_nudge_status": (last.delivery_status or last.status) if last else None,
        "next_nudge_due_at": when(lead.next_due_at) if lead else None,
        "waiting_because": lead.waiting if lead else None,
        "last_reply": lead.last_reply if lead else None,
        "last_reply_at": when(lead.last_reply_at) if lead else None,
        "opted_out": bool(c.nudges_opted_out_at),
        "opted_out_at": when(c.nudges_opted_out_at),
    }}


# --- retargeting --------------------------------------------------------------------------------
async def _approved(name: str | None) -> bool | None:
    if not name:
        return None
    try:
        return await nudge_messages.approved(name)
    except Exception:  # noqa: BLE001 - WhatsApp's template list could not be read
        return None


@router.get("/nudges/rules")
async def nudge_rules(session: AsyncSession = Depends(get_session)) -> dict:
    """The Nudges page's rules: per stage, how long to wait and which message
    goes; then, for customers who did not answer, tapped Later or tapped No,
    the follow-up sequence. Messages only go inside the send hours."""
    cfg = await nudge_config.load(session)
    rules = [{"stage": r.stage, "active": r.active, "wait_hours": r.wait_hours,
              "template_name": r.message, "template_approved": await _approved(r.message),
              "no_response_after_hours": r.no_response_hours,
              "no_response_moves_to": "no_response" if r.no_response_hours else None}
             for r in cfg.rules]
    sequences = []
    for bucket, seq in cfg.sequences.items():
        sequences.append({
            "sequence": str(bucket), "label": nudge_config.BUCKETS.get(bucket, str(bucket)),
            "active": seq.active, "first_after": seq.first_after, "first_unit": seq.first_unit,
            "first_template": seq.first_message, "follow_up_template": seq.follow_up_message,
            "phases": [{"every_days": p.every_days, "times": p.times} for p in seq.phases],
            "ends_after_days": seq.dead_after_days, "ends_after_messages": seq.dead_after_messages,
            "reply_text": seq.reply or None, "timeline": seq.timeline(),
        })
    return {"data": {"nudges_enabled": cfg.enabled,
                     "send_window": {"from_hour": cfg.send_from, "to_hour": cfg.send_to,
                                     "timezone": cfg.timezone},
                     "rules": rules, "sequences": sequences}}


@router.get("/nudges/templates")
async def nudge_templates(session: AsyncSession = Depends(get_session)) -> dict:
    """The WhatsApp messages the rules can send: text with its {name}, {dish},
    {slot}, {area}... placeholders, buttons, whether WhatsApp approved it,
    and where it is used."""
    cfg = await nudge_config.load(session)
    data = [{"name": m.name, "title": m.title, "text": m.text, "placeholders": list(m.fields),
             "buttons": list(m.button_labels), "source": m.source,
             "approved": await _approved(m.name), "used_by": cfg.uses(m.name),
             "created_at": when(m.created_at)} for m in cfg.messages]
    return {"data": data, "total": len(data)}


@router.get("/nudges/sends")
async def nudge_sends(customer_ref: str | None = Query(None, alias="customer"),
                      stage: str | None = None, template: str | None = None,
                      send_status: str | None = Query(None, alias="status"),
                      created_from: str | None = Query(None, alias="from"),
                      created_to: str | None = Query(None, alias="to"),
                      updated_since: str | None = None,
                      limit: int = Query(100, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0),
                      cursor: str | None = None,
                      session: AsyncSession = Depends(get_session)) -> dict:
    """Every nudge: to whom, at which stage, which message, whether it went
    and WhatsApp's delivery status, the button they tapped, and the order they
    paid for within 30 days after it (recovered). Newest first; oldest change
    first with updated_since (delivery statuses arrive later)."""
    offset = start_at(offset, cursor)
    where = []
    if customer_ref:
        where.append(NudgeSend.customer_id == (await _customer(session, customer_ref)).id)
    if stage:
        where.append(NudgeSend.stage == _stage(stage))
    if template:
        where.append(NudgeSend.template == template.strip())
    if send_status:
        where.append(NudgeSend.status == send_status.strip().lower())
    start, end = moment(created_from, "from"), moment(created_to, "to", end=True)
    if start is not None:
        where.append(NudgeSend.sent_at >= start)
    if end is not None:
        where.append(NudgeSend.sent_at <= end)
    since = moment(updated_since, "updated_since")
    if since is not None:
        where.append(NudgeSend.updated_at >= since)
    ordering = ((NudgeSend.updated_at.asc(), NudgeSend.id) if since is not None
                else (NudgeSend.sent_at.desc(), NudgeSend.id))
    total = await session.scalar(select(func.count()).select_from(NudgeSend).where(*where)) or 0
    rows = list((await session.execute(select(NudgeSend).where(*where).order_by(*ordering)
                                       .limit(limit).offset(offset))).scalars())
    ids = {r.customer_id for r in rows}
    phones = dict((await session.execute(select(Customer.id, Customer.whatsapp_number)
                                         .where(Customer.id.in_(ids)))).all()) if ids else {}
    paid = (await session.execute(
        select(Order.customer_id, Order.order_number, Order.paid_at)
        .where(Order.customer_id.in_(ids), Order.paid_at.is_not(None),
               Order.payment_status.in_([str(PaymentStatus.PAID), str(PaymentStatus.REFUNDED)]))
        .order_by(Order.paid_at))).all() if ids else []

    def recovered(send: NudgeSend) -> dict | None:
        sent = _aware(send.sent_at)
        for customer_id, number, paid_at in paid:
            paid_at = _aware(paid_at)
            if customer_id == send.customer_id and paid_at > sent:
                hours = (paid_at - sent).total_seconds() / 3600
                if hours <= RECOVERY_DAYS * 24:
                    return {"order_number": number, "paid_at": when(paid_at),
                            "hours_after": round(hours, 1)}
                return None
        return None

    data = []
    for r in rows:
        back = recovered(r) if r.status == "sent" else None
        data.append({
            "id": str(r.id), "customer_id": str(r.customer_id), "phone": phones.get(r.customer_id),
            "stage_at_send": r.stage, "kind": r.kind,
            "sequence": None if r.kind == "stage" else r.kind, "attempt": r.attempt,
            "template_name": r.template, "status": r.status, "error": r.error,
            "sent_at": when(r.sent_at), "provider_message_id": r.provider_message_id,
            "delivery_status": r.delivery_status, "delivery_at": when(r.delivery_at),
            "reply": r.reply, "replied_at": when(r.replied_at),
            "recovered": back, "order_number": back["order_number"] if back else None,
            "converted_within_hours": back["hours_after"] if back else None,
            "updated_at": when(r.updated_at),
        })
    return page(data, total, limit, offset)


# --- offers ---------------------------------------------------------------------------------------
async def _offers_out(session: AsyncSession, rows: list[Promotion]) -> list[dict]:
    use = await promotions.usage(session, [p.id for p in rows])
    kitchens = await _kitchen_codes(session, [p.outlet_id for p in rows])
    today = await promotions.local_today(session)
    out = []
    for p in rows:
        u = use.get(p.id) or promotions.Usage()
        out.append({
            "id": str(p.id), "code": p.code, "title": p.title, "tag": p.tag,
            "description": p.description,
            "discount_type": p.discount_type,        # percent | flat | free_delivery
            "value": _money(p.discount_value), "max_discount": _money(p.max_discount),
            "min_order": _money(p.min_order), "currency": _currency(),
            "total_uses_limit": p.usage_limit, "uses_per_customer": p.per_customer_limit,
            "first_order_only": p.first_order_only,
            "kitchen_code": kitchens.get(p.outlet_id, (None,))[0] if p.outlet_id else None,
            "starts_on": p.starts_on.isoformat() if p.starts_on else None,
            "ends_on": p.ends_on.isoformat() if p.ends_on else None,
            "placement": p.placement, "is_active": p.is_active,
            "status": promotions.status(p, today=today, used=u.used),
            "used_count": u.used, "paid_uses": u.paid, "held_uses": u.held,
            "discount_given": _money(u.discount_given), "revenue": _money(u.revenue),
            "created_at": when(p.created_at), "updated_at": when(p.updated_at),
        })
    return out


async def _offer(session: AsyncSession, ref: str) -> Promotion:
    pid = _is_uuid(ref)
    query = (select(Promotion).where(Promotion.id == pid) if pid is not None
             else select(Promotion).where(Promotion.code == promotions.normalize_code(ref)))
    found = (await session.execute(query)).scalar_one_or_none()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No offer with that id or code.")
    return found


@router.get("/offers")
async def offers(offer_status: str = Query("all", alias="status"),
                 updated_since: str | None = None,
                 session: AsyncSession = Depends(get_session)) -> dict:
    """Every coupon code (Offers page) with its rules and how often it was
    used: used_count is paid orders plus unpaid ones whose payment link is
    still open, as the code's limit counts them.

    status: all (the default), or live, scheduled, expired, paused, used_up."""
    wanted = (offer_status or "all").strip().lower()
    if wanted not in ("all", *promotions.STATUS_LABELS):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "status: one of all, " + ", ".join(promotions.STATUS_LABELS))
    query = select(Promotion).order_by(Promotion.display_order, Promotion.created_at)
    since = moment(updated_since, "updated_since")
    if since is not None:
        query = query.where(Promotion.updated_at >= since)
    data = await _offers_out(session, list((await session.execute(query)).scalars()))
    if wanted != "all":
        data = [o for o in data if o["status"] == wanted]
    return {"data": data, "total": len(data)}


@router.get("/offers/{ref}")
async def offer(ref: str, session: AsyncSession = Depends(get_session)) -> dict:
    return {"data": (await _offers_out(session, [await _offer(session, ref)]))[0]}


def _redemption_state(order: Order, now: datetime) -> str:
    if order.payment_status == PaymentStatus.PAID:
        return "counted"
    if order.payment_status == PaymentStatus.REFUNDED:
        return "refunded"
    expires = _aware(order.payment_link_expires_at)
    if (order.payment_status == PaymentStatus.LINK_SENT and order.stage == OrderStage.PENDING_PAYMENT
            and expires is not None and expires > now):
        return "held"
    return "released"


@router.get("/offers/{ref}/redemptions")
async def offer_redemptions(ref: str, created_from: str | None = Query(None, alias="from"),
                            created_to: str | None = Query(None, alias="to"),
                            limit: int = Query(100, ge=1, le=MAX_LIMIT),
                            offset: int = Query(0, ge=0), cursor: str | None = None,
                            session: AsyncSession = Depends(get_session)) -> dict:
    """Every order the code was applied to, newest first. state: counted
    (paid), held (payment link still open), released (not paid in time,
    the use was given back) or refunded."""
    offset = start_at(offset, cursor)
    promo = await _offer(session, ref)
    where = [Order.promotion_id == promo.id]
    start, end = moment(created_from, "from"), moment(created_to, "to", end=True)
    redeemed = func.coalesce(Order.paid_at, Order.created_at)
    if start is not None:
        where.append(redeemed >= start)
    if end is not None:
        where.append(redeemed <= end)
    total = await session.scalar(select(func.count()).select_from(Order).where(*where)) or 0
    rows = list((await session.execute(select(Order).where(*where)
                                       .order_by(redeemed.desc(), Order.order_number)
                                       .limit(limit).offset(offset))).scalars())
    kitchens = await _kitchen_codes(session, [o.outlet_id for o in rows])
    phones = dict((await session.execute(select(Customer.id, Customer.whatsapp_number).where(
        Customer.id.in_({o.customer_id for o in rows})))).all()) if rows else {}
    now = datetime.now(timezone.utc)
    data = [{
        "order_number": o.order_number, "customer_id": str(o.customer_id),
        "phone": phones.get(o.customer_id), "code": o.promo_code,
        "state": _redemption_state(o, now),
        "redeemed_at": when(o.paid_at or o.created_at),
        "discount_amount": _money(Decimal(str(o.discount or 0))
                                  - Decimal(str(o.loyalty_discount or 0))),
        "order_subtotal": _money(o.dish_total), "order_total": _money(o.total),
        "kitchen_code": kitchens.get(o.outlet_id, (None,))[0] if o.outlet_id else None,
        "stage": o.stage, "payment_status": str(o.payment_status),
    } for o in rows]
    return {**page(data, total, limit, offset), "offer_id": str(promo.id), "code": promo.code}


# --- payouts --------------------------------------------------------------------------------------
@router.get("/payouts/split")
async def payout_split(session: AsyncSession = Depends(get_session)) -> dict:
    """The kitchen partner's percentage of the food, and Shero's (the rest):
    one for every kitchen, or a kitchen's own while same_for_all is false."""
    split = await payouts.settings(session)
    kitchens = await _kitchen_codes(session, list(split.kitchens))
    own = [{"kitchen_code": kitchens.get(k, (None,))[0], "kitchen_name": kitchens.get(k, (None, None))[1],
            "kitchen_percent": f"{v:.2f}", "shero_percent": f"{Decimal(100) - v:.2f}"}
           for k, v in split.kitchens.items() if k in kitchens]
    return {"data": {"same_for_all": split.same_for_all,
                     "kitchen_percent": f"{split.kitchen_percent:.2f}",
                     "shero_percent": f"{split.shero_percent:.2f}",
                     "per_kitchen": own if not split.same_for_all else [],
                     "basis": "The kitchen gets its percentage of the food (the dishes). Shero "
                              "gets what the customer paid, less the kitchen's amount and the "
                              "delivery, fees and tax passed on, so coupons and points come out "
                              "of Shero's part. A cancelled or refunded order gives the kitchen "
                              "nothing. Every order uses today's percentages."}}


async def _payout_view(session: AsyncSession, period: str | None, start: str | None,
                       end: str | None, kitchen: str | None):
    # The Payouts page's own periods and dates, so the totals match it.
    from app.admin.routes import payouts as page_

    key = PERIOD_ALIASES.get((period or "this_month").strip().lower(),
                             (period or "this_month").strip().lower())
    if key not in page_.PERIODS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "period: one of this_month, last_month, last_30_days, this_year, "
                            "all, custom (with from and to)")
    if key == "custom":
        for name, value in (("from", start), ("to", end)):
            if value and page_._date(value) is None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                    f"{name}: a date, 2026-12-04")
    kitchens = list((await session.execute(select(Outlet).order_by(Outlet.name))).scalars())
    zone = page_._zone(kitchens)
    span = page_._period(key, start, end, zone)
    kitchen_id = await _kitchen_id(session, kitchen)
    split = await payouts.settings(session)
    rows = await payouts.orders_between(session, span["start_utc"], span["end_utc"], kitchen_id)
    return ({k.id: k for k in kitchens}, span, zone, split,
            await payouts.splits(session, rows, split))


def _span(span: dict, zone) -> dict:
    return {"period": span["key"], "label": span["label"],
            "from": span["start"].isoformat() if span["start"] else None,
            "to": span["end"].isoformat() if span["end"] else None,
            "timezone": str(zone), "basis": "the date the customer paid"}


@router.get("/payouts/summary")
async def payout_summary(period: str | None = None, start: str | None = Query(None, alias="from"),
                         end: str | None = Query(None, alias="to"), kitchen: str | None = None,
                         session: AsyncSession = Depends(get_session)) -> dict:
    """The Payouts page's totals for a period (by the date the customer paid,
    in the kitchens' own time zone), all kitchens or one, and per kitchen.

    period: this_month (the default), last_month, last_30_days, this_year,
    all, or custom with from and to (dates)."""
    kitchens, span, zone, split, items = await _payout_view(session, period, start, end, kitchen)
    total = payouts.totals(items)
    per = payouts.by_kitchen(items)

    def amounts(t: payouts.Totals) -> dict:
        return {"order_count": t.orders, "customers_paid_total": _money(t.paid),
                "refunded_total": _money(t.refunded), "food_total": _money(t.food),
                "discounts_total": _money(t.discounts),
                "delivery_fees_tax_total": _money(t.passed_on),
                "kitchen_payout_total": _money(t.kitchen), "shero_share_total": _money(t.shero)}

    by_kitchen = []
    for outlet_id, t in sorted(per.items(), key=lambda kv: -kv[1].kitchen):
        k = kitchens.get(outlet_id)
        by_kitchen.append({"kitchen_code": k.code if k else None,
                           "kitchen_name": k.name if k else None,
                           "kitchen_percent": f"{split.percent_for(outlet_id):.2f}", **amounts(t)})
    return {"data": {**_span(span, zone), **amounts(total), "currency": _currency(),
                     "same_for_all": split.same_for_all,
                     "kitchen_percent": f"{split.kitchen_percent:.2f}",
                     "shero_percent": f"{split.shero_percent:.2f}",
                     "by_kitchen": by_kitchen}}


@router.get("/payouts/orders")
async def payout_orders(period: str | None = None, start: str | None = Query(None, alias="from"),
                        end: str | None = Query(None, alias="to"), kitchen: str | None = None,
                        limit: int = Query(100, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0),
                        cursor: str | None = None,
                        session: AsyncSession = Depends(get_session)) -> dict:
    """Each paid order in the period with what its kitchen and Shero get,
    newest payment first (the Payouts page's list and CSV)."""
    offset = start_at(offset, cursor)
    kitchens, span, zone, _split, items = await _payout_view(session, period, start, end, kitchen)
    chunk = items[offset:offset + limit]
    data = []
    for s in chunk:
        o, k = s.order, kitchens.get(s.outlet_id)
        data.append({
            "order_number": o.order_number, "paid_at": when(o.paid_at),
            "kitchen_code": k.code if k else None, "kitchen_name": k.name if k else None,
            "stage": o.stage, "payment_status": str(o.payment_status), "cancelled": s.cancelled,
            "food_subtotal": _money(s.food), "discounts": _money(s.discounts),
            "coupon_code": o.promo_code,
            "delivery_fees_tax": _money(s.passed_on), "customer_paid": _money(s.paid),
            "refunded": _money(s.refunded), "kitchen_percent": f"{s.percent:.2f}",
            "kitchen_amount": _money(s.kitchen), "shero_amount": _money(s.shero),
        })
    return {**page(data, len(items), limit, offset), **_span(span, zone),
            "currency": _currency()}

