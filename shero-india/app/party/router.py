"""Is this WhatsApp message Party Orders'? Asked by the Gallabox webhook, on
the business's own number, before the ordering bot's own checks.

  * Party Orders off: never (nothing changes for anyone).
  * Test mode: only the test numbers; everyone else goes on as before.
  * A message is Party Orders' when it asks for it - a party button, the
    keyword ("Party Order", also as a welcome-menu button's label) - or comes
    from someone the journey is waiting on (their name, their email, a
    follow-up's answer), or whose party order is with an executive.
  * A bare "hi" is not, unless an executive has the chat: SMO India's
    welcome menu answers it (GREETING_WORDS).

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
                 c.PAY, c.FEEDBACK, c.LATER_TIME, c.REVIEW_TEXT, c.CONSENT)
# An order handed to an executive keeps its chat this long: the customer's
# messages are not given to the ordering bot meanwhile.
WITH_TEAM_DAYS = 7
# A bare greeting ("hi", "Hello!") is SMO India's: its welcome menu answers it
# (it shares this number and sends its list to everyone, owner 19 Dec 2026),
# and Party Order on that list carries on an open party order (flow.resume).
# Answering it here as well made two replies; and with no order of theirs
# (deleted from the dashboard) the "hi" went to nobody, as SMO India leaves a
# chat to Party Orders for a day after the Party Order pick (19 Dec 2026).
# The same words as SMO India's (shero-us validators._GREETING_WORDS), so both
# bots agree on what a greeting is.
GREETING_WORDS = frozenset("""
hi hii hiii hiiii hy hai hello helo hallo hlo hey heyy namaste namaskar vanakkam
good morning evening afternoon gm
""".split())


async def route(session: AsyncSession, event: InboundEvent) -> dict | None:
    """Handle the message when it is Party Orders'; None when it is not (the
    ordering bot carries on as before)."""
    cfg = await config.load(session)
    if not cfg.is_on or not event.is_actionable:
        return None
    if not cfg.answers(event.whatsapp_number):
        return None
    order = await orders.current(session, event.whatsapp_number)
    if order is None and (not asked_for(event, cfg) or event.reply_id == c.B_TEAM.id):
        closed = await orders.recently_closed(session, event.whatsapp_number)
        if closed is not None and _after_closing(event):
            return await _closed(session, event, cfg, closed)
    if not wants(event, order, cfg):
        return None
    if not asked_for(event, cfg) and await _typing_a_food_order(session, event, order):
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


def _after_closing(event: InboundEvent) -> bool:
    """A message for a recently closed party order: anything but another
    flow's button, one of the ordering bot's own keywords ("Order Food") or a
    bare greeting (SMO India's menu answers that, with Party Order on it)."""
    if event.reply_id and event.reply_id != c.B_TEAM.id:
        return False
    return not _for_the_ordering_bot(event) and not greeting(event)


def greeting(event: InboundEvent) -> bool:
    """A typed "hi", "Hello!", "good morning" and nothing else."""
    if event.reply_id:
        return False
    words = [w.strip(".,!:;'\"()-?") for w in (event.text or "").lower().split()]
    words = [w for w in words if w]
    return bool(words) and all(w in GREETING_WORDS for w in words)


async def _closed(session: AsyncSession, event: InboundEvent, cfg: PartyConfig,
                  order: PartyOrder) -> dict | None:
    if await _typing_a_food_order(session, event, order):
        return None
    if not await _claim(session, event):
        return {"status": "ignored", "reason": "party: duplicate"}
    outcome = await flow.after_closing(session, event, cfg, order)
    log.info("party_message_handled", outcome=outcome, number_tail=event.whatsapp_number[-4:])
    return {"status": "ok", "reason": f"party: {outcome}"}


def asked_for(event: InboundEvent, cfg: PartyConfig) -> bool:
    """A party button, or the keyword: Party Orders by name."""
    return (event.reply_id or "").startswith(c.PREFIX) \
        or cfg.has_keyword(event.reply_title or event.text)


async def _typing_a_food_order(session: AsyncSession, event: InboundEvent,
                               order: PartyOrder | None) -> bool:
    """The ordering bot asked them to type something (an address, a contact
    number) after Party Orders last spoke: this answer is its own. Without
    this, a party order waiting at its link took the address and sent the
    party link back, and the food order never moved."""
    from app.services import reply_triggers
    from app.services.conversation.engine import FREE_TEXT_STEPS

    conversation = await reply_triggers._conversation(session, event.whatsapp_number)
    if reply_triggers._in_flow(conversation, orders.now()) not in FREE_TEXT_STEPS:
        return False
    asked = orders.aware(reply_triggers._last_active(conversation))
    ours = orders.aware(order.last_outbound_at) if order is not None else None
    return ours is None or (asked is not None and asked > ours)


def wants(event: InboundEvent, order: PartyOrder | None, cfg: PartyConfig) -> bool:
    if asked_for(event, cfg):
        return True
    if event.reply_id or order is None:
        return False                  # another flow's button, or nobody we know
    if order.with_team:
        if _for_the_ordering_bot(event):
            return False              # "Order Food" is not for the executive
        # From the hand-over (or the bot's last message, once the task is
        # closed): not from their own last message, or every message would
        # keep the chat from the ordering bot for another week.
        since = orders.aware(order.executive_since) or orders.aware(order.last_outbound_at)
        return since is not None and orders.now() - since < timedelta(days=WITH_TEAM_DAYS)
    if greeting(event):
        return False                  # SMO India's menu answers it (GREETING_WORDS)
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
