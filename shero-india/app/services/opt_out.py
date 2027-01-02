"""STOP means stop: no message from any flow after it (owner, 2 Jan 2027).

Customers kept getting nudges after they wrote STOP. Each flow kept its own
flag (nudges, Party Orders, SFT) and honoured STOP only inside itself; the
nudge one only if a nudge had gone out in the last 14 days and the chat was not
mid-order. Other flows (payment reminders, order updates, another business on
the same number) never looked at any of them. A customer who blocks or reports
us puts the WhatsApp number at risk.

Now, in one place:

* `intercept`: the webhook's first step for a message on any of our numbers.
  STOP (or Stop Messages, Stop promotions, Unsubscribe, Opt out...) records the
  number in every business's database, sets each flow's own opt-out flag too,
  and answers once: "Done... reply START". Nothing else sees the message.
  While the number is opted out, its messages reach no bot: they stay with the
  team in Gallabox. START (or Unstop, Subscribe) lifts it and says so.
* `blocked`: asked by the Gallabox client before every single send
  (integrations/gallabox/client.py `_send`). A number that said STOP gets
  nothing: no nudge, reminder, template, order update or reply, whatever flow
  or business sends it. The send raises `OptedOut` (an IntegrationError, so
  each flow's usual "not sent" handling applies) and is never retried.

Across all numbers on this server: whoever said STOP to one of our WhatsApp
numbers hears from none of them. The list is kept in memory (this app is one
process) and reloaded from the databases every few minutes.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.exceptions import IntegrationError
from app.core.logging import get_logger
from app.db.models import Customer, PartyOrder, SftLead, SnackSubscription, WhatsappOptOut

log = get_logger(__name__)

# Whole message only, after `clean`: "stop" opts out, "stop at 5pm?" does not.
# "stop promotions" is the opt-out button Meta adds to marketing templates;
# "stop messages" is on our older nudge templates.
STOP_WORDS = frozenset({
    "stop", "stop messages", "stop message", "stop all", "stop all messages",
    "stop promotions", "stop promotion", "stop sending", "stop sending messages",
    "stop msg", "stop msgs", "unsubscribe", "opt out", "optout",
    "dont message me", "do not message me", "dont send messages", "no more messages",
})
START_WORDS = frozenset({
    "start", "unstop", "subscribe", "resubscribe", "start messages", "resume",
    "resume messages", "opt in", "optin",
})
STOP_REPLY = ("Done - you won't get any more messages from us. "
              "If you change your mind, reply START.")
START_REPLY = "Welcome back! You'll get our messages again. Say Hi to order."

RELOAD_SECONDS = 300

_blocked: set[str] = set()
_loaded_at: float | None = None
_sending_anyway: ContextVar[bool] = ContextVar("opt_out_sending_anyway", default=False)


class OptedOut(IntegrationError):
    """The number said STOP: the message was not sent, and never will be."""

    def __init__(self, number: str) -> None:
        super().__init__("gallabox", f"not sent: ***{key(number)[-4:]} said STOP")

    @property
    def is_retryable(self) -> bool:
        return False


# -- words and numbers -------------------------------------------------------------
def clean(text: str | None) -> str:
    """Lower case, letters, digits and single spaces only ("STOP 🛑!" -> "stop")."""
    text = (text or "").lower().replace("\u2019", "").replace("'", "")
    text = "".join(ch if ch.isalnum() else " " for ch in text.replace("-", " "))
    return " ".join(text.split())


def is_stop(text: str | None) -> bool:
    return clean(text) in STOP_WORDS


def is_start(text: str | None) -> bool:
    return clean(text) in START_WORDS


def key(number: str | None) -> str:
    """The last 10 digits: every flow stores the number its own way (with or
    without the country code, a +, spaces), the last 10 are always there."""
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


# -- the send-time check -----------------------------------------------------------
async def blocked(number: str | None) -> bool:
    """True when nothing may be sent to `number` (it said STOP)."""
    found = key(number)
    if not found or _sending_anyway.get():
        return False
    if _loaded_at is None or time.monotonic() - _loaded_at > RELOAD_SECONDS:
        await _load()
    return found in _blocked


@contextmanager
def sending_anyway() -> Iterator[None]:
    """Only for the one answer to STOP / START itself."""
    token = _sending_anyway.set(True)
    try:
        yield
    finally:
        _sending_anyway.reset(token)


async def _load() -> None:
    """Every business's list, merged. A database that cannot be read keeps
    what is already known (and is logged): the sends carry on rather than all
    stop, and the next reload tries again."""
    global _loaded_at
    found: set[str] = set()
    read_any = False
    for tenant in tenants.enabled():
        try:
            with tenants.use(tenant):
                from app.db.session import session_scope

                async with session_scope() as session:
                    found.update((await session.execute(select(WhatsappOptOut.phone_key))).scalars())
            read_any = True
        except Exception as exc:  # noqa: BLE001 - logged; never stops a send path
            log.error("opt_outs_not_loaded", business=tenant.key, error=str(exc)[:200])
    if read_any:
        _blocked.clear()
        _blocked.update(found | _added_here)
    _loaded_at = time.monotonic()


# Numbers opted out in this process: kept even when a database write failed,
# so a reload never lets them through again.
_added_here: set[str] = set()


# -- recording STOP / START ----------------------------------------------------------
async def record_stop(session: AsyncSession, number: str, *, word: str = "",
                      channel_id: str = "") -> bool:
    """Opt the number out everywhere. True if it was not opted out before."""
    found = key(number)
    if not found:
        return False
    was = await blocked(number)
    _blocked.add(found)
    _added_here.add(found)
    now = datetime.now(timezone.utc)

    async def write(db: AsyncSession) -> None:
        exists = (await db.execute(select(WhatsappOptOut.id).where(
            WhatsappOptOut.phone_key == found))).scalar_one_or_none()
        if exists is None:
            db.add(WhatsappOptOut(phone_key=found, whatsapp_number=number[:20],
                                  word=clean(word)[:40], channel_id=(channel_id or "")[:64]))
        like = f"%{found}"
        # Each flow's own flag too: its pages show "Opted out" and its jobs
        # skip the number cleanly instead of trying and being refused.
        await db.execute(update(Customer).where(Customer.whatsapp_number.like(like),
                                                Customer.nudges_opted_out_at.is_(None))
                         .values(nudges_opted_out_at=now))
        await db.execute(update(PartyOrder).where(PartyOrder.whatsapp_number.like(like))
                         .values(opted_out=True))
        await db.execute(update(SftLead).where(SftLead.whatsapp_number.like(like))
                         .values(opted_out=True))
        await db.execute(update(SnackSubscription).where(
            SnackSubscription.whatsapp_number.like(like)).values(opted_out=True))
        await db.flush()

    await _everywhere(session, write, "opt_out_not_saved")
    log.info("whatsapp_opted_out", number_tail=found[-4:], word=clean(word)[:40], new=not was)
    return not was


async def record_start(session: AsyncSession, number: str) -> bool:
    """Lift the opt-out everywhere. True if the number was opted out."""
    found = key(number)
    if not found:
        return False
    was = await blocked(number)
    _blocked.discard(found)
    _added_here.discard(found)

    async def write(db: AsyncSession) -> None:
        await db.execute(delete(WhatsappOptOut).where(WhatsappOptOut.phone_key == found))
        await db.execute(update(Customer).where(Customer.whatsapp_number.like(f"%{found}"))
                         .values(nudges_opted_out_at=None))
        await db.flush()

    await _everywhere(session, write, "opt_in_not_saved")
    log.info("whatsapp_opted_in", number_tail=found[-4:], was_opted_out=was)
    return was


async def _everywhere(session: AsyncSession, write, failure: str) -> None:
    """Run `write` in each business's database: this one in `session`, the
    others in their own. One that fails is logged; the rest still happen."""
    here = tenants.current()
    for tenant in tenants.enabled():
        try:
            if tenant == here:
                async with session.begin_nested():
                    await write(session)
                continue
            with tenants.use(tenant):
                from app.db.session import session_scope

                async with session_scope() as own:
                    await write(own)
        except Exception as exc:  # noqa: BLE001 - the others, and memory, still hold it
            log.error(failure, business=tenant.key, error=str(exc)[:200])


# -- the webhook's first step --------------------------------------------------------
async def intercept(session: AsyncSession, event, reply_tenant=None) -> dict | None:
    """A message on one of our numbers: STOP and START are answered here, and
    an opted-out number's messages go no further. None: carry on as usual."""
    if not event.is_actionable:
        return None
    number = event.whatsapp_number
    said = event.reply_title or event.text
    if is_stop(said):
        if await record_stop(session, number, word=said, channel_id=event.channel_id):
            await _answer(event, STOP_REPLY, reply_tenant)
        return {"status": "ok", "reason": "opted out"}
    if not await blocked(number):
        return None
    if is_start(said):
        await record_start(session, number)
        await _answer(event, START_REPLY, reply_tenant)
        return {"status": "ok", "reason": "opted back in"}
    log.info("opted_out_message_left_to_team", number_tail=key(number)[-4:])
    return {"status": "ignored", "reason": "opted out"}


async def _answer(event, text: str, reply_tenant) -> None:
    """The one reply to STOP / START, on the number it came in on. A failure
    is logged: the opt-out itself has already been saved."""
    from app.integrations.gallabox.client import use_channel
    from app.integrations.gallabox.sender import current_sender

    tenant = reply_tenant or tenants.current()
    try:
        with tenants.use(tenant), use_channel(event.channel_id or None), sending_anyway():
            await current_sender().send_text(event.whatsapp_number, text)
    except Exception as exc:  # noqa: BLE001 - never lose the opt-out over its reply
        log.error("opt_out_reply_failed", number_tail=key(event.whatsapp_number)[-4:],
                  error=str(exc)[:200])


def reset(*, loaded: bool = True) -> None:
    """Empty the in-memory list (tests; `loaded=False` reloads on next use)."""
    global _loaded_at
    _blocked.clear()
    _added_here.clear()
    _loaded_at = time.monotonic() if loaded else None
