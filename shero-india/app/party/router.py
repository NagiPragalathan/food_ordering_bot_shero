"""Is this WhatsApp message Party Orders'? Asked by the Gallabox webhook, on
the business's own number, before the ordering bot's own checks.

  * Party Orders off: never (nothing changes for anyone).
  * Test mode: only the test numbers; everyone else goes on as before.
  * A message is Party Orders' when it asks for it - a party button, the
    keyword ("Party Order", also as a welcome-menu button's label) - or comes
    from someone the journey is waiting on (their name, their email, a
    follow-up's answer), or whose party order is with an executive.

Everything else goes to the ordering bot exactly as before.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import InboundMessage, PartyOrder
from app.party import config, flow, orders
from app.party import content as c
from app.party.config import PartyConfig
from app.schemas.inbound import InboundEvent

log = get_logger(__name__)

# Someone part-way through the journey is answered without the keyword for
# this long after the bot's last message (WhatsApp's own window).
TYPING_HOURS = 24
# Steps where the bot is waiting on the customer's own words or tap.
WAITING_STEPS = (c.WELCOME, c.ASK_NAME, c.PROCEED, c.ASK_EMAIL, c.LATER_WHEN, c.ON_PAGE,
                 c.PAY, c.FEEDBACK)
# An order handed to an executive keeps its chat this long: the customer's
# messages are not given to the ordering bot meanwhile.
WITH_TEAM_DAYS = 7


async def route(session: AsyncSession, event: InboundEvent) -> dict | None:
    """Handle the message when it is Party Orders'; None when it is not (the
    ordering bot carries on as before)."""
    cfg = await config.load(session)
    if not cfg.is_on or not event.is_actionable:
        return None
    if not cfg.answers(event.whatsapp_number):
        return None
    order = await orders.current(session, event.whatsapp_number)
    if not wants(event, order, cfg):
        return None
    if not await _claim(session, event):
        return {"status": "ignored", "reason": "party: duplicate"}
    try:
        outcome = await flow.handle(session, event, cfg, order)
    except Exception:
        log.exception("party_flow_failed", number_tail=event.whatsapp_number[-4:])
        raise
    log.info("party_message_handled", outcome=outcome, number_tail=event.whatsapp_number[-4:])
    return {"status": "ok", "reason": f"party: {outcome}"}


def wants(event: InboundEvent, order: PartyOrder | None, cfg: PartyConfig) -> bool:
    tap = event.reply_id or ""
    if tap.startswith(c.PREFIX):
        return True
    if cfg.has_keyword(event.reply_title or event.text):
        return True
    if tap or order is None:
        return False                  # another flow's button, or nobody we know
    if order.with_team:
        since = orders.aware(order.executive_since) or orders.aware(order.last_activity_at)
        return since is not None and orders.now() - since < timedelta(days=WITH_TEAM_DAYS)
    recent = orders.aware(order.last_outbound_at)
    if recent is None or orders.now() - recent >= timedelta(hours=TYPING_HOURS):
        return False
    if order.step in WAITING_STEPS:
        # Part-way through the journey: what they type is for Party Orders,
        # unless it is one of the ordering bot's own keywords.
        return not _for_the_ordering_bot(event)
    return False


def _for_the_ordering_bot(event: InboundEvent) -> bool:
    from app.services import reply_triggers

    text = event.text or ""
    return bool(reply_triggers.matching(text)) or \
        reply_triggers.normalise(text) in reply_triggers.BUILT_IN


async def _claim(session: AsyncSession, event: InboundEvent) -> bool:
    """Record the provider message id, or report a replay (Gallabox retries
    on any non-2xx, and must not get the same reply sent twice)."""
    if not event.message_id:
        return True
    try:
        async with session.begin_nested():
            session.add(InboundMessage(provider_message_id=event.message_id,
                                       whatsapp_number=event.whatsapp_number,
                                       payload=event.raw))
            await session.flush()
    except IntegrityError:
        log.info("party_duplicate_ignored", message_id=event.message_id)
        return False
    return True
