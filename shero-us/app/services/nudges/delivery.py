"""Delivery and read receipts for nudges, so the page can show a message
as delivered or read and not only sent.

Gallabox posts a status event to the same webhook as inbound messages when
"Message.WA.Status.*" events are switched on in its Settings > Webhooks. The
send stored Gallabox's message id (nudge_sends.provider_message_id); a
receipt naming that id updates the send's delivery status. Receipts for
anything else - order updates, the bot's replies - are ignored.

Gallabox does not publish the payload's exact shape, so the id and status are
looked for where WhatsApp providers put them, and a receipt that cannot be
read is logged by its keys (never its content) so it can be matched up.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import NudgeSend
from app.services.nudges import crm

log = get_logger(__name__)

# Provider words -> ours, in the order a message moves through them.
# "queued" / "accepted": Gallabox's word before WhatsApp's "sent" (15 Dec 2026).
STATUSES = {"queued": "sent", "accepted": "sent", "enqueued": "sent",
            "sent": "sent", "delivered": "delivered", "read": "read", "seen": "read",
            "failed": "failed", "undelivered": "failed", "rejected": "failed", "error": "failed"}
RANK = {"sent": 1, "delivered": 2, "read": 3, "failed": 4}


def _places(body: dict) -> list[dict]:
    """The parts of a payload a status and an id may sit in."""
    places = [body]
    for key in ("data", "message", "whatsapp", "payload"):
        value = body.get(key)
        if isinstance(value, dict):
            places.append(value)
    statuses = body.get("statuses")
    if not isinstance(statuses, list) and isinstance(body.get("whatsapp"), dict):
        statuses = body["whatsapp"].get("statuses")
    if isinstance(statuses, list) and statuses and isinstance(statuses[0], dict):
        places.insert(0, statuses[0])
    return places


def read(body: dict) -> tuple[str | None, str | None]:
    """(message id, our status) from a receipt, as far as it can be read."""
    message_id = status = None
    for place in _places(body):
        if message_id is None:
            for name in ("messageId", "message_id", "id", "wamid", "_id"):
                if place.get(name):
                    message_id = str(place[name])
                    break
        if status is None:
            raw = str(place.get("status") or place.get("messageStatus") or "").strip().lower()
            status = STATUSES.get(raw)
    return message_id, status


def error_of(body: dict) -> str | None:
    """Why WhatsApp did not deliver, from a failed receipt: its first error's
    code and title (WhatsApp's own words, e.g. "131049 This message was not
    delivered to maintain healthy ecosystem engagement"). None if it names none."""
    for place in _places(body):
        errors = place.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            e = errors[0]
            code = e.get("code") or ""
            words = (e.get("title") or e.get("message")
                     or (e.get("error_data") or {}).get("details") or "")
            text = " ".join(str(p) for p in (code, words) if p).strip()
            return text[:500] or None
    return None


def is_status_event(event_name: str, body: dict) -> bool:
    name = (event_name or "").lower()
    if "status" in name:
        return True
    return isinstance(body.get("statuses"), list)


async def record(session: AsyncSession, body: dict) -> bool:
    message_id, status = read(body)
    if not message_id or not status:
        # The status word and the id's shape (never the id, number or text),
        # so an unknown word can be added to STATUSES (15 Dec 2026: the
        # Message.WA.Status.* events were switched on and 55 in 3 minutes
        # were unreadable).
        raw = body.get("status")
        log.info("delivery_status_unreadable", body_keys=sorted(body.keys()),
                 status_value=(str(raw)[:30] if not isinstance(raw, (dict, list))
                               else f"<{type(raw).__name__}: {sorted(raw)[:6] if isinstance(raw, dict) else len(raw)}>"),
                 has_id=bool(message_id))
        return False
    send = (await session.execute(select(NudgeSend).where(
        NudgeSend.provider_message_id == message_id))).scalar_one_or_none()
    if send is None:
        return False             # not a nudge: an order update or a bot reply
    # Receipts can arrive out of order: "read" is not undone by a late "delivered".
    if RANK.get(status, 0) <= RANK.get(send.delivery_status or "", 0) and status != "failed":
        return True
    send.delivery_status = status
    send.delivery_at = datetime.now(timezone.utc)
    if status == "failed":
        # Shown on Nudges > Sent messages under "Not delivered".
        send.error = error_of(body) or send.error
    await session.flush()
    log.info("nudge_delivery_status", send_id=str(send.id), status=status)
    await crm.message_delivered(send)          # its Nudge Messages record, if filed
    return True
