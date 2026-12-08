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
    assert order.needs_executive
    assert order.executive_reason == "No response for 26 hours: event details pending"
    assert any("no response" in s[1] for s in rec.sent if s[3] == "919000000001")
    assert not order.with_team                         # the bot still answers if they return

    await orders.resolve(session, order, "called them", by="Ops")
    assert await nudges.run(session, at=NOON + timedelta(hours=5)) == 0
    assert not order.needs_executive                   # raised once for the stage


async def test_reminders_keep_their_distance_and_the_hand_over_comes_after_them(session, cfg, rec):
    """A lead found quiet for days (reminders were off, or it is morning after
    a night) gets one reminder, not both five minutes apart with the team's
    task in the same minute. Event details: 1 h, 24 h, an executive at 26 h."""
    order = await to_link(session, cfg)
    await _quiet_since(order, NOON - timedelta(days=3))
    rec.clear()
    assert await nudges.run(session, at=NOON) == 1
    assert order.nudges_sent == {c.LINK_SENT: 1} and not order.needs_executive
    assert nudges.next_nudge(order, cfg).startswith("Reminder 2 at ")

    assert await nudges.run(session, at=NOON + timedelta(minutes=5)) == 0
    assert await nudges.run(session, at=NOON + timedelta(hours=22)) == 0
    # 23 hours after the first, as the settings space them (1 h and 24 h).
    assert await nudges.run(session, at=NOON + timedelta(hours=23, minutes=1)) == 1
    assert order.nudges_sent == {c.LINK_SENT: 2} and not order.needs_executive
    assert nudges.next_nudge(order, cfg).startswith("To an executive at ")

    # The hand-over two hours after the last reminder (26 h against 24 h).
    assert await nudges.run(session, at=NOON + timedelta(hours=24)) == 0
    assert await nudges.run(session, at=NOON + timedelta(hours=25, minutes=2)) == 1
    assert order.needs_executive


async def test_a_quote_sent_late_is_not_chased_at_once(session, cfg, rec):
    """An executive quotes a day after the customer confirmed: the reminders
    count from the quote, not from the customer's last move. Quote: 4 h, 24 h,
    an executive at 48 h."""
    order = await to_link(session, cfg)
    await _quiet_since(order, NOON - timedelta(hours=50))
    order.stage, order.payment_status = c.QUOTE_SENT, "link_sent"
    order.payment_requested_at = NOON - timedelta(minutes=10)
    order.payment_link_expires_at = NOON + timedelta(hours=72)
    order.total = 5000
    rec.clear()
    assert await nudges.run(session, at=NOON) == 0
    assert rec.to_customer() == [] and not order.needs_executive
    assert await nudges.run(session, at=NOON + timedelta(hours=3)) == 0
    assert await nudges.run(session, at=NOON + timedelta(hours=4)) == 1
    assert order.nudges_sent == {c.QUOTE_SENT: 1} and not order.needs_executive


async def test_an_expired_pay_link_is_not_followed_by_pay_reminders(session, cfg, rec):
    order = await to_link(session, cfg)
    await _quiet_since(order, NOON - timedelta(hours=30))
    order.stage, order.payment_status = c.PAYMENT_PENDING, "expired"
    order.payment_requested_at = NOON - timedelta(hours=30)
    order.total = 5000
    rec.clear()
    assert await nudges.run(session, at=NOON) == 0
    assert rec.to_customer() == [] and nudges.next_nudge(order, cfg) == ""


async def test_every_open_order_is_reached_however_many_there_are(session, cfg, rec, monkeypatch):
    monkeypatch.setattr(nudges, "BATCH", 2)
    cfg = await config.save(session, {**cfg.model_dump(), "mode": "live"}, "t")
    made = []
    for i in range(5):
        order = await orders.create(session, f"9198765{i:05d}")
        order.stage = c.LINK_SENT
        await _quiet_since(order, NOON - timedelta(hours=2, minutes=i))
        made.append(order)
    await session.flush()
    assert await nudges.run(session, at=NOON) == 5
    assert all(order.nudges_sent == {c.LINK_SENT: 1} for order in made)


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


async def test_one_order_s_failure_is_logged_and_the_rest_still_go(session, cfg, rec, monkeypatch):
    """As Shero Food Training's (production, 7 Dec 2026): a failed step is
    rolled back, which left the row unreadable; logging it then raised an
    error of its own, hid the real one and stopped the pass."""
    cfg = await config.save(session, {**cfg.model_dump(), "mode": "live"}, "t")
    numbers = []
    for i in range(2):
        order = await orders.create(session, f"9198765{i:05d}")
        order.stage = c.LINK_SENT
        await _quiet_since(order, NOON - timedelta(hours=2, minutes=i))
        numbers.append(order.number)
    await session.flush()
    await session.commit()
    real, seen, logged = nudges.one, [], []

    async def one(session_, order, cfg_, at):
        seen.append(order.number)
        if len(seen) == 1:
            order.followups_note = "x" if hasattr(order, "followups_note") else None
            order.last_activity_at = at
            await session_.flush()
            raise RuntimeError("the send broke")
        return await real(session_, order, cfg_, at)

    monkeypatch.setattr(nudges, "one", one)
    monkeypatch.setattr(nudges.log, "error", lambda event, **kw: logged.append((event, kw)))
    assert await nudges.run(session, at=NOON) == 1
    assert sorted(seen) == sorted(numbers)                       # the pass went on
    assert logged == [("party_nudge_failed", {"number": seen[0], "error": "the send broke",
                                              "kind": "RuntimeError"})]


async def test_each_order_s_step_takes_the_write_lock_before_it_reads(session, cfg, rec):
    """SQLite refuses the write that records a send, at once, when the step
    had only read until then and another writer started meanwhile: the send
    would go again on the next pass. So the step's first statement is a
    write, one that changes nothing."""
    from sqlalchemy import event as sa_event

    cfg = await config.save(session, {**cfg.model_dump(), "mode": "live"}, "t")
    order = await orders.create(session, "919876500009")
    await session.commit()
    before = order.updated_at
    seen = []
    engine = session.bind.sync_engine if hasattr(session.bind, "sync_engine") else session.bind

    def note(conn, cursor, statement, *_):
        seen.append(statement.split()[0].upper())

    sa_event.listen(engine, "before_cursor_execute", note)
    try:
        await nudges.run(session, at=NOON)                       # nothing due yet
    finally:
        sa_event.remove(engine, "before_cursor_execute", note)
    assert seen[seen.index("SAVEPOINT") + 1] == "UPDATE", seen
    await session.refresh(order)
    assert order.updated_at == before
