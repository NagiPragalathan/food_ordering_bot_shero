"""Conversations and follow-ups on the Conversations tabs (client review, 28 Dec 2026):
services/chats.py for the ordering bot and SFT, party/chats.py for Party Orders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.db.models import Customer, InboundMessage, NudgeSend, PartyEvent, PartyOrder, SftEvent, SftLead
from app.party import chats as party_chats
from app.party.chats import Ask
from app.services import chats
from app.services.nudges import config
from app.sft import periods

AT = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
ALL = periods.resolve("all", tz="UTC")


def _stats(view) -> dict:
    return {label: value for label, value, _, _ in view.stats}


def _wrote(number: str, body: str, at: datetime, n: str) -> InboundMessage:
    return InboundMessage(provider_message_id=n, whatsapp_number=number, created_at=at, payload={
        "id": n, "from": number, "whatsapp": {"type": "text", "text": {"body": body}}})


async def test_smo_counts_follow_ups_and_shows_both_in_time_order(session):
    customer = Customer(whatsapp_number="15550000001", name="Asha Rao")
    session.add(customer)
    await session.flush()
    for i, (status, delivery, reply) in enumerate([("sent", "read", "Order Food"), ("sent", "failed", None),
                                                   ("failed", None, None)]):
        session.add(NudgeSend(customer_id=customer.id, kind="stage", stage="New Enquiry", attempt=1,
                              template="hello_1", status=status, delivery_status=delivery, reply=reply,
                              sent_at=AT + timedelta(hours=i)))
    session.add(_wrote("15550000001", "Hi there", AT - timedelta(hours=1), "m1"))
    await config.save(session, {"messages": [{"name": "hello_1", "text": "Hi {name}, hungry today?"}]}, "t")
    await session.flush()

    view = await chats.smo(session, ALL, Ask(), link=str, more="/nudges")
    assert _stats(view) == {"Follow-ups sent": 3, "Delivered": 1, "Not delivered": 2, "Replies": 1,
                            "Paid after a follow-up": 0}
    message, = view.messages
    assert (message.sent, message.delivered, message.not_delivered, message.replied) == (3, 1, 2, 1)
    assert message.text == "Hi {name}, hungry today?"
    talk, = view.chats
    assert [line.side for line in talk.lines] == ["them", "us", "us", "us"]
    assert talk.lines[0].text == "Hi there" and talk.lines[1].text == "Hi Asha, hungry today?"
    assert [line.bad for line in talk.lines] == [False, False, True, True]

    other = periods.resolve("custom", "2026-11-01", "2026-11-02", tz="UTC")
    empty = await chats.smo(session, other, Ask(), link=str, more="")
    assert _stats(empty)["Follow-ups sent"] == 0 and not empty.chats and not empty.messages


async def test_sft_shows_both_sides_and_who_replied(session):
    lead = SftLead(whatsapp_number="15550000002", name="Mia", pay_token="t1")
    session.add(lead)
    await session.flush()
    for kind, detail, data, hours in (
            ("inbound", "What is the course?", {}, 0), ("sent", "Here is the brochure", {}, 1),
            ("followup", "Follow-up 1 of 3", {"template": "sft_followup_1", "how": "template"}, 24),
            ("sent", "[template sft_followup_1] Hi Mia, just checking in", {}, 24), ("inbound", "Yes", {}, 25)):
        session.add(SftEvent(lead_id=lead.id, at=AT + timedelta(hours=hours), kind=kind, detail=detail, data=data))
    await session.flush()
    view = await chats.sft(session, ALL, Ask(), stages={}, link=lambda i: f"/l/{i}", more="")
    assert _stats(view)["Follow-ups sent"] == 1 and _stats(view)["Leads who replied"] == 1
    assert view.messages[0].text.startswith("Hi {name}, just checking in")     # nobody's name
    lines = view.chats[0].lines
    assert [line.side for line in lines] == ["them", "us", "us", "them"]
    assert lines[2].text == "Hi Mia, just checking in" and lines[2].note == "Follow-up sft_followup_1"


async def test_party_leaves_out_messages_that_are_not_follow_ups(session):
    order = PartyOrder(number="PO-1", token="t1", whatsapp_number="15550000003", stage="PO_NEW_LEAD")
    session.add(order)
    await session.flush()
    for kind, detail, data, hours in (
            ("said", "Party for 20", {}, 0), ("nudge", "Reminder: the menu (sent)", {"how": "text"}, 5),
            ("not_sent", "Quote: window closed", {"what": "quote"}, 6),
            ("not_sent", "Menu highlights: WhatsApp's window is closed", {"what": "nudge_menu_2"}, 7),
            ("said", "ok", {}, 8)):
        session.add(PartyEvent(party_id=order.id, at=AT + timedelta(hours=hours), kind=kind,
                               stage=order.stage, detail=detail, data=data))
    await session.flush()
    day = periods.resolve("custom", "2026-12-20", "2026-12-20", tz="UTC")
    view = await party_chats.party(session, day, Ask(), stages={}, link=str, more="")
    assert _stats(view) == {"Follow-ups sent": 1, "Not sent or refused": 1, "Leads who replied": 1,
                            "Paid after a follow-up": 0}
    assert {m.name for m in view.messages} == {"Reminder: the menu", "Menu highlights"}
    assert len(view.chats[0].lines) == 5


async def test_every_customer_is_listed_searched_and_filtered(session):
    people = [Customer(whatsapp_number=f"1555000010{i}", name=name) for i, name in enumerate(("Asha", "Bina", "Chitra"))]
    session.add_all(people)
    await session.flush()
    for i, (who, delivery) in enumerate(((people[0], "failed"), (people[0], "read"), (people[1], "read"))):
        session.add(NudgeSend(customer_id=who.id, kind="stage", stage="New Enquiry", attempt=1, template="t",
                              status="sent", delivery_status=delivery, sent_at=AT + timedelta(hours=i),
                              reply="Later" if i == 1 else None, replied_at=AT + timedelta(hours=9) if i == 1 else None))
    session.add(_wrote("15550000102", "Menu please", AT + timedelta(days=1), "m9"))
    await session.flush()

    async def names(**ask):
        view = await chats.smo(session, ALL, Ask(**ask), link=str, more="")
        return [c.name for c in view.chats], view

    everyone, view = await names()
    assert everyone == ["Chitra", "Bina", "Asha"]                       # the latest first
    assert [(key, count) for key, _, count in view.tabs] == [("", 3), ("wrote", 2), ("silent", 1), ("undelivered", 1)]
    assert (await names(show="silent"))[0] == ["Bina"]
    assert (await names(show="undelivered"))[0] == ["Asha"]
    assert (await names(query="chi"))[0] == ["Chitra"] and (await names(query="0101"))[0] == ["Bina"]
    asha = (await names(query="Asha"))[1].chats[0]
    assert asha.person.sent == 2 and asha.person.missed == 1 and asha.lines[-1].text == "Replied: Later"
