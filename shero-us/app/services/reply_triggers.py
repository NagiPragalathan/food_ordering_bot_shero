"""Keyword triggers: whether a WhatsApp message should start the bot.

Set on the admin **Bot replies** page, which stores two values in the
database (never read from .env):

    BOT_REPLY_TRIGGER     any | keywords
    BOT_TRIGGER_KEYWORDS  [{"keyword": "order food", "match": "contains",
                            "reply": "both"}, ...]

With "any" (the default, and what nothing saved means) the bot answers every
message, as it always has. With "keywords" a chat only *starts* the bot when
the message matches a trigger. Once it has started, the customer has to be
able to type their name, email or address, so a question that wants a typed
answer (engine.FREE_TEXT_STEPS) takes whatever they type.

Always answered in keyword mode, trigger or not:
  * a tap on one of the bot's own buttons (it is a reply to the bot)
  * the bot's own prefilled messages ("New menu link" from an expired page)
  * a customer the bot asked to type something, active in the last ACTIVE_HOURS

A menu waiting for a tap - the welcome's Continue on WhatsApp, the cuisines,
the cart - gets the tap, but a typed "hi" there needs a trigger like any other
message: the welcome must not come back for every message after it.

Each keyword also says how the bot answers it (REPLIES): the welcome's two
messages, only the Order Now (website) one, or only Continue on WhatsApp.
The choice is kept on the conversation, so a new customer who first gives
their name and email still gets it (onboarding.show_main_menu).

Anything else is left alone - no customer record, no reply, no Zoho lead - and
reaches the team in Gallabox exactly as if the bot were not there.

With the welcome menu on (services/welcome_menu.py), a new chat's first such
message gets the menu instead, whose buttons start this bot or are left to a
Gallabox flow; while that flow runs, the bot stays out of the chat.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Conversation, ConversationStep
from app.schemas.inbound import InboundEvent
from app.services.conversation import prompts as p
from app.services.customers import get_customer

log = get_logger(__name__)

ANY, KEYWORDS = "any", "keywords"
MODES = (ANY, KEYWORDS)

EXACT, CONTAINS, STARTS = "exact", "contains", "starts"
# Shown on the admin page, in this order.
MATCHES = {EXACT: "Exact message", CONTAINS: "Contains the word", STARTS: "Starts with"}

# How the bot answers a trigger: which of the welcome's messages it sends.
BOTH, ORDER_NOW, WHATSAPP = "both", "order_now", "whatsapp"
REPLIES = {BOTH: "Both messages", ORDER_NOW: "Only Order Now", WHATSAPP: "Only WhatsApp"}

MAX_KEYWORDS = 50
MAX_KEYWORD_LENGTH = 60

# How long a half-finished order keeps the bot answering without a trigger.
# Matches WhatsApp's own 24-hour customer service window.
ACTIVE_HOURS = 24

# Steps where the bot's flow is not running: a message here needs a trigger.
IDLE_STEPS = {ConversationStep.START, ConversationStep.COMPLETED}

# Messages the bot itself puts in the customer's mouth (a wa.me link's text,
# a button's label), so they must work whatever triggers are set.
BUILT_IN = p.NEW_LINK_KEYWORDS | p.CONTINUE_KEYWORDS | {"points", "rewards", "loyalty"}


@dataclass(frozen=True)
class Trigger:
    keyword: str        # as typed on the admin page
    match: str = EXACT
    reply: str = BOTH


@dataclass(frozen=True)
class Decision:
    answer: bool
    reason: str
    # A trigger on a chat the bot is not in the middle of: start over rather
    # than feed "order food" to whatever question an old chat stopped at.
    fresh_start: bool = False
    # The matched trigger's reply (REPLIES); "" when no trigger matched.
    reply: str = ""
    # For the webhook, with the welcome menu on: send the menu, or note that
    # the customer picked a Gallabox flow (welcome_menu.SEND / LEFT_TO_GALLABOX).
    action: str = ""
    # The welcome menu button behind the decision, if any.
    label: str = ""


# --- the stored list ---------------------------------------------------------
def normalise(text: str) -> str:
    """Lower-case words only: "Hi!!", " hi " and "HI 👋" are all "hi"."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def clean_keyword(raw: str) -> str:
    """A keyword as stored: trimmed, single-spaced, at most 60 characters."""
    return " ".join((raw or "").split())[:MAX_KEYWORD_LENGTH]


def parse(raw: str) -> list[Trigger]:
    """The stored JSON as triggers, skipping anything unreadable and repeats."""
    try:
        rows = json.loads(raw) if (raw or "").strip() else []
    except ValueError:
        log.warning("trigger_keywords_unreadable")
        return []
    if not isinstance(rows, list):
        return []
    seen: dict[tuple[str, str], Trigger] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        keyword = clean_keyword(str(row.get("keyword") or ""))
        match = str(row.get("match") or EXACT)
        reply = str(row.get("reply") or BOTH)       # saved before replies existed
        if match not in MATCHES or reply not in REPLIES or not normalise(keyword):
            continue
        seen.setdefault((normalise(keyword), match), Trigger(keyword, match, reply))
    return list(seen.values())[:MAX_KEYWORDS]


def dump(triggers: list[Trigger]) -> str:
    """The stored form read back by `parse`."""
    return json.dumps([{"keyword": t.keyword, "match": t.match, "reply": t.reply}
                       for t in triggers],
                      ensure_ascii=False)


# DST India's number also runs the client's Gallabox bot flow, whose Welcome
# Menu has "Hungry Now? Order Food": with nothing saved there, the bot starts
# only on that (and on Order Food, the nudges' button), never on every message.
DST_TRIGGERS = (Trigger("Hungry Now? Order Food", EXACT, WHATSAPP),
                Trigger("Order Food", CONTAINS, WHATSAPP))


def _shares_number_with_gallabox_flow() -> bool:
    """SMO India's number runs a Gallabox flow too. S&S India, on that number,
    only ever gets the chats SMO India hands it, and answers all of them."""
    here = tenants.current()
    return not here.is_default and not here.channel_of


def triggers() -> list[Trigger]:
    saved = (settings.bot_trigger_keywords or "").strip()
    if not saved and _shares_number_with_gallabox_flow():
        return list(DST_TRIGGERS)
    return parse(saved)


def mode() -> str:
    """`any` or `keywords`. Unset, or keywords with an empty list, is `any`:
    a missing setting must never silently switch the bot off. Except on DST
    India's number, where unset is keywords (DST_TRIGGERS): there the
    Gallabox flow answers every other message."""
    chosen = (settings.bot_reply_trigger or "").strip().lower()
    if not chosen and _shares_number_with_gallabox_flow():
        chosen = KEYWORDS
    return KEYWORDS if chosen == KEYWORDS and triggers() else ANY


def is_keyword_mode() -> bool:
    return mode() == KEYWORDS


# --- matching ----------------------------------------------------------------
def matches(trigger: Trigger, message: str) -> bool:
    """Whole words only, so "hi" is not found inside "this"."""
    word, text = normalise(trigger.keyword), normalise(message)
    if not word or not text:
        return False
    if trigger.match == EXACT:
        return text == word
    if trigger.match == STARTS:
        return text == word or text.startswith(word + " ")
    return f" {word} " in f" {text} "


def matching(message: str) -> Trigger | None:
    """The first trigger this message matches, if any."""
    return next((t for t in triggers() if matches(t, message)), None)


# --- the decision ------------------------------------------------------------
async def decide(session: AsyncSession, event: InboundEvent,
                 now: datetime | None = None) -> Decision:
    """Should the bot answer this message? Reads, never creates, records."""
    if not event.is_actionable:
        return Decision(True, "any message")
    if mode() == ANY:
        return await _decide_any(session, event, now)

    from app.services import welcome_menu
    from app.services.conversation.engine import FREE_TEXT_STEPS

    now = now or datetime.now(timezone.utc)
    number, message = event.whatsapp_number, event.text or ""
    menu = welcome_menu.active()
    with_gallabox = False
    if menu:
        # A welcome menu button, tapped (on this menu or an older one) or typed.
        button = menu.button(event.reply_title or event.reply_id or message)
        if button and button.to_gallabox:
            return Decision(False, "Gallabox flow", action=welcome_menu.LEFT_TO_GALLABOX,
                            label=button.label)
        if button and button.to_sft:
            # SFT takes its own button first (app/sft/router.py); here only
            # while SFT is off or not answering this number: not for ordering.
            return Decision(False, "SFT button, SFT not answering this number")
        if button:
            return Decision(True, "welcome menu", fresh_start=True, reply=button.goes_to,
                            label=button.label)
        with_gallabox = await welcome_menu.with_gallabox(session, number, now)

    if event.reply_id:
        # In a Gallabox flow, its buttons are its own.
        return Decision(False, "with a Gallabox flow") if with_gallabox \
            else Decision(True, "button tap")
    if normalise(message) in BUILT_IN:
        return Decision(True, "bot link")

    conversation = await _conversation(session, number)
    step = _in_flow(conversation, now)
    trigger = matching(message)
    if trigger:
        return Decision(True, "trigger", fresh_start=step is None, reply=trigger.reply)
    if with_gallabox:
        return Decision(False, "with a Gallabox flow")
    if step in FREE_TEXT_STEPS:
        return Decision(True, "order in progress")
    if await _answered_anyway(session, number, message):
        return Decision(True, "coupon or nudge reply")
    if menu and menu.we_send and menu.for_number(number) and \
            await welcome_menu.due(session, number, now, _last_active(conversation)):
        return Decision(False, "welcome menu", action=welcome_menu.SEND)
    return Decision(False, "no trigger")


async def _decide_any(session: AsyncSession, event: InboundEvent,
                      now: datetime | None = None) -> Decision:
    """"Reply to any message": the bot answers everything, as ever - unless
    this bot sends a welcome menu (SMO India, whose number Party Orders India
    shares, 19 Dec 2026). Then, for the numbers that get the menu:

      * an ordering option starts ordering afresh;
      * another bot's option (Party Order...), or that bot's own button, leaves
        the chat to it for QUIET_HOURS, so this bot does not talk over it;
      * a new chat - not ordering, no menu or other bot lately - gets the menu
        when it has two or more options;
      * a trigger keyword ("Hungry Now? Order Food") always comes back here;
      * a greeting ("hi") while another bot has the chat gets the menu again;
      * a keyword set on Party Orders India's Settings page is left to it
        (services/party_keywords.py), with or without the menu.
    Everyone else is answered exactly as before."""
    from app.services import party_keywords, welcome_menu
    from app.services.conversation import validators

    menu = welcome_menu.sent_by_us()
    number, message = event.whatsapp_number, event.text or ""
    if welcome_menu.other_bots_button(event.reply_id):
        return Decision(False, "another bot's button", action=welcome_menu.LEFT_TO_GALLABOX,
                        label=str(event.reply_id).split(":", 1)[0])
    now = now or datetime.now(timezone.utc)
    if menu is None or not menu.for_number(number):
        if not event.reply_id and not matching(message) \
                and await party_keywords.matching(message):
            return Decision(False, "a Party Orders keyword", action=welcome_menu.LEFT_TO_GALLABOX,
                            label=party_keywords.LABEL)
        if await welcome_menu.with_gallabox(session, number, now):
            if matching(message):         # back from that bot: ordering afresh
                return Decision(True, "any message", fresh_start=True)
            return Decision(False, "with another bot")
        return Decision(True, "any message")

    button = menu.button(event.reply_title or event.reply_id or message)
    if button is None and not event.reply_id and not matching(message):
        button = menu.other_bots_option(message)     # "party", "I want a party order"
        if button is None and await party_keywords.matching(message):
            # One of the keywords set on Party Orders India's Settings page.
            return Decision(False, "a Party Orders keyword", action=welcome_menu.LEFT_TO_GALLABOX,
                            label=party_keywords.LABEL)
    if button and (button.to_gallabox or button.to_sft):
        return Decision(False, "another bot's option", action=welcome_menu.LEFT_TO_GALLABOX,
                        label=button.label)
    if button:
        return Decision(True, "welcome menu", fresh_start=True, reply=button.goes_to,
                        label=button.label)
    with_other = await welcome_menu.with_gallabox(session, number, now)
    if matching(message):
        # Back from another bot: start ordering afresh. Otherwise as before.
        return Decision(True, "any message", fresh_start=with_other)
    if with_other:
        # "hi" while another bot has the chat: the menu again (owner, 19 Dec
        # 2026: everyone gets the menu first, then goes where they pick). A
        # deleted or closed party order otherwise left the "hi" to nobody:
        # Party Orders India answers no greeting of a chat it has no order in,
        # and leaves a bare greeting to this menu in any case (party/router.py).
        if not event.reply_id and validators.not_a_name(message) == validators.GREETING \
                and await welcome_menu.again_for_greeting(session, menu, number, now):
            return Decision(False, "welcome menu", action=welcome_menu.SEND)
        return Decision(False, "with another bot")
    conversation = await _conversation(session, number)
    if _in_flow(conversation, now) is None \
            and await welcome_menu.due(session, number, now, _last_active(conversation)) \
            and len(await welcome_menu.shown_buttons(session, menu, number)) > 1:
        return Decision(False, "welcome menu", action=welcome_menu.SEND)
    return Decision(True, "any message")


async def _answered_anyway(session: AsyncSession, number: str, message: str) -> bool:
    """Coupon commands (handlers/coupons.py) and Later / No / STOP answering
    a nudge (services/nudges/replies.py) are answered outside an order too,
    except in a chat that is with a person."""
    from app.services.conversation.handlers import coupons
    from app.services.nudges import replies

    if await _with_a_person(session, number):
        return False
    return (await coupons.is_command(session, message)
            or await replies.is_reply(session, number, message))


async def _with_a_person(session: AsyncSession, number: str) -> bool:
    customer = await get_customer(session, number)
    if customer is None:
        return False
    step = (await session.execute(select(Conversation.step).where(
        Conversation.customer_id == customer.id))).scalar_one_or_none()
    return step == ConversationStep.HANDED_OVER


async def _conversation(session: AsyncSession, number: str) -> Conversation | None:
    customer = await get_customer(session, number)
    if customer is None:
        return None
    return (await session.execute(select(Conversation).where(
        Conversation.customer_id == customer.id))).scalar_one_or_none()


def _last_active(conversation: Conversation | None) -> datetime | None:
    if conversation is None:
        return None
    return _latest(conversation.last_message_at, conversation.updated_at)


def _in_flow(conversation: Conversation | None, now: datetime) -> ConversationStep | None:
    """The step this customer is at, if they are part-way through an order
    and wrote recently; None otherwise."""
    if conversation is None:
        return None
    try:
        step = ConversationStep(conversation.step)
    except ValueError:
        return None
    # A chat handed to a person is the person's: the bot stays out of it.
    if step in IDLE_STEPS or step is ConversationStep.HANDED_OVER:
        return None
    last = _last_active(conversation)
    return step if last is not None and now - last <= timedelta(hours=ACTIVE_HOURS) else None


def _latest(*moments: datetime | None) -> datetime | None:
    known = [m if m.tzinfo else m.replace(tzinfo=timezone.utc) for m in moments if m]
    return max(known) if known else None


def welcome_reply(saved: str | None) -> str:
    """Which welcome messages to send, given the reply kept on the chat.

    Only while keyword mode is on: switched back to Reply to any message,
    everyone gets both again, whatever an earlier trigger said.
    """
    if is_keyword_mode() and saved in REPLIES:
        return saved
    return BOTH
