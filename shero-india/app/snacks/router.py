"""Is this WhatsApp message Sweet & Snacks'? Asked by the Gallabox webhook on
the business's own number, twice:

  * first (`asked=True`), before Party Orders: only a message that names
    Sweet & Snacks - one of its buttons, or its keyword ("Sweet & Snacks").
  * then, after Party Orders passed: someone the snack journey is waiting
    on (their name, their PIN code, a bulk request), or whose chat is with
    the team.

Off, Test mode for other numbers, or not Sweet & Snacks': None, and the
message goes on to Party Orders and the ordering bot exactly as before.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import InboundMessage, SnackSubscription
from app.schemas.inbound import InboundEvent
from app.snacks import config, flow, subs
from app.snacks import content as c
from app.snacks.config import SnacksConfig

log = get_logger(__name__)

TYPING_HOURS = 24
WAITING_STEPS = (c.WELCOME, c.ASK_NAME, c.ASK_PIN, c.LOCATION, c.DURATION, c.BOX_PREF,
                 c.BROWSING, c.MANAGE, c.CONFIRM_PAUSE, c.CONFIRM_CANCEL, c.ONE_TIME_MENU,
                 c.GIFTS, c.BULK, c.REVIEW)
WITH_TEAM_DAYS = 7


async def route(session: AsyncSession, event: InboundEvent, *, asked: bool = False) -> dict | None:
    cfg = await config.load(session)
    if not cfg.is_on or not event.is_actionable:
        return None
    if not cfg.answers(event.whatsapp_number):
        return None
    named = asked_for(event, cfg)
    if asked and not named:
        return None
    sub = await subs.current(session, event.whatsapp_number)
    if not named and not wants(event, sub):
        return None
    if not await _claim(session, event):
        return {"status": "ignored", "reason": "snacks: duplicate"}
    try:
        outcome = await flow.handle(session, event, cfg, sub)
    except Exception:
        log.exception("snacks_flow_failed", number_tail=event.whatsapp_number[-4:])
        raise
    log.info("snacks_message_handled", outcome=outcome, number_tail=event.whatsapp_number[-4:])
    return {"status": "ok", "reason": f"snacks: {outcome}"}


def asked_for(event: InboundEvent, cfg: SnacksConfig) -> bool:
    return (event.reply_id or "").startswith(c.PREFIX) \
        or cfg.has_keyword(event.reply_title or event.text)


def wants(event: InboundEvent, sub: SnackSubscription | None) -> bool:
    if event.reply_id or sub is None:
        return False                   # another flow's button, or nobody we know
    if sub.with_team:
        since = subs.aware(sub.team_since) or subs.aware(sub.last_outbound_at)
        return since is not None and subs.now() - since < timedelta(days=WITH_TEAM_DAYS)
    recent = subs.aware(sub.last_outbound_at)
    if recent is None or subs.now() - recent >= timedelta(hours=TYPING_HOURS):
        return False
    if sub.step in c.TYPING_STEPS:
        return True                    # their name, PIN code or request
    if sub.step in WAITING_STEPS:
        # Part-way through: a word of ours (yes, help, my subscription).
        from app.services.reply_triggers import normalise

        said = normalise(event.text or "")
        return said in (c.YES_WORDS | c.NO_WORDS | c.SUPPORT_WORDS | c.MANAGE_WORDS
                        | c.STOP_WORDS | c.GIFT_WORDS)
    return False


async def _claim(session: AsyncSession, event: InboundEvent) -> bool:
    if not event.message_id:
        return True
    try:
        async with session.begin_nested():
            session.add(InboundMessage(provider_message_id=event.message_id,
                                       whatsapp_number=event.whatsapp_number,
                                       payload=event.raw))
            await session.flush()
    except IntegrityError:
        log.info("snacks_duplicate_ignored", message_id=event.message_id)
        return False
    return True
