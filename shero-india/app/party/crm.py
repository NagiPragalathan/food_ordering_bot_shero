"""Party Orders in DST India's own CRM (dst.shero.website).

Each party order is one lead in the CRM's "Party Orders" vertical, and never
SMO's: everyday ordering reaches the CRM on its own path, filed under SMO
(services/dst_crm.py, run by the smo.shero.us bot). Same WhatsApp number, two
bots, two verticals, never one lead for both.

The `party_crm` job sends an order whenever it has changed: the whole order as
it is now, to POST /api/integrations/party-orders/events. A send that fails is
made good by the next one, so the CRM never depends on seeing every step.

    the stage  -> the CRM's funnel stage (its Party Orders drop-off funnel:
                  newEnquiry ... converted) and its lead stage (NEW ... WON/LOST)
    paid       -> an Order in the CRM under Party Orders, with its dishes
    the rest   -> the lead's event type, date, guests, address, notes, the
                  next follow-up, the reminders sent, the customised quote

The CRM answers with its lead's id, kept on the order (crm_lead_id) so every
later send updates that same lead. Orders made while Party Orders is in Test
are marked as tests there.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import is_unset, settings
from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.party import config, orders, payments, reports
from app.party import content as c
from app.party.config import PartyConfig

log = get_logger(__name__)

EVENTS_PATH = "/api/integrations/party-orders/events"
HEALTH_PATH = "/api/integrations/party-orders/health"
# What the CRM side was written for (deploy/dst-crm-endpoint/party-orders).
VERSION = "2026-12-14.1"
EVENT = "party.sync"
TIMEOUT = httpx.Timeout(15.0, connect=10.0)
BATCH = 25
BACKOFF_MINUTES = (1, 2, 5, 10, 30, 60, 120, 240)
LONGEST_WAIT = timedelta(hours=6)

# Our stage -> the CRM's funnel stage. The CRM's Party Orders funnel counts a
# lead at every stage up to the one it is at (pipeline_stages.sortOrder), so
# these keys and their order are the CRM's own.
PIPELINE: dict[str, str] = {
    c.NEW: "newEnquiry",
    c.LINK_SENT: "detailsCaptured",
    c.DETAILS_PENDING: "detailsCaptured",
    c.LOCATION_PENDING: "detailsCaptured",
    c.MENU_VIEWED: "cuisineSelected",
    c.CART: "cartCreated",
    c.BULK_REVIEW: "cartCreated",
    c.EXECUTIVE: "cartCreated",
    c.QUOTE_SENT: "paymentLinkSent",
    c.PAYMENT_PENDING: "paymentLinkSent",
    c.CONFIRMED: "converted",
    c.DELIVERED: "converted",
}
NOT_SERVICEABLE, PAYMENT_ABANDONED = "notServiceable", "paymentAbandoned"

# Our stage -> the CRM lead's stage (its LeadStage). Closed without paying,
# a "No", or an opt-out is LOST.
LEAD_STAGE: dict[str, str] = {
    c.NEW: "NEW",
    c.LINK_SENT: "CONTACTED",
    c.DETAILS_PENDING: "CONTACTED",
    c.LOCATION_PENDING: "CONTACTED",
    c.MENU_VIEWED: "IN_DISCUSSION",
    c.CART: "IN_DISCUSSION",
    c.PAYMENT_PENDING: "IN_DISCUSSION",
    c.BULK_REVIEW: "QUOTATION",
    c.EXECUTIVE: "QUOTATION",
    c.QUOTE_SENT: "QUOTATION",
    c.CONFIRMED: "WON",
    c.DELIVERED: "WON",
}


def connected() -> bool:
    """SMO India's, with the CRM's address and key set (the same ones the
    ordering bot's CRM link uses: DST_CRM_API_URL, DST_CRM_API_TOKEN)."""
    return (tenants.current() == tenants.DST and not is_unset(settings.crm_api_url)
            and not is_unset(settings.crm_api_token))


# --- what the CRM is told ----------------------------------------------------------------
def pipeline_for(order: PartyOrder) -> str:
    if not order.is_paid:
        if order.serviceable is False:
            return NOT_SERVICEABLE
        if order.payment_status == payments.EXPIRED:
            return PAYMENT_ABANDONED
    return PIPELINE.get(order.stage, "newEnquiry")


def lead_stage_for(order: PartyOrder) -> str:
    if not order.is_paid and (order.closed_at is not None or order.opted_out
                              or order.response_tag == c.RESP_NO):
        return "LOST"
    return LEAD_STAGE.get(order.stage, "NEW")


def order_status_for(order: PartyOrder) -> str | None:
    """The CRM Order's status; None while there is no order (not paid)."""
    if not order.is_paid:
        return None
    if order.stage == c.DELIVERED or order.fulfilment == "delivered":
        return "DELIVERED"
    return "CONFIRMED"


def _money(value) -> str:
    return f"{Decimal(value or 0):.2f}"


def _when(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _items(order: PartyOrder) -> list[dict]:
    lines = []
    for line in order.items or []:
        if not isinstance(line, dict):
            continue
        quantity = int(line.get("quantity") or 0)
        rate = Decimal(str(line.get("unit_price") or 0))
        lines.append({"name": line.get("name") or "Dish", "sku": line.get("retailer_id"),
                      "quantity": quantity, "rate": _money(rate),
                      "amount": _money(rate * quantity)})
    return lines


def snapshot(order: PartyOrder, cfg: PartyConfig | None = None) -> dict:
    """The order as the CRM should have it now (no times of sending: an
    unchanged order has the same snapshot)."""
    courier = order.courier or {}
    test = bool(order.test_payment) or (cfg is not None and cfg.mode != config.LIVE)
    return {
        "customer": {
            "phone": order.whatsapp_number,
            "name": order.customer_name or order.profile_name,
            "email": order.email,
            "address": order.address,
            "pincode": order.postal_code,
        },
        "party_order": {
            "number": order.number,
            "source": order.source,
            "created_at": _when(order.created_at),
            "test": test,
            "stage": order.stage,
            "stage_label": c.STAGES.get(order.stage, order.stage),
            "stage_times": dict(order.stage_times or {}),
            "pipeline": pipeline_for(order),
            "lead_stage": lead_stage_for(order),
            "response": order.response_tag,
            "retarget": order.retarget_tag,
            "opted_out": bool(order.opted_out),
            "closed_at": _when(order.closed_at),
            "closed_reason": order.closed_reason,
            "event": {"type": order.event_type,
                      "date": order.event_date.isoformat() if order.event_date else None,
                      "guests": order.guest_count, "serving_time": order.serving_time},
            "where": {"address": order.address, "pincode": order.postal_code,
                      "latitude": order.latitude, "longitude": order.longitude,
                      "serviceable": order.serviceable, "kitchen": order.outlet_name},
            "items": _items(order),
            "special_instructions": order.special_instructions,
            "customisation": bool(order.customisation),
            "order_type": order.order_type,
            "bulk_reasons": list(order.bulk_reasons or []),
            "money": {"dish_total": _money(order.dish_total),
                      "delivery_fee": _money(order.delivery_fee), "tax": _money(order.tax),
                      "discount": _money(order.discount), "promo_code": order.promo_code,
                      "total": _money(order.total), "currency": order.currency},
            "quote": {"quoted_at": _when(order.quoted_at), "quoted_by": order.quoted_by,
                      "note": order.quote_note},
            "payment": {"status": order.payment_status,
                        "requested_at": _when(order.payment_requested_at),
                        "paid_at": _when(order.paid_at),
                        "amount_paid": _money(order.amount_paid) if order.amount_paid is not None
                        else None,
                        "reference": order.payment_id, "test": bool(order.test_payment)},
            "order_status": order_status_for(order),
            "team": {"needs_executive": bool(order.needs_executive),
                     "reason": order.executive_reason, "executive": order.executive_name,
                     "with_team": bool(order.with_team)},
            "fulfilment": order.fulfilment,
            "delivered_at": _when(order.delivered_at),
            "courier": {k: courier.get(k) for k in ("courier_name", "awb", "status", "tracking_url")
                        if courier.get(k)},
            "feedback": {"rating": order.feedback_rating, "text": order.feedback_text,
                         "save_for_reorder": order.save_consent},
            # Added 19 Dec 2026 (the owner's flow image), as the CSV has them:
            # when it is followed up next (the Later date, else the next
            # reminder or hand-over; None with no settings to read it from),
            # how many reminders went, and the customised quote they asked
            # for ("Masala Dosa (Large Tray) x 50; Diet: Veg; less spicy").
            "next_follow_up": (reports.next_follow_up(order, cfg) or None) if cfg is not None
            else None,
            "reminders_sent": reports.reminders_sent(order),
            "customisation_details": orders.custom_line(order) or None,
        },
    }


def fingerprint(snap: dict) -> str:
    return hashlib.sha256(json.dumps(snap, sort_keys=True, default=str).encode()).hexdigest()


# --- sending -------------------------------------------------------------------------------
class _Failed(Exception):
    pass


def _base_url() -> str:
    return settings.crm_api_url.rstrip("/")


def _headers() -> dict:
    return {"x-ordering-bot-token": settings.crm_api_token, "content-type": "application/json"}


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
        text = body.get("message") or body.get("error") or response.text
    except ValueError:
        text = response.text
    return f"CRM answered {response.status_code}: {str(text)[:300]}"


async def post(payload: dict) -> dict:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.post(_base_url() + EVENTS_PATH, json=payload,
                                         headers=_headers())
    except httpx.HTTPError as exc:
        raise _Failed(f"CRM not reachable: {exc.__class__.__name__}: {exc}"[:500]) from exc
    if response.status_code >= 300:
        raise _Failed(_reason(response)[:500])
    try:
        return response.json()
    except ValueError:
        return {}


def _wait(attempts: int) -> timedelta:
    if attempts <= len(BACKOFF_MINUTES):
        return timedelta(minutes=BACKOFF_MINUTES[attempts - 1])
    return LONGEST_WAIT


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


async def sync(session: AsyncSession, *, now: datetime | None = None,
               limit: int = BATCH) -> dict:
    """Send every party order that changed since the CRM last took it.
    A failed one waits (1 minute, then longer, up to 6 hours) and is tried
    again with whatever it is by then; nothing is ever given up."""
    counts = {"sent": 0, "failed": 0}
    if not connected():
        return counts
    now = now or datetime.now(timezone.utc)
    cfg = await config.load(session)
    rows = (await session.execute(
        select(PartyOrder)
        .where(or_(PartyOrder.crm_next_attempt_at.is_(None),
                   PartyOrder.crm_next_attempt_at <= now))
        .order_by(PartyOrder.created_at))).scalars().all()
    for order in rows:
        if counts["sent"] + counts["failed"] >= limit:
            break
        snap = snapshot(order, cfg)
        mark = fingerprint(snap)
        if mark == order.crm_fingerprint:
            continue
        payload = {"event": EVENT, "version": VERSION, "event_id": f"{order.number}:{mark[:16]}",
                   "occurred_at": now.isoformat(), "crm_lead_id": order.crm_lead_id, **snap}
        try:
            answer = await post(payload)
        except _Failed as exc:
            order.crm_attempts = (order.crm_attempts or 0) + 1
            order.crm_error = str(exc)[:500]
            order.crm_next_attempt_at = now + _wait(order.crm_attempts)
            counts["failed"] += 1
            log.warning("party_crm_send_failed", number=order.number,
                        attempts=order.crm_attempts, error=str(exc)[:200])
        else:
            order.crm_lead_id = str(answer.get("leadId") or order.crm_lead_id or "")[:64] or None
            order.crm_fingerprint, order.crm_synced_at = mark, now
            order.crm_attempts, order.crm_error, order.crm_next_attempt_at = 0, None, None
            counts["sent"] += 1
        await session.flush()
    if any(counts.values()):
        log.info("party_crm_synced", **counts)
    return counts


async def health() -> dict:
    """The CRM's own check of its Party Orders side. Never raises."""
    if not connected():
        return {"ok": False, "error": "Set DST_CRM_API_URL and DST_CRM_API_TOKEN first."}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.get(_base_url() + HEALTH_PATH, headers=_headers())
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"CRM not reachable: {exc.__class__.__name__}"}
    if response.status_code >= 300:
        return {"ok": False, "error": _reason(response)}
    try:
        return {"ok": True, **response.json()}
    except ValueError:
        return {"ok": False, "error": "CRM answered something that is not JSON"}


def status(order: PartyOrder) -> str:
    """One line for the team: is this order in the CRM."""
    if order.crm_error:
        return f"Not in the CRM yet: {order.crm_error[:160]}"
    synced = _aware(order.crm_synced_at)
    if synced is None:
        return "Not sent to the CRM yet"
    return f"In the CRM (updated {synced:%d %b %H:%M} UTC)"
