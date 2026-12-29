"""Conversations and follow-ups of the ordering bot (SMO US, SMO India) and of
Shero Food Training, for their Conversations tabs. The shape, and Party Orders',
are in party/chats.py."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Customer, InboundMessage, NudgeSend, Order, SftEvent, SftLead
from app.party.chats import NOTE, THEM, US, Ask, Line, Message, Person, View, aware, chat, moment, percent
from app.schemas.inbound import parse_inbound
from app.services.customers import food_customer
from app.services.nudges import config, sent_log
from app.sft.periods import Range

_STATUS = {"read": "Read", "delivered": "Delivered", "not_delivered": "Not delivered",
           "failed": "Failed", "sent": "Sent, no report yet"}


def _wrote(payload: dict) -> str:
    event = parse_inbound(payload or {})
    if event.text or event.reply_title:
        return event.text or f"Tapped: {event.reply_title}"
    if event.latitude is not None and event.longitude is not None:
        return "Shared a location"
    return f"({getattr(event.kind, 'value', event.kind)})"


async def smo(session: AsyncSession, rng: Range, ask: Ask, *, link, more: str) -> View:
    """The ordering bot's. Its own chat replies are not stored, only what the
    customer wrote and the follow-ups: the page says so."""
    tz = rng.tz
    total = await sent_log.summary(session, rng, "all")
    missed = total["not_delivered"] + total["failed"]
    # Customers whose order was paid after a follow-up they were sent in these dates.
    bought = await session.scalar(
        select(func.count(func.distinct(NudgeSend.customer_id))).where(
            *rng.where(NudgeSend.sent_at), NudgeSend.status != "failed",
            or_(NudgeSend.delivery_status.is_(None), NudgeSend.delivery_status != "failed"),
            exists().where(and_(Order.customer_id == NudgeSend.customer_id,
                                Order.marked_test.is_(False), Order.paid_at > NudgeSend.sent_at)))) or 0
    view = View(more=more, delivery=True, note="The bot's own answers in the chat are not saved, "
                "so a chat shows what the customer wrote and the follow-ups they were sent.")
    view.stats = [
        ("Follow-ups sent", total["total"], f"to {total['customers']} customers · "
         f"{total['total'] - total['delivered'] - missed} with no delivery report", "default"),
        ("Delivered", total["delivered"], f"{percent(total['delivered'], total['total'])} · {total['read']} read",
         "default"),
        ("Not delivered", missed, f"{percent(missed, total['total'])} · WhatsApp refused or could not deliver",
         "warn" if missed else "default"),
        ("Replies", total["replied"], f"{percent(total['replied'], total['total'])} of follow-ups", "default"),
        ("Paid after a follow-up", bought, f"{percent(bought, total['customers'])} of those messaged", "default")]

    texts = {m.name: m.text for m in (await config.load(session)).messages}
    lost = or_(NudgeSend.status == "failed", NudgeSend.delivery_status == "failed")
    for name, sent, ok, bad, replied in (await session.execute(
            select(NudgeSend.template, func.count(NudgeSend.id),
                   func.count(case((and_(NudgeSend.status != "failed",
                                         NudgeSend.delivery_status.in_(("delivered", "read"))), 1))),
                   func.count(case((lost, 1))),
                   func.count(NudgeSend.reply))
            .where(*rng.where(NudgeSend.sent_at)).group_by(NudgeSend.template)
            .order_by(func.count(NudgeSend.id).desc()))).all():
        view.messages.append(Message(name, texts.get(name, ""), sent, ok, bad, replied))

    people: dict = {}
    who = (Customer.id, Customer.name, Customer.whatsapp_profile_name, Customer.whatsapp_number, Customer.lead_stage)

    def person(key, name, profile, number, stage) -> Person:
        return people.setdefault(key, Person(key, (name or "").strip() or (profile or "").strip(), number, stage or ""))

    for *row, sent, bad, replies, last in (await session.execute(
            select(*who, func.count(NudgeSend.id), func.count(case((lost, 1))), func.count(NudgeSend.reply),
                   func.max(NudgeSend.sent_at))
            .join(NudgeSend, NudgeSend.customer_id == Customer.id)
            .where(*rng.where(NudgeSend.sent_at)).group_by(Customer.id))).all():
        found = person(*row)
        found.sent, found.missed, found.replied = sent, bad, bool(replies)
        found.seen(last)
    for *row, wrote, last in (await session.execute(
            select(*who, func.count(InboundMessage.id), func.max(InboundMessage.created_at))
            .join(InboundMessage, InboundMessage.whatsapp_number == Customer.whatsapp_number)
            .where(food_customer(), *rng.where(InboundMessage.created_at)).group_by(Customer.id))).all():
        found = person(*row)
        found.wrote = wrote
        found.seen(last)

    chosen = view.choose(list(people.values()), ask, rng)
    lines: dict = {p.key: [] for p in chosen}
    if chosen:
        by_number = {p.number: p for p in chosen}
        for row in (await session.execute(select(InboundMessage).where(
                InboundMessage.whatsapp_number.in_(list(by_number))))).scalars():
            lines[by_number[row.whatsapp_number].key].append(Line(row.created_at, THEM, _wrote(row.payload)))
        named = {p.key: (p.name or "there").split()[0] for p in chosen}
        for send in (await session.execute(select(NudgeSend).where(
                NudgeSend.customer_id.in_(list(lines))))).scalars():
            status, talk = sent_log.status_of(send), lines[send.customer_id]
            text = texts.get(send.template, "").replace("{name}", named[send.customer_id])
            # A button they tapped, when the message itself was not kept.
            if send.reply and send.replied_at and not any(
                    line.side == THEM and abs(aware(line.at) - aware(send.replied_at)) < timedelta(minutes=5)
                    for line in talk):
                talk.append(Line(send.replied_at, THEM, f"Replied: {send.reply}"))
            talk.append(Line(
                send.sent_at, US, text or send.template,
                f"Follow-up {send.template} · {_STATUS[status]}", status in ("failed", "not_delivered")))
    view.chats = [chat(p, lines[p.key], tz, link(p.key)) for p in chosen]

    first, last = (await session.execute(
        select(func.min(NudgeSend.sent_at), func.max(NudgeSend.sent_at)))).one()
    talked = await session.scalar(select(func.count(func.distinct(InboundMessage.whatsapp_number)))) or 0
    view.on_record = (f"Follow-ups on record from {moment(first, tz)} to {moment(last, tz)}; "
                      if first else "No follow-ups on record; ") + f"chats of {talked} numbers."
    return view


async def sft(session: AsyncSession, rng: Range, ask: Ask, *, stages: dict, link, more: str) -> View:
    """Shero Food Training's: its timeline keeps both sides of the chat."""
    from app.sft import content, nudge_report

    tz = rng.tz
    report = await nudge_report.build(session, rng.where(SftEvent.at))
    total = report.total
    view = View(more=more)
    view.stats = [
        ("Follow-ups sent", total.sent, f"to {total.leads} leads", "default"),
        ("Not sent", total.failed, "WhatsApp refused it", "warn" if total.failed else "default"),
        ("Leads who replied", len(total.replied), f"{percent(len(total.replied), total.leads)} of those messaged",
         "default"),
        ("Paid after a follow-up", len(total.paid), f"{percent(len(total.paid), total.leads)} of those messaged",
         "default")]
    real = SftLead.source != nudge_report.TEST_SOURCE
    texts = {spec.name: spec.sample_body.replace("{{1}}", "{name}")
             for spec in vars(content).values() if isinstance(spec, content.TemplateSpec)}
    for row in report.messages:
        view.messages.append(Message(row.name, texts.get(row.name, ""), row.sent, None, row.failed,
                                     len(row.replied)))

    people: dict = {}
    for lead_id, name, profile, number, stage, kind, data, at in (await session.execute(
            select(SftLead.id, SftLead.name, SftLead.profile_name, SftLead.whatsapp_number, SftLead.stage,
                   SftEvent.kind, SftEvent.data, SftEvent.at)
            .join(SftEvent, SftEvent.lead_id == SftLead.id)
            .where(real, SftEvent.kind.in_(("inbound", "followup")), *rng.where(SftEvent.at)))).all():
        found = people.setdefault(lead_id, Person(lead_id, name or profile or "", number, stages.get(stage, stage)))
        found.seen(at)
        if kind == "inbound":
            found.wrote += 1
        else:
            found.sent += 1
            found.missed += not nudge_report.went(data)
    chosen = view.choose(list(people.values()), ask, rng)
    view.keep = {**ask.keep, **rng.query()}      # the page's own date bar
    sides = {"inbound": THEM, "sent": US}
    notes = {"stage": "Stage", "attention": "Team task", "team": "Team", "payment": "Payment",
             "send_failed": "Not delivered", "not_sent": "Not sent"}
    lines: dict = {p.key: [] for p in chosen}
    if chosen:
        for event in (await session.execute(select(SftEvent).where(
                SftEvent.lead_id.in_(list(lines)), SftEvent.kind.in_((*sides, *notes))))).scalars():
            text, note = event.detail or "", notes.get(event.kind, "")
            if event.kind == "sent" and text.startswith("[template "):
                name, _, text = text.removeprefix("[template ").partition("] ")
                note = f"Follow-up {name}"
            lines[event.lead_id].append(Line(event.at, sides.get(event.kind, NOTE), text, note,
                                             event.kind in ("send_failed", "not_sent")))
    view.chats = [chat(p, lines[p.key], tz, link(p.key)) for p in chosen]
    talked = await session.scalar(select(func.count(func.distinct(SftEvent.lead_id)))
                                  .join(SftLead, SftLead.id == SftEvent.lead_id).where(real)) or 0
    everyone = await session.scalar(select(func.count(SftLead.id)).where(real)) or 0
    view.on_record = f"Messages on record for {talked} of {everyone} SFT leads, all dates."
    return view

