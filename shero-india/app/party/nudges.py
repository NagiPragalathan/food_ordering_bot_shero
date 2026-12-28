"""Stage-wise follow-ups for party orders, run every few minutes (job
`party_nudges`).

For each open, unpaid order that is not with an executive:

    Later       "check back on <day> at <time>": the bot asks again then
                (Yes, Proceed / Later / No); the stage's clock starts again
                from that check-in, so no reply brings reminders and then an
                executive
    Nudges      quiet at a stage: its reminders, timed from the customer's
                last move (PartyConfig.nudge_hours, the retargeting table):
                  not started    1 h, 24 h      (tapped Party Order, then quiet)
                  event details  1 h, 24 h      location  2 h, 24 h
                  menu           6 h, 24 h      cart      3 h, 24 h
                  quote          4 h, 24 h      payment   1 h, 12 h
    Escalation  still quiet after the stage's limit (escalate_hours): the
                order becomes an executive's task, once
    Payment     Pay Now past its time: Razorpay is asked, then the link is
                closed and the order goes to an executive; a failed try on
                an open link goes to an executive at once

Reminders go out only inside the sending hours. WhatsApp delivers an ordinary
message only within 24 hours of the customer's last one; a reminder due after
that goes as the approved template the Nudges tab chose for it (like the
other bots' Nudges), and is recorded as not sent when there is none. The
escalation still happens on time either way.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.party import config, orders, payments, rules, sending
from app.party import content as c
from app.party.config import PartyConfig
from app.party.orders import aware, event, now

log = get_logger(__name__)

BATCH = 300
NO_RESPONSE = orders.NO_RESPONSE


async def run(session: AsyncSession, at: datetime | None = None) -> int:
    """One pass over the open orders; returns how many were acted on."""
    cfg = await config.load(session, fresh=True)
    if not cfg.is_on:
        return 0
    at = at or now()
    # Every open order, a batch at a time: a fixed "oldest 300" would stop
    # reaching newer orders once that many leads sit open (a CSV upload).
    ids = (await session.execute(
        select(PartyOrder.id).where(PartyOrder.closed_at.is_(None), PartyOrder.paid_at.is_(None))
        .order_by(PartyOrder.last_activity_at))).scalars().all()
    done = 0
    for start in range(0, len(ids), BATCH):
        rows = (await session.execute(
            select(PartyOrder).where(PartyOrder.id.in_(ids[start:start + BATCH]))
            .order_by(PartyOrder.last_activity_at))).scalars().all()
        for order in rows:
            if not cfg.answers(order.whatsapp_number):
                continue
            # Read now: a failed step is rolled back, which leaves the order
            # unreadable in the handler below (reading it there raised an
            # error of its own and stopped the pass: SFT, 7 Dec 2026).
            key, number = order.id, order.number
            try:
                async with session.begin_nested():
                    # Write first: SQLite refuses a write at once ("database
                    # is locked", no waiting) from a transaction that has only
                    # read so far, if another writer started meanwhile. The
                    # step reads, sends on WhatsApp, then records it: refused
                    # there, the send is never recorded and goes again on the
                    # next pass. Holding the write lock from the start, other
                    # writers wait the moment the send takes. (Nothing
                    # changes, updated_at included.)
                    await session.execute(
                        update(PartyOrder).where(PartyOrder.id == key)
                        .values(number=PartyOrder.number, updated_at=PartyOrder.updated_at)
                        .execution_options(synchronize_session=False))
                    if await one(session, order, cfg, at):
                        done += 1
            except Exception as exc:  # noqa: BLE001 - one order never stops the rest
                log.error("party_nudge_failed", number=number, error=str(exc),
                          kind=type(exc).__name__)
            # Saved per order: the database has one writer (SQLite), and a
            # batch of sends in one transaction locks every other request out.
            await session.commit()
    if done:
        log.info("party_nudges_run", acted=done)
    return done


def sending_hours(cfg: PartyConfig, at: datetime) -> bool:
    return cfg.send_from_hour <= at.astimezone(cfg.tz).hour < cfg.send_until_hour


async def one(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, at: datetime) -> bool:
    if order.payment_status == payments.LINK_SENT:
        expires = aware(order.payment_link_expires_at)
        if expires is not None and expires <= at:
            await payments.lapse(session, order, cfg)
            return True
        if await payments.check_failed(session, order, cfg, at):
            return True
    if order.with_team or order.opted_out:
        return False
    if order.followup_at is not None:
        return await _later(session, order, cfg, at)
    return await _stage(session, order, cfg, at)


async def _later(session, order: PartyOrder, cfg: PartyConfig, at: datetime) -> bool:
    """The day they asked to be written to again."""
    due = aware(order.followup_at)
    if due is None or due > at or not sending_hours(cfg, at):
        return False
    order.followup_at = None
    order.nudged_at = at
    if not sending.in_window(order, at):
        # WhatsApp delivers only an approved template now; their reply opens
        # the window, and the bot asks "Shall we plan your event?" again.
        if cfg.later_template and await sending.template(
                session, order, cfg.later_template, sending.template_values(order),
                what="later_due"):
            order.step = c.PROCEED
            _restart_clock(order, at)
            await event(session, order, "nudge", "Later check-in sent (template)",
                        data={"what": "later_due", "how": "template",
                              "template": cfg.later_template})
            return True
        # Nothing could go: a person calls.
        await event(session, order, "not_sent",
                    "The Later check-in is due, but WhatsApp's 24-hour window is closed",
                    data={"what": "later_due"})
        if await orders.need_executive(session, order,
                                       "Asked to be contacted later: follow up now"):
            await sending.alert_team(session, order, cfg, "asked to be contacted today")
        return True
    from app.party import flow

    ok = await sending.buttons(session, order,
                               c.say(cfg, "later_due", first=orders.first(order)),
                               flow.proceed_buttons(cfg), what="later_due")
    order.step = c.PROCEED
    _restart_clock(order, at)
    await event(session, order, "nudge", "Later check-in sent" if ok else "Later check-in (failed)",
                data={"what": "later_due", "how": "buttons" if ok else ""})
    return True


def _restart_clock(order: PartyOrder, at: datetime) -> None:
    """After the Later check-in its stage starts afresh: its reminders, then
    an executive if they still don't reply (the flow image, F: "Later (any
    stage) ... if no reply at scheduled time")."""
    order.last_activity_at = at
    order.nudges_sent = {k: v for k, v in (order.nudges_sent or {}).items()
                         if k != order.stage and k != f"{order.stage}:escalated"}


class Plan:
    """What is next for a quiet order at its stage, and when."""

    def __init__(self, key: str, tag: str, sent: int, reminder: datetime | None,
                 escalation: datetime | None, limit: float):
        self.key, self.tag, self.sent = key, tag, sent
        self.reminder, self.escalation, self.limit = reminder, escalation, limit


def plan(order: PartyOrder, cfg: PartyConfig) -> Plan | None:
    """The next reminder and the hand-over to an executive, each with its time.

    The wait runs from the customer's last move, or from the moment Pay Now or
    the quote went out when that is later (an executive may quote a day after
    the customer confirmed). Reminders keep their distance from one another: a
    late first one pushes the second back by the gap the settings give them.
    The hand-over comes after the reminders, not with them.
    """
    rule = c.NUDGE_STAGES.get(order.stage)
    since = aware(order.last_activity_at)
    if rule is None or since is None:
        return None
    if order.stage == c.NEW and order.step not in c.START_STEPS:
        return None                    # a lead the bot never wrote to (a CSV import)
    key, tag = rule
    if key in ("quote", "payment"):
        if order.payment_status == payments.EXPIRED:
            return None                # the link is closed: an executive has it (payments.lapse)
        asked = aware(order.payment_requested_at)
        if asked is not None and asked > since:
            since = asked
    waits = [float(w) for w in (cfg.nudge_hours.get(key) or [])] if cfg.reminds(key) else []
    sent = int((order.nudges_sent or {}).get(order.stage, 0))
    last = aware(order.nudged_at) if sent else None
    before = waits[min(sent, len(waits)) - 1] if sent and waits else None

    reminder = None
    if sent < len(waits):
        reminder = since + timedelta(hours=waits[sent])
        if last is not None and before is not None:
            reminder = max(reminder, last + timedelta(hours=max(waits[sent] - before, 0)))

    escalation = None
    limit = float(cfg.escalate_hours.get(key) or 0)
    if limit > 0 and not order.needs_executive and not _escalated(order) \
            and not any(wait < limit for wait in waits[sent:]):
        escalation = since + timedelta(hours=limit)
        if last is not None and before is not None and before < limit:
            escalation = max(escalation, last + timedelta(hours=limit - before))
    return Plan(key, tag, sent, reminder, escalation, limit)


async def _stage(session, order: PartyOrder, cfg: PartyConfig, at: datetime) -> bool:
    todo = plan(order, cfg)
    if todo is None:
        return False
    if todo.reminder is not None and todo.reminder <= at and sending_hours(cfg, at):
        await _nudge(session, order, cfg, todo.key, todo.sent + 1, at)
        order.nudges_sent = {**(order.nudges_sent or {}), order.stage: todo.sent + 1}
        order.nudged_at = at
        order.retarget_tag = todo.tag
        order.response_tag = c.RESP_NONE
        return True
    if todo.escalation is not None and todo.escalation <= at:
        order.response_tag = c.RESP_NONE
        order.retarget_tag = todo.tag
        hours = int(todo.limit) if todo.limit.is_integer() else todo.limit
        await orders.need_executive(
            session, order,
            f"{NO_RESPONSE} for {hours} hours: {c.NUDGE_RULES[todo.key].lower()}")
        order.nudges_sent = {**(order.nudges_sent or {}), f"{order.stage}:escalated": 1}
        await sending.alert_team(session, order, cfg, "no response: please follow up")
        return True
    return False


def _escalated(order: PartyOrder) -> bool:
    return bool((order.nudges_sent or {}).get(f"{order.stage}:escalated"))


async def _nudge(session, order: PartyOrder, cfg: PartyConfig, key: str, which: int,
                 at: datetime) -> bool:
    """Reminder `which` (1, 2...) of rule `key`: the party page's link, or
    Pay Now for a quote or a payment."""
    name = f"nudge_{key}_{min(which, 2)}"
    if not sending.in_window(order, at):
        # Only an approved template reaches them now: the one chosen for it.
        template = cfg.template_for(key, which)
        if not template:
            await event(session, order, "not_sent",
                        f"{c.TEXTS[name][0]}: WhatsApp's 24-hour window is closed and no "
                        "template is chosen for it (Nudges tab)", data={"what": name})
            return False
        ok = await sending.template(
            session, order, template,
            sending.template_values(order, pay=key in ("quote", "payment")), what=name)
        if ok:
            await event(session, order, "nudge", f"{c.TEXTS[name][0]} (template {template})",
                        data={"what": name, "how": "template", "template": template})
        return ok
    body = c.say(cfg, name, first=orders.first(order), number=order.number,
                 event=orders.event_line(order) or "your event",
                 guests=order.guest_count or "your", items=order.quantity,
                 subtotal=rules.show(rules.subtotal(order)),
                 total=rules.show(order.total))
    if key == "start":
        from app.party import flow

        ok = await flow.remind_start(session, order, cfg, body)
    elif key in ("quote", "payment"):
        ok = await sending.link(session, order, body, url=sending.pay_url(order),
                                label=c.VIEW_QUOTE if key == "quote" else c.PAY_NOW, what=name)
    else:
        ok = await sending.link(session, order, body, url=sending.page_url(order),
                                label=c.OPEN_MENU, what=name)
    await event(session, order, "nudge", f"{c.TEXTS[name][0]} ({'sent' if ok else 'failed'})",
                data={"what": name, "how": ("buttons" if key == "start" else "link") if ok else ""})
    return ok


def next_nudge(order: PartyOrder, cfg: PartyConfig) -> str:
    """What happens next by itself, for the admin page."""
    if order.is_paid or order.closed_at is not None:
        return ""
    if order.with_team:
        return "With an executive: the bot is silent"
    if order.opted_out:
        return "Reminders stopped (they sent STOP)"
    if order.followup_at is not None:
        when = aware(order.followup_at).astimezone(cfg.tz)
        return f"Later check-in on {when:%a %d %b, %I:%M %p}"
    todo = plan(order, cfg)
    if todo is None:
        return ""
    if todo.reminder is not None:
        due = todo.reminder.astimezone(cfg.tz)
        return f"Reminder {todo.sent + 1} at {due:%a %d %b, %I:%M %p}"
    if todo.escalation is not None:
        due = todo.escalation.astimezone(cfg.tz)
        return f"To an executive at {due:%a %d %b, %I:%M %p}"
    return ""
