"""The Party Orders conversation on WhatsApp: one inbound message in, the
bot's answer out.

    1  Entry      "Party Order" (a keyword, or the welcome menu's button):
                  the welcome, with Start Party Order
    2  Details    their name (asked when unknown); the number is the one they
                  write from, shown back with: Yes, Proceed / Later / No (the
                  last two are a Settings switch; typed they always work)
                    Yes    -> their email, only while that question is
                              switched on (Skip is offered), then 3
                    Later  -> which day and what time to check back; the bot
                              writes then (Later works at the page and Pay
                              Now steps too, and the follow-up gets an owner)
                    No     -> closed politely (also at Pay Now)
    3  The page   one link: the event (type, date, guests, serving time), the
                  delivery location, the menu and the cart are all on the
                  party page (web.py)
    4  Decision   the page's Analyse order: a standard order gets Pay Now
                  here; a bulk or custom one goes to an executive, who sends
                  the quote here
    5  Paid       the confirmation with the Party Order ID (payments.py)
    6  After      kitchen, packing and delivery updates from the admin page,
                  then the rating, a short review, "shall we save your order?"
                  and Reorder / Plan next event

"help" (or Talk to our team) hands the chat to an executive at any point:
the bot then says nothing until it is handed back on the admin page.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.services import capi
from app.party import content as c
from app.party import orders, payments, rules, sending
from app.party.config import PartyConfig
from app.party.orders import event, move, now, touch
from app.schemas.inbound import InboundEvent, InboundKind
from app.services.conversation.validators import clean_email, clean_name
from app.services.reply_triggers import normalise

log = get_logger(__name__)

ASKED_FOR_TEAM = "Asked for the team"       # an executive task the customer asked for
RATE_PREFIX = "party:rate:"
# In PartyOrder.nudges_sent: delivered after WhatsApp's 24 hours, so the
# feedback question could not go yet.
FEEDBACK_WAITS = "feedback:waiting"
LATER_PREFIX = "party:later:"
LATER_WORDS_DAYS = {"tomorrow": 1, "in 3 days": 3, "3 days": 3, "next week": 7, "in a week": 7,
                    "a week": 7}
LATER_AT_PREFIX = "party:at:"
LATER_WORDS_HOURS = {"morning": 10, "afternoon": 14, "evening": 18, "night": 19}
SAVE_YES_WORDS = {"yes", "y", "yes save it", "save", "save it", "ok", "okay", "sure"}
SAVE_NO_WORDS = {"no", "n", "no thanks", "dont", "don't", "do not save"}


# --- the entry point ---------------------------------------------------------------
async def handle(session: AsyncSession, ev: InboundEvent, cfg: PartyConfig,
                 order: PartyOrder | None = None) -> str:
    """Answer one message. Returns what happened, for the log."""
    tap = ev.reply_id or ""
    said = normalise(ev.text or ev.reply_title or "")
    keyword = cfg.has_keyword(ev.reply_title or ev.text) and not tap.startswith(c.PREFIX)

    if tap.startswith(RATE_PREFIX):
        return await _feedback_tap(session, ev, cfg, order)
    if tap.startswith(c.REORDER_PREFIX):
        return await reorder(session, ev, cfg, order)

    if order is not None and order.is_paid:
        # A confirmed customer who mentions the party ("the party was great",
        # "when will my party order arrive?") is not planning a new one: only
        # the keyword by itself, or the button, starts again.
        keyword = keyword and cfg.is_keyword(ev.reply_title or ev.text)
    wants_start = keyword or tap == c.B_START.id
    fresh = order is None or (wants_start and order.is_paid)
    if fresh:
        order = await orders.create(session, ev.whatsapp_number, profile_name=ev.contact_name)
    elif ev.contact_name and not order.profile_name:
        order.profile_name = " ".join(ev.contact_name.split())[:120]
    order.last_inbound_at = now()
    touch(order)
    # Meta Conversions API (services/capi.py): the ad's click id, kept with the
    # order; a new party lead from an ad is a lead for Meta too.
    clid = capi.clid_of(ev.referral)
    if not clid and fresh:
        # Gallabox's own bot can answer the ad click: the "Party Order" tap on
        # its menu carries no ad, so the click kept by the webhook is used.
        from app.services.conversation.engine import earlier_ad_click
        click = await earlier_ad_click(session, ev)
        clid = capi.clid_of(click.referral) if click else None
    if clid and order.ctwa_clid != clid:
        order.ctwa_clid = clid
    if fresh and order.ctwa_clid and order.source == "WhatsApp":
        # Where the lead came from (the flow image: Ad / Website / Google /
        # Referral): a click-to-WhatsApp ad is the one WhatsApp tells us of.
        order.source = "Meta ad"
    if fresh and order.ctwa_clid:
        await capi.record(session, capi.LEAD, f"party-lead:{order.number}", order.ctwa_clid,
                          content="Party order")
    await event(session, order, "said", _said(ev), data={"reply_id": tap or None})

    if said in c.STOP_WORDS:
        order.opted_out = True
        order.retarget_tag = c.RT_SUPPRESSED
        order.followup_at = None
        await sending.text(session, order, c.say(cfg, "stopped"), what="stopped")
        return "stopped"
    if order.opted_out and wants_start:
        order.opted_out = False
        order.retarget_tag = None

    # Track Existing Order answers even while the team has the chat: it only
    # tells them where their order is.
    if tap == c.B_TRACK.id or (said in c.TRACK_WORDS and order.step not in c.TYPING_STEPS):
        return await track(session, order, cfg)

    if order.with_team and wants_start and not order.needs_executive:
        # The executive closed the task without handing the chat back, and the
        # customer is starting again: the bot answers, or nobody ever would.
        order.with_team = False
        await event(session, order, "team",
                    "Back with the bot: the customer started again after the task was closed")
    if order.with_team:
        # A person has this chat. The bot says nothing until they hand it back.
        log.info("party_with_team_silent", number=order.number)
        return "with team"

    if tap == c.B_TEAM.id or (said in c.TEAM_WORDS and order.step not in c.TYPING_STEPS):
        await to_team(session, order, cfg,
                      f"{ASKED_FOR_TEAM} at {c.STEP_LABELS[order.step]}")
        return "to team"

    if tap == c.B_START.id:
        return await start(session, order, cfg)
    if keyword:
        if fresh:
            return await welcome(session, order, cfg)
        return await resume(session, order, cfg)

    handler = STEPS.get(order.step, resume)
    return await handler(session, order, cfg, ev, said)


def _said(ev: InboundEvent) -> str:
    if ev.reply_id:
        return f"[tapped] {ev.reply_title or ev.reply_id}"
    if ev.kind is InboundKind.MEDIA:
        return "[sent a photo, voice note or file]"
    if ev.kind is InboundKind.LOCATION:
        return "[shared a location]"
    return (ev.text or "").strip()[:600]


# --- 1-2: entry and details ---------------------------------------------------------
async def welcome(session, order, cfg) -> str:
    await sending.buttons(session, order, c.say(cfg, "welcome"), [c.B_START, c.B_TRACK],
                          what="welcome")
    order.step = c.WELCOME
    return "welcome"


# --- Track Existing Order ---------------------------------------------------------------
TRACK_SHOWN = 3


def status_of(order: PartyOrder) -> str:
    """Where a party order is, in the customer's words."""
    stage = order.stage
    if order.fulfilment == "delivered" or stage == c.DELIVERED:
        return "Delivered 🎉"
    if order.is_paid:
        return {"allocated": "Confirmed - the kitchen has your order",
                "preparing": "Being prepared 👩‍🍳",
                "packed": "Packed and ready",
                "dispatched": "On the way 🚚"}.get(order.fulfilment or "",
                                                   "Confirmed and paid ✅")
    if order.closed_at is not None:
        return "Closed"
    if stage in (c.BULK_REVIEW, c.EXECUTIVE):
        return "With our party team - your quote will come here shortly"
    if stage in (c.QUOTE_SENT, c.PAYMENT_PENDING):
        return "Waiting for your payment"
    return "Being planned - not confirmed yet"


def _worth_tracking(order: PartyOrder) -> bool:
    """An order with something in it: not a lead that only said hello."""
    return bool(order.is_paid or order.items or order.event_date or order.submitted_at)


async def track(session, order, cfg) -> str:
    """Track Existing Order: the status of their latest party orders, with
    the one thing they can do next (open the page, pay, follow the rider)."""
    from sqlalchemy import select

    rows = (await session.execute(
        select(PartyOrder).where(PartyOrder.whatsapp_number == order.whatsapp_number)
        .order_by(PartyOrder.created_at.desc()).limit(12))).scalars().all()
    found = [row for row in rows if _worth_tracking(row)][:TRACK_SHOWN]
    if not found:
        await sending.buttons(session, order, c.say(cfg, "track_none"), [c.B_START],
                              what="track_none")
        return "tracked: none"
    body = "\n\n".join(
        c.say(cfg, "track", number=row.number, status=status_of(row),
              event=orders.event_line(row) or "Event details not added yet",
              first=orders.first(row))
        for row in found)
    latest = found[0]
    tracking_url = (latest.courier or {}).get("tracking_url") if latest.is_paid else None
    if tracking_url and latest.fulfilment == "dispatched":
        await sending.link(session, order, body, url=tracking_url, label="Track delivery",
                           what="track")
    elif latest.closed_at is None and not latest.is_paid \
            and latest.stage in (c.QUOTE_SENT, c.PAYMENT_PENDING):
        await sending.link(session, order, body, url=sending.pay_url(latest), label=c.PAY_NOW,
                           what="track")
    elif latest.closed_at is None and not latest.is_paid \
            and latest.stage not in (c.BULK_REVIEW, c.EXECUTIVE):
        await sending.link(session, order, body, url=sending.page_url(latest),
                           label=c.OPEN_MENU, what="track")
    else:
        await sending.buttons(session, order, body, [c.B_START, c.B_TEAM], what="track")
    await event(session, order, "page", f"Tracked {len(found)} order(s): "
                + ", ".join(f"{row.number} {status_of(row)}" for row in found))
    return f"tracked: {len(found)}"


async def start(session, order, cfg) -> str:
    """Start Party Order: the name when we lack it, else straight on."""
    if not order.customer_name:
        await sending.text(session, order, c.say(cfg, "ask_name"), what="ask_name")
        order.step = c.ASK_NAME
        return "asked name"
    return await _after_name(session, order, cfg)


async def _after_name(session, order, cfg) -> str:
    if not cfg.ask_proceed:
        return await _after_yes(session, order, cfg)
    await sending.buttons(
        session, order,
        c.say(cfg, "proceed", first=orders.first(order), number=orders.masked(order)),
        proceed_buttons(cfg), what="proceed")
    order.step = c.PROCEED
    return "asked to proceed"


def proceed_buttons(cfg) -> list:
    """Yes, Proceed, with Later and No when Settings shows them."""
    return [c.B_YES, c.B_LATER, c.B_NO] if cfg.proceed_choices else [c.B_YES]


async def _after_yes(session, order, cfg) -> str:
    order.response_tag = c.RESP_YES
    order.followup_at = None
    if order.retarget_tag == c.RT_LATER:
        order.retarget_tag = None
    if order.stage in (c.QUOTE_SENT, c.PAYMENT_PENDING) and order.payment_requested_at:
        # Back from a Later they asked for at Pay Now: Pay Now again, or the
        # team when the link has lapsed meanwhile.
        order.step = c.PAY
        return await _at_pay(session, order, cfg, None, "")
    if cfg.ask_email and not order.email:
        await sending.buttons(session, order, c.say(cfg, "ask_email"), [c.B_SKIP_EMAIL],
                              what="ask_email")
        order.step = c.ASK_EMAIL
        return "asked email"
    return await send_link(session, order, cfg)


async def send_link(session, order, cfg, key: str = "link") -> str:
    await sending.page_link(session, order, cfg, key)
    order.step = c.ON_PAGE
    await move(session, order, c.LINK_SENT, forward_only=True)
    return "link sent"


async def _at_welcome(session, order, cfg, ev, said) -> str:
    if said in c.YES_WORDS or said == normalise(c.B_START.title):
        return await start(session, order, cfg)
    return await welcome(session, order, cfg)


async def _at_name(session, order, cfg, ev, said) -> str:
    name = None if ev.kind is not InboundKind.TEXT or cfg.has_keyword(ev.text) \
        else clean_name(ev.text)
    if name is None or "?" in ev.text or len(name.split()) > 5:
        await sending.text(session, order, c.say(cfg, "name_reask"), what="name_reask")
        return "name re-asked"
    order.customer_name = name.title() if name.islower() or name.isupper() else name
    await event(session, order, "detail", f"Name: {order.customer_name}")
    return await _after_name(session, order, cfg)


async def _at_proceed(session, order, cfg, ev, said) -> str:
    tap = ev.reply_id or ""
    if tap == c.B_YES.id or (not tap and said in c.YES_WORDS):
        return await _after_yes(session, order, cfg)
    if tap == c.B_NO.id or (not tap and said in c.NO_WORDS):
        return await _declined(session, order, cfg)
    if tap == c.B_LATER.id or (not tap and said in c.LATER_WORDS):
        return await ask_later(session, order, cfg)
    return await _after_name(session, order, cfg)


async def ask_later(session, order, cfg) -> str:
    """Later (at any step before payment): which day to check back."""
    order.response_tag = c.RESP_LATER
    await sending.buttons(session, order, c.say(cfg, "later_ask"), list(c.LATER_CHOICES),
                          what="later_ask")
    order.step = c.LATER_WHEN
    return "asked when"


async def _declined(session, order, cfg) -> str:
    """They said no: a thank-you, and the order is closed (no more reminders)."""
    order.response_tag = c.RESP_NO
    await sending.text(session, order, c.say(cfg, "declined", first=orders.first(order)),
                       what="declined")
    await orders.close(session, order, "declined by the customer")
    return "declined"


async def _at_later(session, order, cfg, ev, said) -> str:
    tap = ev.reply_id or ""
    if tap == c.B_NO.id or (not tap and said in c.NO_WORDS):
        return await _declined(session, order, cfg)
    days = None
    if tap.startswith(LATER_PREFIX) and tap[len(LATER_PREFIX):].isdigit():
        days = int(tap[len(LATER_PREFIX):])
    elif said in LATER_WORDS_DAYS:
        days = LATER_WORDS_DAYS[said]
    elif said.isdigit() and 1 <= int(said) <= 90:
        days = int(said)
    if said in c.YES_WORDS:
        return await _after_yes(session, order, cfg)
    if days is None:
        await sending.buttons(session, order, c.say(cfg, "later_ask"), list(c.LATER_CHOICES),
                              what="later_ask")
        return "asked when again"
    # The day is kept at once (at the usual hour), so an unanswered time
    # question still brings the check-in; then the time of day is asked.
    when = _later_at(cfg, days, _default_hour(cfg))
    _keep_later(order, cfg, when)
    order.step = c.LATER_TIME
    await event(session, order, "detail", f"Later: check back {when:%a %d %b}")
    await sending.buttons(session, order,
                          c.say(cfg, "later_time", day=_day(when)), list(c.LATER_TIMES),
                          what="later_time")
    return "asked what time"


async def _at_later_time(session, order, cfg, ev, said) -> str:
    """The time of day for the Later check-in (a button, or typed: "evening",
    "5 pm", "17:30")."""
    tap = ev.reply_id or ""
    if tap == c.B_NO.id or (not tap and said in c.NO_WORDS):
        return await _declined(session, order, cfg)
    if not tap and said in c.YES_WORDS:
        return await _after_yes(session, order, cfg)
    at = None
    if tap.startswith(LATER_AT_PREFIX) and tap[len(LATER_AT_PREFIX):].isdigit():
        at = (int(tap[len(LATER_AT_PREFIX):]), 0)
    elif not tap:
        at = _typed_time(said)
    due = orders.aware(order.followup_at)
    if at is None or due is None:
        if due is None:
            return await ask_later(session, order, cfg)
        await sending.buttons(session, order, c.say(cfg, "later_time", day=_day(due.astimezone(cfg.tz))),
                              list(c.LATER_TIMES), what="later_time")
        return "asked what time again"
    hour, minute = at
    hour = min(max(hour, cfg.send_from_hour), cfg.send_until_hour - 1)
    local = due.astimezone(cfg.tz)
    when = datetime.combine(local.date(), time(hour=hour, minute=minute if hour == at[0] else 0),
                            tzinfo=cfg.tz)
    _keep_later(order, cfg, when)
    order.step = c.IDLE
    await event(session, order, "detail", f"Later: check back {when:%a %d %b, %I:%M %p}")
    await sending.text(session, order, c.say(cfg, "later_set", when=_day(when, with_time=True)),
                       what="later_set")
    return "later set"


def _default_hour(cfg) -> int:
    return max(cfg.send_from_hour, 10)


def _later_at(cfg, days: int, hour: int) -> datetime:
    return datetime.combine(rules.today(cfg) + timedelta(days=min(days, 90)),
                            time(hour=hour), tzinfo=cfg.tz)


def _keep_later(order, cfg, when: datetime) -> None:
    """The check-in's moment, the Later tags and the follow-up's owner."""
    order.followup_at = when.astimezone(timezone.utc)
    order.response_tag = c.RESP_LATER
    order.retarget_tag = c.RT_LATER
    if cfg.later_owner and not order.executive_name:
        order.executive_name = cfg.later_owner


def _day(when: datetime, *, with_time: bool = False) -> str:
    """"Saturday, 20 December" (", 6:00 PM" too)."""
    text = when.strftime("%A, %d %B").replace(" 0", " ")
    if with_time:
        text += ", " + when.strftime("%I:%M %p").lstrip("0")
    return text


def _typed_time(said: str) -> tuple[int, int] | None:
    """A time of day they typed: "evening", "5", "5 pm", "5:30pm", "17:30"."""
    import re

    if said in LATER_WORDS_HOURS:
        return LATER_WORDS_HOURS[said], 0
    found = re.fullmatch(r"(?:at\s+)?(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?", said)
    if not found:
        return None
    hour, minute, half = int(found.group(1)), int(found.group(2) or 0), found.group(3)
    if minute > 59 or hour > 23:
        return None
    if half == "pm" and hour < 12:
        hour += 12
    elif half == "am" and hour == 12:
        hour = 0
    elif half is None and 1 <= hour <= 7:
        hour += 12                       # "5": the evening, not 5 in the morning
    return hour, minute


async def _at_email(session, order, cfg, ev, said) -> str:
    if ev.reply_id == c.B_SKIP_EMAIL.id or said in {"skip", "no", "none", "no email"}:
        return await send_link(session, order, cfg)
    email = clean_email(ev.text) if ev.kind is InboundKind.TEXT else None
    if email is None:
        await sending.buttons(session, order, c.say(cfg, "email_reask"), [c.B_SKIP_EMAIL],
                              what="email_reask")
        return "email re-asked"
    order.email = email
    await event(session, order, "detail", "Email given")
    return await send_link(session, order, cfg)


# --- 3-5: the page, the quote, the payment -------------------------------------------
async def _on_page(session, order, cfg, ev, said) -> str:
    if not ev.reply_id and said in c.NO_WORDS:
        # "No" to a reminder's "are you still planning your order with us?"
        return await _declined(session, order, cfg)
    if ev.reply_id == c.B_LATER.id or (not ev.reply_id and said in c.LATER_WORDS):
        return await ask_later(session, order, cfg)
    return await send_link(session, order, cfg, "link_again")


async def _at_pay(session, order, cfg, ev, said) -> str:
    tap = (ev.reply_id or "") if ev is not None else ""
    quoted = order.quoted_at is not None
    if tap == c.B_QUOTE_CHANGE.id or (quoted and not tap and said in c.CHANGE_WORDS):
        return await quote_changes(session, order, cfg)
    if tap == c.B_NO.id or (not tap and said in c.NO_WORDS):
        # No at Pay Now (the flow image, B: "Mark as declined, stop this
        # journey"): the link is closed so nobody pays it later.
        await payments.withdraw(session, order, "Declined at Pay Now")
        return await _declined(session, order, cfg)
    if tap == c.B_LATER.id or (not tap and said in c.LATER_WORDS):
        return await ask_later(session, order, cfg)
    if not payments.link_open(order):
        await to_team(session, order, cfg, "Wrote after the payment link expired")
        return "to team"
    if tap == c.B_QUOTE_OK.id or (quoted and not tap and said in c.ACCEPT_WORDS):
        await event(session, order, "quote", f"Accepted the quote ({rules.show(order.total)})")
        await sending.link(
            session, order,
            c.say(cfg, "quote_accepted", first=orders.first(order), number=order.number,
                  total=rules.show(order.total), hours=cfg.payment_link_hours),
            url=sending.pay_url(order), label=c.PAY_SECURELY, what="quote_accepted")
        return "quote accepted"
    await sending.link(
        session, order,
        c.say(cfg, "pay_again", number=order.number, total=rules.show(order.total)),
        url=sending.pay_url(order), label=c.PAY_NOW, what="pay_again")
    return "pay link again"


async def _at_paid(session, order, cfg, ev, said) -> str:
    await sending.buttons(
        session, order,
        f"Your party order *{order.number}* is confirmed"
        + (f" for {orders.event_line(order)}" if orders.event_line(order) else "")
        + ". Need anything? Our team is here.", [c.B_TEAM], what="paid_status")
    return "paid status"


async def resume(session, order, cfg, ev=None, said: str = "") -> str:
    """Pick the journey up where it stands (they sent the keyword again, or
    something no step expected)."""
    step = order.step
    if step == c.ASK_NAME:
        return await start(session, order, cfg)
    if step == c.PROCEED:
        return await _after_name(session, order, cfg)
    if step == c.ASK_EMAIL:
        return await _after_yes(session, order, cfg)
    if step == c.ON_PAGE:
        return await send_link(session, order, cfg, "link_again")
    if step == c.PAY:
        return await _at_pay(session, order, cfg, ev, said)
    if step == c.PAID:
        return await _at_paid(session, order, cfg, ev, said)
    if step == c.FEEDBACK:
        return await ask_feedback(session, order, cfg)
    if step == c.REVIEW:
        await sending.buttons(
            session, order,
            f"Your party order *{order.number}* is with our party team for review. Your quote "
            "will arrive here shortly.", [c.B_TEAM], what="review_status")
        return "review status"
    if order.response_tag == c.RESP_LATER and order.customer_name:
        # Back sooner than the date they chose.
        return await _after_yes(session, order, cfg)
    return await welcome(session, order, cfg)


async def quote_changes(session, order, cfg) -> str:
    """Request Changes on the quote: they type what to change, and the team
    (who sees it in Gallabox and on the order's timeline) sends a new quote."""
    await sending.text(session, order, c.say(cfg, "quote_changes", first=orders.first(order)),
                       what="quote_changes")
    await event(session, order, "quote", "Asked for changes to the quote")
    await to_team(session, order, cfg, "Asked for changes to the quote", tell=False)
    return "quote changes"


# --- the team ---------------------------------------------------------------------------
async def after_closing(session: AsyncSession, ev: InboundEvent, cfg: PartyConfig,
                        order: PartyOrder) -> str:
    """A customer writes after the team closed their party order (router:
    within orders.CLOSED_REPLY_DAYS). Told once that it is closed, with Start
    Party Order and Talk to our team; asking for the team, or writing again
    within orders.CLOSED_REPLY_HOURS, reopens it for the team (owner, 17 Dec
    2026: before, nobody answered at all)."""
    said = normalise(ev.text or ev.reply_title or "")
    order.last_inbound_at = now()
    await event(session, order, "said", _said(ev), data={"reply_id": ev.reply_id or None})
    if said in c.STOP_WORDS:
        order.opted_out = True
        order.retarget_tag = c.RT_SUPPRESSED
        order.followup_at = None
        await sending.text(session, order, c.say(cfg, "stopped"), what="stopped")
        return "stopped"
    wants_team = ev.reply_id == c.B_TEAM.id or said in c.TEAM_WORDS
    if wants_team or await orders.told_closed_lately(session, order):
        await orders.reopen(session, order, "The customer wrote after the order was closed")
        await to_team(session, order, cfg, "Wrote again after the order was closed")
        return "after closing: to the team"
    await sending.buttons(session, order, c.say(cfg, "closed_again", number=order.number,
                                                first=orders.first(order)),
                          (c.B_START, c.B_TEAM), what="closed again")
    await event(session, order, "closed_reply", "Told the order is closed")
    return "after closing: told it is closed"


async def to_team(session, order, cfg, reason: str, *, tell: bool = True) -> None:
    """Hand the chat to an executive: the bot goes quiet until handed back."""
    if tell:
        await sending.text(session, order, c.say(cfg, "team", first=orders.first(order)),
                           what="team")
    order.with_team = True
    if await orders.need_executive(session, order, reason):
        await sending.alert_team(session, order, cfg, "needs an executive")
    await sending.handover(order, f"Party order {order.number}: {reason}")


async def submitted(session, order, cfg, promotion=None) -> str:
    """The page's Confirm (web.py): a standard order gets Pay Now; a bulk or
    custom one goes to an executive for a quote. `promotion`: the coupon the
    customer applied, already checked (coupons.current)."""
    from app.party import coupons

    reasons = rules.bulk_reasons(order, cfg)
    order.submitted_at = now()
    order.bulk_reasons = reasons
    touch(order)
    if not reasons and not payments.can_pay(order, cfg):
        reasons = ["online payment is not set up"]
    bill = rules.totals(order, cfg, promotion)
    if reasons:
        order.order_type = rules.BULK
        # The menu's sum with their coupon, for the executive: the quote
        # decides the discount, and only then is the code used.
        rules.apply(order, bill)
        order.promotion_id, order.promo_title = None, None
        order.step = c.REVIEW
        order.retarget_tag = c.RT_BULK
        await move(session, order, c.BULK_REVIEW)
        await sending.text(session, order, c.say(
            cfg, "review", first=orders.first(order), number=order.number,
            why=", ".join(reasons[:3])), what="review")
        await to_team(session, order, cfg, "Bulk / custom order: " + "; ".join(reasons),
                      tell=False)
        return rules.BULK
    order.order_type = rules.STANDARD
    rules.apply(order, bill)
    coupons.keep(order, promotion, bill)
    await payments.request(session, order, cfg)
    return rules.STANDARD


# --- 6: after the event -------------------------------------------------------------------
async def fulfilment(session, order, cfg, status: str, *, by: str) -> bool:
    """A kitchen / packing / delivery update from the admin page, told to the
    customer. Delivered also asks for feedback. False when the update is saved
    but WhatsApp could not carry it (the 24 hours are over, no template)."""
    order.fulfilment = status
    await event(session, order, "team", f"{c.FULFILMENT[status]} (by {by})")
    body = c.say(cfg, status, first=orders.first(order), number=order.number,
                 kitchen=order.outlet_name or "our kitchen")
    tracking = (order.courier or {}).get("tracking_url")
    if status == "dispatched" and tracking:
        body += f"\n\nTrack it here: {tracking}"
    # Inside WhatsApp's 24 hours the bot's own words; after them, the
    # template chosen for this update on the Nudges tab.
    told = await sending.update(session, order, cfg, status, body)
    if status == "delivered":
        order.delivered_at = now()
        await move(session, order, c.DELIVERED)
        await ask_feedback(session, order, cfg)
    return bool(told)


async def ask_feedback(session, order, cfg) -> str:
    choices = [c.Button(f"{RATE_PREFIX}{key}:{order.number}", title)
               for key, title in c.RATINGS.items()]
    order.step = c.FEEDBACK
    if not sending.in_window(order):
        # WhatsApp would not carry the buttons now. The step is kept: when
        # they answer the delivery message, they are asked then.
        await event(session, order, "not_sent",
                    "feedback_ask: WhatsApp's 24-hour window is closed. They are asked "
                    "when they next write.", data={"what": "feedback_ask"})
        order.nudges_sent = {**(order.nudges_sent or {}), FEEDBACK_WAITS: 1}
        return "feedback waits"
    order.nudges_sent = {k: v for k, v in (order.nudges_sent or {}).items()
                         if k != FEEDBACK_WAITS}
    await sending.buttons(session, order, c.say(cfg, "feedback_ask", first=orders.first(order)),
                          choices, what="feedback_ask")
    return "asked feedback"


async def _feedback_tap(session, ev, cfg, current) -> str:
    """A rating button: it names its own order, which may not be their newest."""
    rating, _, number = (ev.reply_id or "")[len(RATE_PREFIX):].partition(":")
    order = await orders.by_number(session, number) if number else current
    if order is None or order.whatsapp_number != orders.digits(ev.whatsapp_number) \
            or rating not in c.RATINGS:
        return "feedback ignored"
    order.last_inbound_at = now()
    await event(session, order, "said", f"[tapped] {c.RATINGS[rating]}")
    return await _rated(session, order, cfg, rating)


async def _rated(session, order, cfg, rating: str) -> str:
    order.feedback_rating = rating
    await event(session, order, "detail", f"Feedback: {c.RATINGS[rating]}")
    if rating == "poor":
        await sending.text(session, order,
                           c.say(cfg, "feedback_poor", first=orders.first(order)),
                           what="feedback_poor")
        order.step = c.PAID
        await to_team(session, order, cfg, "Poor feedback after delivery", tell=False)
        return "poor feedback"
    return await ask_review(session, order, cfg)


async def ask_review(session, order, cfg) -> str:
    """After a Great / Good rating: a few words of review (Skip is offered)."""
    order.step = c.REVIEW_TEXT
    await sending.buttons(session, order, c.say(cfg, "review_ask", first=orders.first(order)),
                          [c.B_SKIP_REVIEW], what="review_ask")
    return "asked review"


async def _at_review(session, order, cfg, ev, said) -> str:
    if ev.reply_id != c.B_SKIP_REVIEW.id and said not in {"skip", "no", "no thanks"} \
            and ev.kind is InboundKind.TEXT and ev.text.strip():
        order.feedback_text = ev.text.strip()[:600]
        await event(session, order, "detail", "Review written")
    return await ask_consent(session, order, cfg)


async def ask_consent(session, order, cfg) -> str:
    """The flow image, step 11: save the order for their next event, only
    with their yes."""
    order.step = c.CONSENT
    await sending.buttons(session, order, c.say(cfg, "consent_ask", first=orders.first(order)),
                          [c.B_SAVE_YES, c.B_SAVE_NO], what="consent_ask")
    return "asked consent"


async def _at_consent(session, order, cfg, ev, said) -> str:
    tap = ev.reply_id or ""
    if tap == c.B_SAVE_YES.id or (not tap and said in SAVE_YES_WORDS):
        order.save_consent = True
    elif tap == c.B_SAVE_NO.id or (not tap and said in SAVE_NO_WORDS):
        order.save_consent = False
    else:
        return await ask_consent(session, order, cfg)
    await event(session, order, "detail",
                "Saved for next time: " + ("yes" if order.save_consent else "no"))
    return await _thanked(session, order, cfg)


async def _thanked(session, order, cfg) -> str:
    """The last word after the feedback: Reorder (when they let us keep the
    order) and Plan next event; the order is complete."""
    if order.save_consent:
        choices = [c.Button(f"{c.REORDER_PREFIX}{order.number}", c.REORDER_TITLE), c.B_PLAN_NEXT]
        key = "feedback_thanks"
    else:
        choices, key = [c.B_PLAN_NEXT], "feedback_thanks_unsaved"
    await sending.buttons(session, order, c.say(cfg, key, first=orders.first(order)), choices,
                          what=key)
    await orders.close(session, order, "completed")
    return "feedback"


async def reorder(session, ev, cfg, current) -> str:
    """Reorder: a new party order with the dishes, food choice, cuisines,
    guests and address of one they let us save. The new event's date and
    meals are chosen on the page; prices are today's (the page reprices)."""
    number = (ev.reply_id or "")[len(c.REORDER_PREFIX):]
    old = await orders.by_number(session, number) if number else None
    mine = old is not None and old.whatsapp_number == orders.digits(ev.whatsapp_number)
    order = current if current is not None and not current.is_paid and not current.items \
        else await orders.create(session, ev.whatsapp_number, profile_name=ev.contact_name,
                                 source="Reorder")
    order.last_inbound_at = now()
    touch(order)
    await event(session, order, "said", _said(ev), data={"reply_id": ev.reply_id or None})
    if not mine or not old.save_consent or not old.items:
        await sending.buttons(session, order, c.say(cfg, "reorder_none", first=orders.first(order)),
                              [c.B_START], what="reorder_none")
        order.step = c.WELCOME
        return "reorder: nothing saved"
    order.customer_name = order.customer_name or old.customer_name
    order.email = order.email or old.email
    # The dishes without their old meal: the new event's meals decide (a dish
    # with no meal goes to the first one, sessions.py).
    order.items = [{k: v for k, v in line.items() if k != "meal"}
                   for line in old.items or [] if isinstance(line, dict)]
    order.food_preference, order.cuisines = old.food_preference, old.cuisines
    order.guest_count, order.event_type = old.guest_count, old.event_type
    # The address is filled in; the page checks it against today's kitchens.
    order.postal_code, order.address = old.postal_code, old.address
    order.latitude, order.longitude = old.latitude, old.longitude
    order.special_instructions = old.special_instructions
    await event(session, order, "detail", f"Reorder of {old.number}")
    await sending.link(session, order,
                       c.say(cfg, "reorder", first=orders.first(order), number=order.number,
                             previous=old.number),
                       url=sending.page_url(order), label=c.OPEN_MENU, what="reorder")
    order.step = c.ON_PAGE
    await move(session, order, c.LINK_SENT, forward_only=True)
    return "reorder"


async def remind_start(session, order, cfg, body: str) -> bool:
    """The "not started" reminder: their own words, then the question the bot
    is waiting on asked again with its buttons."""
    step = order.step
    if step == c.WELCOME:
        return await sending.buttons(session, order, body, [c.B_START, c.B_TRACK],
                                     what="nudge_start")
    if step == c.ASK_NAME:
        return await sending.text(session, order, body + "\n\n" + c.say(cfg, "ask_name"),
                                  what="nudge_start")
    if step == c.ASK_EMAIL:
        return await sending.buttons(session, order, body + "\n\n" + c.say(cfg, "ask_email"),
                                     [c.B_SKIP_EMAIL], what="nudge_start")
    if step == c.LATER_WHEN:
        return await sending.buttons(session, order, body + "\n\n" + c.say(cfg, "later_ask"),
                                     list(c.LATER_CHOICES), what="nudge_start")
    return await sending.buttons(session, order, body, proceed_buttons(cfg), what="nudge_start")


async def _at_feedback(session, order, cfg, ev, said) -> str:
    """Typed instead of tapped: the words are kept as their feedback."""
    words = {normalise(title): key for key, title in c.RATINGS.items()}
    if said in words:
        return await _rated(session, order, cfg, words[said])
    if (order.nudges_sent or {}).get(FEEDBACK_WAITS):
        # They were never asked (the 24 hours were over at delivery): this
        # "thank you" is not their feedback. Ask now that WhatsApp carries it.
        return await ask_feedback(session, order, cfg)
    if ev.kind is InboundKind.TEXT and ev.text.strip():
        # Their own words, with no rating put in their mouth.
        order.feedback_text = ev.text.strip()[:600]
        await event(session, order, "detail", "Feedback written")
        return await ask_consent(session, order, cfg)
    return await ask_feedback(session, order, cfg)


STEPS = {
    c.IDLE: resume, c.DONE: resume, c.REVIEW: resume,
    c.WELCOME: _at_welcome, c.ASK_NAME: _at_name, c.PROCEED: _at_proceed,
    c.LATER_WHEN: _at_later, c.ASK_EMAIL: _at_email, c.ON_PAGE: _on_page,
    c.PAY: _at_pay, c.PAID: _at_paid, c.FEEDBACK: _at_feedback,
    c.LATER_TIME: _at_later_time, c.REVIEW_TEXT: _at_review, c.CONSENT: _at_consent,
}
