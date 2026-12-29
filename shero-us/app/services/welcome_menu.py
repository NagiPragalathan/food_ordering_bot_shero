"""The welcome menu: what a new chat gets first, in keyword mode.

Shero's WhatsApp number also runs Gallabox bot flows (Party Order, Sweet &
Snacks). Gallabox cannot start one of its flows from outside, and its own
"any keyword" card answered every message - including a customer typing
their name to this bot. So this bot sends the menu instead, and each of its
buttons either starts this bot's ordering or is left to a Gallabox flow:

  * The menu goes to a message nothing else answers (no trigger keyword, not
    part-way through an order) when the chat is new: neither the menu, this
    bot nor a Gallabox flow has been in it for QUIET_HOURS.
  * A bot button starts ordering, like a trigger keyword, with its own
    welcome reply (reply_triggers.REPLIES).
  * A Gallabox button gets no reply here. In Gallabox that flow has the
    button's label as its keyword, so the tap starts it there. This bot then
    stays out of the chat for QUIET_HOURS - the flow's own buttons and
    questions are Gallabox's - unless the customer types a trigger keyword
    or taps a bot button.

A button can also go to Shero Food Training (app/sft/, Shero US only): its
tap is SFT's (the SFT router sees it first) and starts the course journey.
More than three options go as a list (WhatsApp's buttons stop at three).

Nobody part-way through SFT gets this menu: a chat SFT has been in lately
is SFT's, as a chat a Gallabox flow has is that flow's.

Mostly in keyword mode ("Reply to any message" off). With it on, the bot
answers everything itself, except where the bot sends the menu (SMO India,
19 Dec 2026, whose number Party Orders India shares): a new chat with two or
more options gets the menu, a tap on another bot's option leaves the chat to
that bot for QUIET_HOURS, and a "hi" while the bot waits for a name gets
the menu again (reply_triggers.decide, onboarding.handle_name). The menu can
go to listed numbers only (Menu.numbers, the business's testers first).
Stored as one JSON setting, BOT_WELCOME_MENU, from the admin Bot replies page.

Who sends the menu: this bot (Shero US), or the business's own Gallabox bot
flow (DST India, whose flow already opens every chat with its Welcome Menu -
Party Order, Food Subscription, Sweets & Snacks, Hungry Now? Order Food).
When Gallabox sends it, the bot never sends a menu; it only recognises the
options: an ordering option starts the bot, any other leaves the chat to the
flow. A Gallabox menu may have more than three options (a list).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.exceptions import ConfigurationError, IntegrationError
from app.core.logging import get_logger
from app.db.models import WelcomeMenuChat
from app.integrations.gallabox import messages as m
from app.integrations.gallabox.sender import current_sender
from app.services import reply_triggers as rt

log = get_logger(__name__)

GALLABOX = "gallabox"
SFT = "sft"
# Another business on this number takes the chat over (S&S India on SMO
# India's): "tenant:sns". Offered only where such a business is set up.
TENANT = "tenant:"
# Where a button goes: this bot (with which welcome messages), Gallabox, or
# the Shero Food Training journey (Shero US only: see goes_to_options()).
GOES_TO = {rt.BOTH: "Ordering bot: both messages",
           rt.ORDER_NOW: "Ordering bot: only Order Now",
           rt.WHATSAPP: "Ordering bot: only WhatsApp",
           GALLABOX: "A Gallabox flow",
           SFT: "Shero Food Training (SFT bot)"}

MAX_BUTTONS = 3                      # WhatsApp's limit for reply buttons
LIST_BUTTON = "See options"          # a list's button, when the menu has more than three
LABEL_LIMIT = m.BUTTON_TITLE_LIMIT   # 20 characters
# Who sends the menu (Menu.sent_by).
BOT_SENDS, GALLABOX_SENDS = "bot", "gallabox"
SENT_BY = {BOT_SENDS: "This bot sends it",
           GALLABOX_SENDS: "Our Gallabox bot flow sends it (the bot only recognises the options)"}
# A menu Gallabox sends can be a list: up to ten rows of 24 characters.
MAX_OPTIONS = 10
OPTION_LIMIT = 24
TEXT_LIMIT = 1024
QUIET_HOURS = 24                     # WhatsApp's own conversation window

# What Gallabox's Main Card said, so switching over changes nothing visible.
DEFAULT_TEXT = "Hi!\n\nThanks for reaching out to Shero.\nHow can we help you today?"

# What decide() asks the webhook to do (Decision.action).
SEND = "send_menu"
LEFT_TO_GALLABOX = "gallabox"


@dataclass(frozen=True)
class MenuButton:
    label: str
    goes_to: str = rt.BOTH

    @property
    def to_gallabox(self) -> bool:
        """Another bot has the chat after this pick: a Gallabox flow, or a
        business on this number (to_tenant), so this bot keeps out of it."""
        return self.goes_to == GALLABOX or bool(self.to_tenant)

    @property
    def to_tenant(self) -> str:
        """The key of the business on this number this button hands over to."""
        return self.goes_to[len(TENANT):] if self.goes_to.startswith(TENANT) else ""

    @property
    def to_sft(self) -> bool:
        return self.goes_to == SFT


DEFAULT_BUTTONS = (MenuButton("Party Order", GALLABOX), MenuButton("Sweet & Snacks", GALLABOX),
                   MenuButton("Single Meal Order", rt.WHATSAPP))

# DST India: its Gallabox flow's Welcome Menu (Shero SSC WhatsApp Template
# Flow, Template 1). Hungry Now? Order Food goes straight into ordering in
# WhatsApp; the other three are the flow's own forms.
DST_TEXT = "Hi!\n\nWhat are you looking for today?"
DST_BUTTONS = (MenuButton("Party Order", GALLABOX), MenuButton("Food Subscription", GALLABOX),
               MenuButton("Sweets & Snacks", GALLABOX),
               MenuButton("Hungry Now? Order Food", rt.WHATSAPP))


@dataclass(frozen=True)
class Menu:
    enabled: bool = False
    text: str = DEFAULT_TEXT
    buttons: tuple[MenuButton, ...] = field(default=DEFAULT_BUTTONS)
    sent_by: str = BOT_SENDS
    # Only these WhatsApp numbers get the menu (testers first); none: everyone.
    numbers: tuple[str, ...] = ()

    @property
    def we_send(self) -> bool:
        return self.sent_by != GALLABOX_SENDS

    @property
    def max_buttons(self) -> int:
        return MAX_OPTIONS

    @property
    def as_list(self) -> bool:
        """Sent as a list: more options than WhatsApp's three buttons."""
        return len(self.buttons) > MAX_BUTTONS

    @property
    def label_limit(self) -> int:
        return LABEL_LIMIT if self.we_send and not self.as_list else OPTION_LIMIT

    def button(self, said: str) -> MenuButton | None:
        """The button whose label is the whole message (typed or tapped)."""
        words = rt.normalise(said)
        return next((b for b in self.buttons if words and rt.normalise(b.label) == words), None)

    def other_bots_option(self, said: str) -> MenuButton | None:
        """Another bot's option (Party Order, Sweets & Snacks...) named in what
        they typed rather than tapped: "Party orders", "I want a party order",
        or the option's first word alone ("party", as Party Orders India's own
        keywords have it) - unless this bot's own options use that word too
        ("food" is in "Hungry Now? Order Food"). SMO India, 19 Dec 2026."""
        words = set(_stems(said))
        if not words:
            return None
        theirs = [b for b in self.buttons if b.to_gallabox or b.to_sft]
        ours = {w for b in self.buttons if b not in theirs for w in _stems(b.label)}
        for b in theirs:
            label = _stems(b.label)
            if not label:
                continue
            if set(label) <= words or (words == {label[0]} and label[0] not in ours):
                return b
        return None

    def for_number(self, number: str) -> bool:
        """Does this number get the menu? Everyone, or one of Menu.numbers
        (by the last ten digits, so 91... and a bare mobile number agree)."""
        if not self.numbers:
            return True
        tail = _tail(number)
        return bool(tail) and any(_tail(n) == tail for n in self.numbers)


def _stems(text: str) -> list[str]:
    """Its words, a plural "s" dropped: "Party orders" and "party order" agree."""
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
            for w in rt.normalise(text).split()]


def _tail(number: str) -> str:
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 7 else ""


def clean_numbers(raw: str) -> tuple[str, ...]:
    """Numbers typed one per line or comma separated ("91 74012 68091 | Nagi"
    keeps the digits); each once."""
    found: list[str] = []
    for part in str(raw or "").replace(",", "\n").splitlines():
        digits = "".join(ch for ch in part.split("|", 1)[0] if ch.isdigit())
        if len(digits) >= 7 and digits not in found:
            found.append(digits)
    return tuple(found[:50])


# --- the stored menu ---------------------------------------------------------
def clean_label(raw: str) -> str:
    return " ".join((raw or "").split())


def goes_to_options() -> dict[str, str]:
    """Where a button may go for this business: SFT is Shero US's alone; a
    business on this number (S&S India on SMO India's, S&S USA on SMO US's),
    when it is set up."""
    here = tenants.current()
    options = dict(GOES_TO) if here.is_default else {k: v for k, v in GOES_TO.items() if k != SFT}
    for other in tenants.enabled():
        if other.channel_of == here.key:
            options[TENANT + other.key] = f"{other.name} (its own bot)"
    return options


def default() -> Menu:
    """What nothing saved means: Shero US's menu, off; for DST India its
    Gallabox flow's Welcome Menu, recognised (the flow sends it)."""
    here = tenants.current()
    if here.is_default or here.channel_of:
        return Menu()       # S&S India: SMO India's menu hands chats to it
    return Menu(enabled=True, text=DST_TEXT, buttons=DST_BUTTONS, sent_by=GALLABOX_SENDS)


def parse(raw: str) -> Menu:
    """The stored JSON as a menu; the defaults for anything missing or unreadable."""
    try:
        data = json.loads(raw) if (raw or "").strip() else {}
    except ValueError:
        log.warning("welcome_menu_unreadable")
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not data:
        return default()
    fallback = default()
    sent_by = str(data.get("sent_by") or BOT_SENDS)
    sent_by = sent_by if sent_by in SENT_BY else BOT_SENDS
    limit = MAX_OPTIONS
    allowed = goes_to_options()
    buttons = tuple(MenuButton(clean_label(str(b.get("label") or "")), str(b.get("goes_to") or ""))
                    for b in data.get("buttons") or [] if isinstance(b, dict))
    buttons = tuple(b for b in buttons if b.label and b.goes_to in allowed)[:limit]
    text = str(data.get("text") or "").strip()
    numbers = clean_numbers("\n".join(str(n) for n in data.get("numbers") or []
                                      if isinstance(n, (str, int))))
    return Menu(enabled=bool(data.get("enabled")) and bool(buttons),
                text=text or fallback.text, buttons=buttons or fallback.buttons[:limit],
                sent_by=sent_by, numbers=numbers)


def dump(menu: Menu) -> str:
    data = {"enabled": menu.enabled, "text": menu.text,
            "buttons": [{"label": b.label, "goes_to": b.goes_to} for b in menu.buttons]}
    if not menu.we_send:
        data["sent_by"] = menu.sent_by
    if menu.numbers:
        data["numbers"] = list(menu.numbers)
    return json.dumps(data, ensure_ascii=False)


def problems(menu: Menu) -> list[str]:
    """Why this menu can't be saved: WhatsApp's limits, and labels told apart."""
    found = []
    if not menu.text.strip():
        found.append("Write the menu message.")
    if len(menu.text) > TEXT_LIMIT:
        found.append(f"The message is longer than {TEXT_LIMIT} characters.")
    if not menu.buttons:
        found.append("Add at least one button.")
    if menu.sent_by not in SENT_BY:
        found.append("Choose who sends the menu.")
    if len(menu.buttons) > menu.max_buttons:
        found.append(f"At most {MAX_OPTIONS} options.")
    allowed = goes_to_options()
    for b in menu.buttons:
        if len(b.label) > menu.label_limit:
            found.append(f"“{b.label}” is longer than {menu.label_limit} characters"
                         + (" (three buttons or fewer: 20 each)." if menu.label_limit == LABEL_LIMIT
                            else "."))
        if not rt.normalise(b.label):
            found.append(f"“{b.label}” needs at least one letter or number.")
        if b.goes_to not in allowed:
            found.append(f"Choose where “{b.label}” goes.")
    if sum(1 for b in menu.buttons if b.to_sft) > 1:
        found.append("Only one button can go to Shero Food Training.")
    labels = [rt.normalise(b.label) for b in menu.buttons]
    if len(set(labels)) != len(labels):
        found.append("Each button needs a different label.")
    return found


def load() -> Menu:
    return parse(settings.bot_welcome_menu)


def active() -> Menu | None:
    """The menu, when it is switched on and the bot is in keyword mode."""
    menu = load()
    return menu if menu.enabled and rt.is_keyword_mode() else None


def sent_by_us() -> Menu | None:
    """The menu, when it is on and this bot sends it (either reply mode)."""
    menu = load()
    return menu if menu.enabled and menu.we_send else None


# Buttons only the other bots on a shared number send: Party Orders' and
# Sweet & Snacks' own (party:start, sns:keep...). A tap on one is never this
# bot's: on SMO India's number those bots run on india.shero.in.
OTHER_BOTS_BUTTONS = ("party:", "sns:")


def other_bots_button(reply_id: str | None) -> bool:
    return str(reply_id or "").lower().startswith(OTHER_BOTS_BUTTONS)


async def offer(session: AsyncSession, number: str, now: datetime | None = None) -> bool:
    """Send the menu again to someone the bot is waiting on (a "hi" at the
    name question), when this bot sends it, this number gets it and it has
    something to choose between. False when it was not sent. Only with
    "Reply to any message" on (SMO India): in keyword mode (SMO US) the
    name question stays as it was, the welcome again and no list."""
    if rt.is_keyword_mode():
        return False
    menu = sent_by_us()
    if menu is None or not menu.for_number(number):
        return False
    if len(await shown_buttons(session, menu, number)) < 2:
        return False
    now = now or datetime.now(timezone.utc)
    row = await session.get(WelcomeMenuChat, number)
    sent = _aware(row.menu_sent_at) if row is not None else None
    if sent is not None and now - sent < timedelta(minutes=OFFER_AGAIN_MINUTES):
        return False                  # "hi" then "hello": one menu, then the welcome
    return await send(session, number, now)


OFFER_AGAIN_MINUTES = 10


async def again_for_greeting(session: AsyncSession, menu: Menu, number: str,
                             now: datetime) -> bool:
    """A "hi" while another bot (Party Orders India) has the chat: send the
    menu again, so the customer can pick where to go - that bot may have no
    order of theirs any more (closed, or deleted from its dashboard) and then
    answers nobody. Not twice in OFFER_AGAIN_MINUTES ("hi" then "hello"),
    unless they picked another bot since the last menu."""
    if len(await shown_buttons(session, menu, number)) < 2:
        return False
    row = await session.get(WelcomeMenuChat, number)
    sent = _aware(row.menu_sent_at) if row is not None else None
    if sent is None or now - sent >= timedelta(minutes=OFFER_AGAIN_MINUTES):
        return True
    picked = _aware(row.gallabox_at)
    return picked is not None and picked > sent


# --- each chat ---------------------------------------------------------------
def _aware(moment: datetime | None) -> datetime | None:
    return moment if moment is None or moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _recent(moment: datetime | None, now: datetime) -> bool:
    moment = _aware(moment)
    return moment is not None and now - moment < timedelta(hours=QUIET_HOURS)


async def with_gallabox(session: AsyncSession, number: str, now: datetime) -> bool:
    """Did they pick a Gallabox flow lately? Then the chat is that flow's."""
    row = await session.get(WelcomeMenuChat, number)
    return row is not None and _recent(row.gallabox_at, now)


async def due(session: AsyncSession, number: str, now: datetime,
              bot_last_active: datetime | None) -> bool:
    """Is this a new chat: no menu, Gallabox flow, this bot or SFT in it lately?"""
    if _recent(bot_last_active, now):
        return False
    if await in_sft(session, number, now):
        return False
    row = await session.get(WelcomeMenuChat, number)
    return row is None or not (_recent(row.menu_sent_at, now) or _recent(row.gallabox_at, now))


async def in_sft(session: AsyncSession, number: str, now: datetime) -> bool:
    """Is Shero Food Training talking with this number (Shero US only)? Then
    the ordering bot's menu stays out of the chat, as it does for a Gallabox
    flow: a lead mid-course-journey never gets the food menu."""
    if not tenants.current().is_default:
        return False
    from app.sft import leads as sft_leads

    lead = await sft_leads.get(session, number)
    if lead is None:
        return False
    return lead.with_team or _recent(lead.last_outbound_at, now) or \
        _recent(lead.last_inbound_at, now)


async def shown_buttons(session: AsyncSession, menu: Menu, number: str) -> tuple[MenuButton, ...]:
    """The buttons this number gets. The Shero Food Training one only when SFT
    would answer its tap: SFT on, this number allowed (Test mode: its test
    list), and on this number (not SFT's own). Otherwise the customer sees the
    menu without it, exactly as before SFT was added."""
    if not any(b.to_sft for b in menu.buttons):
        return menu.buttons
    if tenants.current().is_default:
        from app.sft import config as sft_config

        cfg = await sft_config.load(session)
        if cfg.is_on and cfg.answers(number) and not cfg.channel_id:
            return menu.buttons
    return tuple(b for b in menu.buttons if not b.to_sft)


async def _chat(session: AsyncSession, number: str) -> WelcomeMenuChat:
    row = await session.get(WelcomeMenuChat, number)
    if row is None:
        row = WelcomeMenuChat(whatsapp_number=number)
        session.add(row)
    return row


async def send(session: AsyncSession, number: str, now: datetime | None = None) -> bool:
    """Send the menu and note it. A failed send is not noted, so the next
    message tries again. Never when the business's Gallabox flow sends it."""
    menu = load()
    if not menu.we_send:
        return False
    shown = await shown_buttons(session, menu, number)
    try:
        if len(shown) > MAX_BUTTONS:
            rows = [m.ListRow(id=b.label, title=b.label) for b in shown]
            await current_sender().send_list(number, menu.text,
                                             [m.ListSection(title="Options", rows=rows)],
                                             button_text=LIST_BUTTON)
        else:                                       # the id is the label:
            buttons = [m.Button(b.label, b.label)   # Gallabox's keyword sees either
                       for b in shown]
            await current_sender().send_buttons(number, menu.text, buttons)
    except (IntegrationError, ConfigurationError) as exc:
        log.warning("welcome_menu_failed", number_tail=number[-4:], error=str(exc))
        return False
    (await _chat(session, number)).menu_sent_at = now or datetime.now(timezone.utc)
    await session.flush()
    log.info("welcome_menu_sent", number_tail=number[-4:])
    return True


async def left_to_gallabox(session: AsyncSession, number: str, label: str,
                           now: datetime | None = None, *, owner: str = "") -> None:
    """They picked a Gallabox flow, or a business on this number (`owner`, its
    key): keep out of the chat while it has it."""
    row = await _chat(session, number)
    flow = f"{OWNED}{owner}:{label}" if owner else label
    row.gallabox_flow, row.gallabox_at = flow[:40], now or datetime.now(timezone.utc)
    await session.flush()
    log.info("welcome_menu_gallabox", number_tail=number[-4:], flow=label, owner=owner or None)


# A chat handed to a business on this number is noted "@sns:<label>".
OWNED = "@"


def owner_of(menu: Menu | None, label: str) -> str:
    """The business a pick hands the chat to ("" for a Gallabox flow)."""
    button = menu.button(label) if menu else None
    return button.to_tenant if button else ""


async def chat_owner(session: AsyncSession, number: str, now: datetime) -> str:
    """The business on this number that has the chat lately, if any."""
    row = await session.get(WelcomeMenuChat, number)
    if row is None or not _recent(row.gallabox_at, now):
        return ""
    flow = row.gallabox_flow or ""
    return flow[len(OWNED):].split(":", 1)[0] if flow.startswith(OWNED) else ""


async def back_to_bot(session: AsyncSession, number: str) -> None:
    """They came back to ordering (a trigger, a bot button): the bot is theirs again."""
    row = await session.get(WelcomeMenuChat, number)
    if row is not None and row.gallabox_at is not None:
        row.gallabox_flow = row.gallabox_at = None
        await session.flush()
