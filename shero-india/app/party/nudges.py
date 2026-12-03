"""Stage-wise follow-ups for party orders, run every few minutes (job
`party_nudges`).

For each open, unpaid order that is not with an executive:

    Later       "check back on <day>": the bot asks again then (Yes, Proceed /
                Later / No)
    Nudges      quiet at a stage: its reminders, timed from the customer's
                last move (PartyConfig.nudge_hours, the retargeting table):
                  event details  1 h, 24 h      location  2 h, 24 h
                  menu           6 h, 24 h      cart      3 h, 24 h
                  quote          4 h, 24 h      payment   1 h, 12 h
    Escalation  still quiet after the stage's limit (escalate_hours): the
                order becomes an executive's task, once
    Payment     Pay Now past its time: Razorpay is asked, then the link is
                closed and the order goes to an executive

Reminders go out only inside the sending hours. WhatsApp delivers an ordinary
message only within 24 hours of the customer's last one; a reminder due after
that goes as the approved template the Nudges tab chose for it (like the
other bots' Nudges), and is recorded as not sent when there is none. The
escalation still happens on time either way.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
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
    rows = (await session.execute(
        select(PartyOrder).where(PartyOrder.closed_at.is_(None), PartyOrder.paid_at.is_(None))
        .order_by(PartyOrder.last_activity_at).limit(BATCH))).scalars().all()
    done = 0
    for order in rows:
        if not cfg.answers(order.whatsapp_number):
            continue
        try:
            async with session.begin_nested():
                if await one(session, order, cfg, at):
                    done += 1
        except Exception as exc:  # noqa: BLE001 - one order never stops the rest
            log.error("party_nudge_failed", number=order.number, error=str(exc))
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
            await event(session, order, "nudge", "Later check-in sent (template)")
            return True
        # Nothing could go: a person calls.
        await event(session, order, "not_sent",
                    "The Later check-in is due, but WhatsApp's 24-hour window is closed")
        if await orders.need_executive(session, order,
                                       "Asked to be contacted later: follow up now"):
            await sending.alert_team(session, order, cfg, "asked to be contacted today")
        return True
    await sending.buttons(session, order, c.say(cfg, "later_due", first=orders.first(order)),
                          [c.B_YES, c.B_LATER, c.B_NO], what="later_due")
    order.step = c.PROCEED
    await event(session, order, "nudge", "Later check-in sent")
    return True


async def _stage(session, order: PartyOrder, cfg: PartyConfig, at: datetime) -> bool:
    rule = c.NUDGE_STAGES.get(order.stage)
    since = aware(order.last_activity_at)
    if rule is None or since is None:
        return False
    key, tag = rule
    quiet_hours = (at - since).total_seconds() / 3600
    acted = False

    waits = cfg.nudge_hours.get(key) or []
    sent = int((order.nudges_sent or {}).get(order.stage, 0))
    if cfg.nudges_on and sent < len(waits) and quiet_hours >= waits[sent] \
            and sending_hours(cfg, at):
        await _nudge(session, order, cfg, key, sent + 1, at)
        order.nudges_sent = {**(order.nudges_sent or {}), order.stage: sent + 1}
        order.nudged_at = at
        order.retarget_tag = tag
        order.response_tag = c.RESP_NONE
        acted = True

    limit = float(cfg.escalate_hours.get(key) or 0)
    if limit > 0 and quiet_hours >= limit and not order.needs_executive \
            and not _escalated(order):
        order.response_tag = c.RESP_NONE
        order.retarget_tag = tag
        hours = int(limit) if limit.is_integer() else limit
        await orders.need_executive(
            session, order, f"{NO_RESPONSE} at {c.NUDGE_RULES[key].lower()} for {hours} hours")
        order.nudges_sent = {**(order.nudges_sent or {}), f"{order.stage}:escalated": 1}
        await sending.alert_team(session, order, cfg, "no response: please follow up")
        acted = True
    return acted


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
                        data={"what": name, "template": template})
        return ok
    body = c.say(cfg, name, first=orders.first(order), number=order.number,
                 event=orders.event_line(order) or "your event",
                 guests=order.guest_count or "your", items=order.quantity,
                 subtotal=rules.show(rules.subtotal(order)),
                 total=rules.show(order.total))
    if key in ("quote", "payment"):
        ok = await sending.link(session, order, body, url=sending.pay_url(order),
                                label=c.VIEW_QUOTE if key == "quote" else c.PAY_NOW, what=name)
    else:
        ok = await sending.link(session, order, body, url=sending.page_url(order),
                                label=c.OPEN_MENU, what=name)
    await event(session, order, "nudge", f"{c.TEXTS[name][0]} ({'sent' if ok else 'failed'})",
                data={"what": name})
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
    rule = c.NUDGE_STAGES.get(order.stage)
    since = aware(order.last_activity_at)
    if rule is None or since is None:
        return ""
    key, _ = rule
    waits = cfg.nudge_hours.get(key) or []
    sent = int((order.nudges_sent or {}).get(order.stage, 0))
    if cfg.nudges_on and sent < len(waits):
        due = (since + timedelta(hours=waits[sent])).astimezone(cfg.tz)
        return f"Reminder {sent + 1} at {due:%a %d %b, %I:%M %p}"
    limit = float(cfg.escalate_hours.get(key) or 0)
    if limit > 0 and not order.needs_executive and not _escalated(order):
        due = (since + timedelta(hours=limit)).astimezone(cfg.tz)
        return f"To an executive at {due:%a %d %b, %I:%M %p}"
    return ""
