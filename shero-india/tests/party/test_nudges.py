"""Stage-wise follow-ups: the reminders when a customer goes quiet, the
hand-over to an executive when they stay quiet, and the Later check-in."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.party import config, nudges, orders
from app.party import content as c
from tests.party.conftest import say, to_link

# A weekday noon in India, inside the sending hours.
NOON = datetime(2026, 12, 2, 6, 30, tzinfo=timezone.utc)


async def _quiet_since(order, when):
    """Their last message and move were at `when`."""
    order.last_activity_at = when
    order.last_inbound_at = when


async def test_a_quiet_customer_gets_the_stage_reminder_with_the_page_link(session, cfg, rec):
    order = await to_link(session, cfg)                     # link sent, page not opened
    await _quiet_since(order, NOON - timedelta(hours=1, minutes=5))
    rec.clear()
    assert await nudges.run(session, at=NOON) == 1
    kind, body, (url, label) = rec.last()
    assert kind == "link" and label == "Open Party Menu" and url.endswith(order.token)
    assert "your party page is ready" in body
    assert order.nudges_sent == {c.LINK_SENT: 1} and order.retarget_tag == c.RT_EVENT
    assert order.response_tag == c.RESP_NONE

    # Not again until the second reminder is due.
    rec.clear()
    assert await nudges.run(session, at=NOON + timedelta(hours=2)) == 0
    assert rec.to_customer() == []


async def test_nothing_is_sent_before_the_wait_or_outside_the_sending_hours(session, cfg, rec):
    order = await to_link(session, cfg)
    await _quiet_since(order, NOON - timedelta(minutes=30))
    rec.clear()
    assert await nudges.run(session, at=NOON) == 0
    night = datetime(2026, 12, 2, 19, 30, tzinfo=timezone.utc)      # 1 AM in India
    await _quiet_since(order, night - timedelta(hours=3))
    assert await nudges.run(session, at=night) == 0 and rec.to_customer() == []


async def test_a_reminder_due_after_whatsapps_window_is_not_sent(session, cfg, rec):
    order = await to_link(session, cfg)
    order.nudges_sent = {c.LINK_SENT: 1}
    await _quiet_since(order, NOON - timedelta(hours=24, minutes=30))
    rec.clear()
    await nudges.run(session, at=NOON)
    assert rec.to_customer() == []                                   # WhatsApp would refuse it
    assert order.nudges_sent[c.LINK_SENT] == 2
    kinds = [e.kind for e in await orders.timeline(session, order)]
    assert "not_sent" in kinds


async def test_still_quiet_after_the_limit_becomes_an_executives_task_once(session, cfg, rec):
    cfg = await config.save(session, {**cfg.model_dump(), "team_numbers": ["919000000001"]}, "t")
    order = await to_link(session, cfg)
    order.nudges_sent = {c.LINK_SENT: 2}
    await _quiet_since(order, NOON - timedelta(hours=27))
    rec.clear()
    assert await nudges.run(session, at=NOON) == 1
    assert order.needs_executive and order.executive_reason.startswith("No response at event")
    assert any("no response" in s[1] for s in rec.sent if s[3] == "919000000001")
    assert not order.with_team                         # the bot still answers if they return

    await orders.resolve(session, order, "called them", by="Ops")
    assert await nudges.run(session, at=NOON + timedelta(hours=5)) == 0
    assert not order.needs_executive                   # raised once for the stage


async def test_a_no_response_task_closes_itself_when_the_customer_moves_on(session, cfg, rec):
    order = await to_link(session, cfg)
    await orders.need_executive(session, order, "No response at event details pending for 26 hours")
    await orders.move(session, order, c.LOCATION_PENDING)
    assert not order.needs_executive


async def test_later_checks_back_on_the_day_they_chose(session, cfg, rec):
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    await say(session, cfg, button="party:later")
    await say(session, cfg, button="party:later:1", title="Tomorrow")
    order = await orders.current(session, "919876500001")
    due = orders.aware(order.followup_at)
    rec.clear()
    assert await nudges.run(session, at=due - timedelta(hours=2)) == 0

    order.last_inbound_at = due - timedelta(hours=3)       # they wrote again that morning
    assert await nudges.run(session, at=due + timedelta(minutes=5)) == 1
    kind, body, buttons = rec.last()
    assert kind == "buttons" and "You asked me to check back" in body
    assert [t for _, t in buttons] == ["Yes, Proceed", "Later", "No"]
    assert order.followup_at is None and order.step == c.PROCEED

    assert await say(session, cfg, button="party:yes") == "link sent"


async def test_a_later_check_in_outside_the_window_goes_to_an_executive(session, cfg, rec):
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    await say(session, cfg, button="party:later")
    await say(session, cfg, button="party:later:7", title="Next week")
    order = await orders.current(session, "919876500001")
    due = orders.aware(order.followup_at)
    rec.clear()
    assert await nudges.run(session, at=due + timedelta(minutes=5)) == 1
    assert rec.to_customer() == [] and order.needs_executive
    assert "contacted later" in order.executive_reason


async def test_reminders_stop_for_an_order_with_the_team_or_opted_out(session, cfg, rec):
    order = await to_link(session, cfg)
    await _quiet_since(order, NOON - timedelta(hours=2))
    order.with_team = True
    rec.clear()
    assert await nudges.run(session, at=NOON) == 0
    order.with_team, order.opted_out = False, True
    assert await nudges.run(session, at=NOON) == 0 and rec.to_customer() == []


async def test_the_admin_page_can_say_what_happens_next(session, cfg, rec):
    order = await to_link(session, cfg)
    assert nudges.next_nudge(order, cfg).startswith("Reminder 1 at ")
    order.with_team = True
    assert "silent" in nudges.next_nudge(order, cfg)


async def test_nothing_runs_while_party_orders_is_off(session, cfg, rec):
    order = await to_link(session, cfg)
    await _quiet_since(order, NOON - timedelta(hours=30))
    await config.save(session, {**cfg.model_dump(), "mode": "off"}, "t")
    rec.clear()
    assert await nudges.run(session, at=NOON) == 0 and rec.sent == []
