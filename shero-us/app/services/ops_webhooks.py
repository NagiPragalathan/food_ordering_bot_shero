"""The status webhook: a signed POST to the other system's address for every
order event, so it never has to poll.

    order.stage_changed   any stage change, whoever made it: payment, the
                          kitchen alert, the Ops API, the admin, Uber's courier
    order.refunded        a refund through the Ops API (the stage may not move)
    order.kitchen_changed the order moved to another kitchen (/reassign)
    order.feedback        the customer's rating came in, or their comment
    ping                  the Settings page's "Send a test"

SMO India's CRM also gets its customers' events (CUSTOMER_EVENTS_FOR; SMO
US's webhook, Shero USA's, gets order events only):

    customer.created         a new number messaged the bot
    customer.stage_changed   their funnel stage moved (Details Captured...)
    customer.name_captured   they gave their name
    message.received         they sent a message (text, a button, a location)
    nudge.sent               a retargeting message went to them
    offer.redeemed           an order they paid for used a coupon code

These carry {customer_id, phone, data} and the customer as GET
/api/v1/customers/<id> gives it; each customer's events go in order.

Each is written to the outbox (models/ops_webhook.OpsWebhook) in the same
transaction as the change, and sent by the `ops_webhooks` job every 20 seconds,
in order for each order. The body carries the order as GET /api/v1/orders/<n>
gives it at the moment of sending.

Signed like Stripe's: X-Shero-Timestamp is the Unix time, X-Shero-Signature is
"sha256=" + the hex HMAC-SHA256 of "<timestamp>.<raw body>" with the secret.
X-Shero-Event names the event and X-Shero-Delivery is its id: the same id on a
retry, so the receiver can ignore one it already has.

No answer, a 5xx, 408 or 429 is tried again after 1, 2, 5, 10, 30, 60, 120 and
240 minutes, then every 6 hours, for 3 days; any other 4xx is not, and shows on
the Settings page with a Retry button. Nothing is queued while the address or
the secret is not set.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import object_session

from app.core import tenants
from app.core.config import is_unset, settings
from app.core.logging import get_logger
from app.db.models import Order, OrderStage
from app.db.models.ops_webhook import HOOK_FAILED, HOOK_PENDING, HOOK_SENT, OpsWebhook

log = get_logger(__name__)

STAGE_CHANGED, REFUNDED, KITCHEN_CHANGED, FEEDBACK, PING = (
    "order.stage_changed", "order.refunded", "order.kitchen_changed", "order.feedback", "ping")
(CUSTOMER_CREATED, CUSTOMER_STAGE_CHANGED, CUSTOMER_NAME_CAPTURED, MESSAGE_RECEIVED, NUDGE_SENT,
 OFFER_REDEEMED) = ("customer.created", "customer.stage_changed", "customer.name_captured",
                    "message.received", "nudge.sent", "offer.redeemed")
CUSTOMER_EVENTS = frozenset({CUSTOMER_CREATED, CUSTOMER_STAGE_CHANGED, CUSTOMER_NAME_CAPTURED,
                             MESSAGE_RECEIVED, NUDGE_SENT, OFFER_REDEEMED})
# The businesses whose webhook gets customer events: SMO India, for its CRM.
CUSTOMER_EVENTS_FOR = frozenset(t.key for t in tenants.ALL if t.own_crm)
# A customer's events share an outbox key, so they go in order like an order's.
CUSTOMER_KEY = "cus_"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
BACKOFF_MINUTES = (1, 2, 5, 10, 30, 60, 120, 240)
GIVE_UP_AFTER = timedelta(days=3)
TRY_AGAIN = {408, 429}
BATCH = 50
USER_AGENT = "Shero-Webhooks/1"


def connected() -> bool:
    """The address and the signing secret are both set."""
    return not (is_unset(settings.ops_webhook_url) or is_unset(settings.ops_webhook_secret))


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """X-Shero-Signature for `body` sent at `timestamp`."""
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def _when(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# --- queueing ---------------------------------------------------------------------------------
def queue(session, order_number: str, event: str, data: dict) -> OpsWebhook | None:
    """Add one event to the outbox (nothing while the webhook is not set up)."""
    if not connected():
        return None
    now = datetime.now(timezone.utc)
    row = OpsWebhook(id=uuid.uuid4(), event=event, order_number=order_number,
                     payload={**data, "occurred_at": _when(now)}, queued_at=now,
                     status=HOOK_PENDING, attempts=0, next_attempt_at=now)
    session.add(row)
    log.info("ops_webhook_queued", ops_event=event, order_number=order_number)
    return row


def stage_changed(order: Order, stage: OrderStage, previous: str | None) -> None:
    """From services/orders.set_stage, for every real change."""
    session = object_session(order)
    if session is None or not connected():
        return
    queue(session, order.order_number, STAGE_CHANGED,
          {"stage": str(stage), "previous_stage": previous})


def refunded(session, order: Order, amount, reason: str | None) -> None:
    queue(session, order.order_number, REFUNDED,
          {"stage": order.stage, "amount": f"{amount:.2f}", "reason": reason,
           "refund_amount": f"{order.refund_amount or 0:.2f}"})


def kitchen_changed(session, order: Order, old_code: str | None, new_code: str) -> None:
    queue(session, order.order_number, KITCHEN_CHANGED,
          {"stage": order.stage, "previous_kitchen_code": old_code, "kitchen_code": new_code})


def feedback(session, order: Order) -> None:
    """The rating arrived, or the comment after it (handlers/feedback.py)."""
    queue(session, order.order_number, FEEDBACK,
          {"stage": order.stage, "feedback": order.feedback_rating,
           "feedback_comment": order.feedback_comment})


def customer_event(session, customer, event: str, data: dict | None = None) -> None:
    """Queue one of the customer events (nothing for a business without
    them, or while the webhook is not set up)."""
    if (session is None or customer is None or customer.id is None
            or tenants.current().key not in CUSTOMER_EVENTS_FOR or not connected()):
        return
    queue(session, f"{CUSTOMER_KEY}{uuid.UUID(str(customer.id)).hex}", event,
          {"customer_id": str(customer.id), "phone": customer.whatsapp_number,
           "data": data or {}})


def customer_stage_changed(customer, stage: str, previous: str | None) -> None:
    """From services/customers.record_stage, for every real change."""
    customer_event(object_session(customer), customer, CUSTOMER_STAGE_CHANGED,
                   {"stage": str(stage), "previous_stage": previous})


# --- sending ----------------------------------------------------------------------------------
class _Retry(Exception):
    def __init__(self, message: str, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


class _Refused(_Retry):
    pass


async def _body(session: AsyncSession, row: OpsWebhook) -> dict:
    from app.api.routes import integration          # the API's own order shape

    if row.event in CUSTOMER_EVENTS:
        from app.api.routes import integration_crm    # the API's own customer shape
        from app.db.models import Customer

        body = {"id": str(row.id), "event": row.event, "business": tenants.current().key,
                **(row.payload or {})}
        found = await session.get(Customer, uuid.UUID(str(body.get("customer_id"))))
        body["customer"] = (await integration_crm.customers_out(session, [found]))[0] if found else None
        return body
    body = {"id": str(row.id), "event": row.event, "business": tenants.current().key,
            "order_number": row.order_number, **(row.payload or {})}
    if row.event != PING:
        order = (await session.execute(select(Order).where(
            Order.order_number == row.order_number))).scalar_one_or_none()
        body["order"] = (await integration.orders_out(session, [order]))[0] if order else None
    return body


async def post(row_id: str, event: str, body: dict) -> int:
    raw = json.dumps(body, separators=(",", ":"), default=str).encode()
    stamp = int(time.time())
    headers = {"content-type": "application/json", "user-agent": USER_AGENT,
               "x-shero-event": event, "x-shero-delivery": row_id,
               "x-shero-timestamp": str(stamp),
               "x-shero-signature": sign(settings.ops_webhook_secret, stamp, raw)}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.post(settings.ops_webhook_url, content=raw, headers=headers)
    except httpx.HTTPError as exc:
        raise _Retry(f"not reachable: {exc.__class__.__name__}: {exc}"[:250]) from exc
    if response.status_code < 300:
        return response.status_code
    reason = f"answered {response.status_code}: {response.text[:200]}"
    if 400 <= response.status_code < 500 and response.status_code not in TRY_AGAIN:
        raise _Refused(reason, response.status_code)
    raise _Retry(reason, response.status_code)


def _backoff(attempts: int) -> timedelta:
    minutes = BACKOFF_MINUTES[attempts - 1] if attempts <= len(BACKOFF_MINUTES) else 360
    return timedelta(minutes=minutes)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


async def flush(session: AsyncSession, *, now: datetime | None = None,
                limit: int = BATCH) -> dict:
    """Send what is due, oldest first. An order whose earlier event is waiting
    to be tried again waits too, so each order's events arrive in order."""
    counts = {"sent": 0, "retry": 0, "failed": 0}
    if not connected():
        return counts
    now = now or datetime.now(timezone.utc)
    rows = (await session.execute(
        select(OpsWebhook).where(OpsWebhook.status == HOOK_PENDING,
                                 OpsWebhook.next_attempt_at <= now)
        .order_by(OpsWebhook.queued_at).limit(limit))).scalars().all()
    waiting = set((await session.execute(
        select(OpsWebhook.order_number).where(OpsWebhook.status == HOOK_PENDING,
                                              OpsWebhook.next_attempt_at > now))).scalars())
    for row in rows:
        if row.order_number in waiting:
            continue
        row.attempts += 1
        try:
            code = await post(str(row.id), row.event, await _body(session, row))
        except _Refused as exc:
            row.status, row.next_attempt_at = HOOK_FAILED, None
            row.http_status, row.result = exc.http_status, str(exc)[:300]
            counts["failed"] += 1
            waiting.add(row.order_number)
            log.error("ops_webhook_refused", ops_event=row.event, order_number=row.order_number,
                      error=str(exc))
        except _Retry as exc:
            row.http_status, row.result = exc.http_status, str(exc)[:300]
            if now - _aware(row.queued_at) > GIVE_UP_AFTER:
                row.status, row.next_attempt_at = HOOK_FAILED, None
                counts["failed"] += 1
            else:
                row.next_attempt_at = now + _backoff(row.attempts)
                counts["retry"] += 1
            waiting.add(row.order_number)
            log.warning("ops_webhook_retry", ops_event=row.event, order_number=row.order_number,
                        attempts=row.attempts, error=str(exc))
        else:
            row.status, row.sent_at, row.http_status, row.result = HOOK_SENT, now, code, None
            counts["sent"] += 1
        await session.flush()
    if any(counts.values()):
        log.info("ops_webhooks_flushed", **counts)
    return counts


async def retry_failed(session: AsyncSession) -> int:
    """Put every refused or abandoned event back in the queue (Settings page)."""
    rows = (await session.execute(
        select(OpsWebhook).where(OpsWebhook.status == HOOK_FAILED))).scalars().all()
    now = datetime.now(timezone.utc)
    for row in rows:
        row.status, row.next_attempt_at, row.attempts = HOOK_PENDING, now, 0
    await session.flush()
    return len(rows)


async def send_test(session: AsyncSession) -> tuple[bool, str]:
    """The Settings page's "Send a test": a signed ping, sent now."""
    if not connected():
        return False, "Set the address and make a signing secret first."
    row_id = str(uuid.uuid4())
    try:
        code = await post(row_id, PING, {"id": row_id, "event": PING,
                                         "business": tenants.current().key,
                                         "occurred_at": _when(datetime.now(timezone.utc))})
    except _Retry as exc:
        return False, str(exc)
    return True, f"answered {code}"


@dataclass
class Status:
    connected: bool
    address: str
    secret_set: bool
    pending: int
    sent: int
    failed: int
    recent: list


async def status(session: AsyncSession, *, limit: int = 10) -> Status:
    counts = dict((await session.execute(
        select(OpsWebhook.status, func.count()).group_by(OpsWebhook.status))).all())
    recent = (await session.execute(
        select(OpsWebhook).order_by(OpsWebhook.queued_at.desc()).limit(limit))).scalars().all()
    return Status(connected=connected(),
                  address="" if is_unset(settings.ops_webhook_url) else settings.ops_webhook_url,
                  secret_set=not is_unset(settings.ops_webhook_secret),
                  pending=int(counts.get(HOOK_PENDING, 0)), sent=int(counts.get(HOOK_SENT, 0)),
                  failed=int(counts.get(HOOK_FAILED, 0)), recent=list(recent))
