"""The party-order invitation (Nudges -> Targeting rules, "Party order"): to a
customer at any stage, once, after the wait in that stage; then a reminder if
they have not written back (services/nudges/party.py)."""
from datetime import timedelta

import pytest

from app.db.models import LeadStage, NudgeSend, PartyOrder
from app.services.nudges import config, party, report, runner
from app.services.nudges.config import Message, NudgeConfigError, NudgeSettings
from tests.services.test_nudges import NOW, at_stage, phone, sends  # noqa: F401 - fixture

CONVERTED = LeadStage.CONVERTED.value
CART = LeadStage.CART_CREATED.value
INTRO = "Hi {name}, planning a party or a get-together? Shero can cook for all your guests."
REMIND = "Hi {name}, just checking in: shall we plan your party menu together?"


async def party_on(session, **party_changes) -> NudgeSettings:
    data = NudgeSettings(messages=[
        Message(name="smo_us_party_intro", text=INTRO, source="whatsapp", buttons=[]),
        Message(name="smo_us_party_reminder", text=REMIND, source="whatsapp", buttons=[]),
    ]).model_dump()
    data["enabled"] = True
    data["party"] = {"active": True, "wait_hours": 24, "message": "smo_us_party_intro",
                     "reminder_hours": 24, "reminder": "smo_us_party_reminder", **party_changes}
    return await config.save(session, data, "test")


async def party_sends(session) -> list[tuple[str, str, str]]:
    return [(s.kind, s.stage, s.template) for s in await sends(session)]


# --- the invitation ---------------------------------------------------------------------
async def test_it_goes_after_the_wait_to_a_customer_who_ordered(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=23)

    await runner.run(session, NOW)
    assert phone.nudges() == []                                     # not before 24 hours

    await runner.run(session, NOW + timedelta(hours=1, minutes=5))
    await runner.run(session, NOW + timedelta(hours=2))
    assert phone.nudges() == ["smo_us_party_intro"]                 # once
    assert phone.sent[-1].payload["values"] == ["Asha"]
    assert await party_sends(session) == [("party", "Party order", "smo_us_party_intro")]


async def test_any_stage_gets_it(session, customer, phone):
    await party_on(session)
    at_stage(customer, CART, hours_ago=30)
    await runner.run(session, NOW)
    assert phone.nudges() == ["smo_us_party_intro"]


async def test_off_sends_nothing(session, customer, phone):
    await party_on(session, active=False)
    at_stage(customer, CONVERTED, hours_ago=30)
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_nudges_off_sends_nothing(session, customer, phone):
    cfg = await party_on(session)
    await config.save(session, cfg.model_dump() | {"enabled": False}, "test")
    at_stage(customer, CONVERTED, hours_ago=30)
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_not_to_customers_from_before_the_lookback(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=24 + 8 * 24)            # turned on today: not them
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_not_to_opted_out_customers(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    customer.nudges_opted_out_at = NOW - timedelta(days=2)
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_not_to_customers_with_a_party_order(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    session.add(PartyOrder(number="PO-1", token="t" * 24, whatsapp_number=customer.whatsapp_number))
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_not_on_the_same_day_as_another_nudge(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    session.add(NudgeSend(customer_id=customer.id, kind="stage", stage=CART, attempt=1,
                          template="shero_nudge_cart", status="sent", sent_at=NOW - timedelta(hours=20)))
    await session.flush()

    await runner.run(session, NOW)
    assert phone.nudges() == []
    await runner.run(session, NOW + timedelta(hours=4, minutes=5))
    assert phone.nudges() == ["smo_us_party_intro"]


async def test_outside_the_send_hours_it_waits(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    await runner.run(session, NOW.replace(hour=5))                  # 1 am in New York
    assert phone.nudges() == []
    await runner.run(session, NOW)
    assert phone.nudges() == ["smo_us_party_intro"]


async def test_a_failed_send_is_tried_again_then_given_up(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    phone.fail = "template paused"
    for minutes in (0, 5, 10, 15, 20):
        await runner.run(session, NOW + timedelta(minutes=minutes))
    assert [s.status for s in await sends(session)] == ["failed"] * runner.MAX_FAILURES
    phone.fail = None
    await runner.run(session, NOW + timedelta(minutes=30))
    assert phone.nudges() == []


# --- the reminder -----------------------------------------------------------------------
async def test_no_reply_gets_the_reminder_once(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    await runner.run(session, NOW)

    await runner.run(session, NOW + timedelta(hours=23))
    assert phone.nudges() == ["smo_us_party_intro"]
    await runner.run(session, NOW + timedelta(hours=24, minutes=5))
    await runner.run(session, NOW + timedelta(hours=26))
    assert phone.nudges() == ["smo_us_party_intro", "smo_us_party_reminder"]
    assert (await party_sends(session))[-1] == ("party_reminder", "Party order", "smo_us_party_reminder")


async def test_a_reply_stops_the_reminder(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    await runner.run(session, NOW)

    assert await party.note_reply(session, "+1 732 555 0142", now=NOW + timedelta(hours=2))
    await runner.run(session, NOW + timedelta(hours=25))
    assert phone.nudges() == ["smo_us_party_intro"]
    [invite] = await sends(session)
    assert invite.reply == "Replied" and invite.replied_at is not None


async def test_writing_to_us_after_it_stops_the_reminder(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    await runner.run(session, NOW)
    customer.last_seen_at = NOW + timedelta(hours=1)
    await runner.run(session, NOW + timedelta(hours=25))
    assert phone.nudges() == ["smo_us_party_intro"]


async def test_no_reminder_chosen_sends_only_the_invitation(session, customer, phone):
    await party_on(session, reminder=None)
    at_stage(customer, CONVERTED, hours_ago=30)
    await runner.run(session, NOW)
    await runner.run(session, NOW + timedelta(hours=25))
    assert phone.nudges() == ["smo_us_party_intro"]


async def test_a_reply_without_an_invitation_changes_nothing(session, customer):
    assert not await party.note_reply(session, customer.whatsapp_number, now=NOW)
    assert not await party.note_reply(session, None, now=NOW)


# --- the settings and the report ------------------------------------------------------
async def test_on_needs_a_message(session):
    with pytest.raises(NudgeConfigError):
        await party_on(session, message=None, reminder=None)


async def test_a_message_that_needs_more_than_the_name_is_refused(session):
    cfg = await party_on(session, active=False)
    data = cfg.model_dump()
    data["messages"].append(Message(name="smo_cart_dish", source="whatsapp", buttons=[],
                                    text="Hi {name}, your {dish} is still waiting for you.").model_dump())
    data["party"]["message"] = "smo_cart_dish"
    with pytest.raises(NudgeConfigError):
        await config.save(session, data, "test")


async def test_where_a_message_is_used(session):
    cfg = await party_on(session)
    assert "Party order" in cfg.uses("smo_us_party_intro")
    assert "Party order" in cfg.uses("smo_us_party_reminder")


async def test_old_settings_load_with_it_off(session):
    cfg = NudgeSettings.model_validate({"enabled": True})
    assert cfg.party.active is False and cfg.party.wait_hours == 24 and cfg.party.message is None


async def test_the_report_has_a_party_order_row(session, customer, phone):
    await party_on(session)
    at_stage(customer, CONVERTED, hours_ago=30)
    await runner.run(session, NOW)
    await runner.run(session, NOW + timedelta(hours=25))
    rows = {r.stage: r for r in await report.build(session, NOW - timedelta(days=1),
                                                   NOW + timedelta(days=2))}
    row = rows["Party order"]
    assert (row.stage_sent, row.followups_sent) == (1, 1)

