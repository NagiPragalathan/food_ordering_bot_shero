"""The owner's flow image for Party Orders India (19 Dec 2026): what it asks
for beyond the stages and the reminder table. Yes, Proceed / Later / No;
Later with a day, a time and an owner, at any step before payment; No at
Pay Now; reminders for a lead that tapped Party Order and went quiet; an
undelivered PIN to an executive at once; a failed payment to an executive;
after delivery a review, "shall we save it?" and Reorder. Nothing reaches
WhatsApp or Razorpay."""

from __future__ import annotations

from datetime import datetime, time, timedelta

from app.party import config, nudges, orders, payments
from app.party import content as c
from tests.party.conftest import NUMBER, say, to_link
from tests.party.test_payments import _awaiting_payment, _signed, razorpay  # noqa: F401
from tests.party.test_web import _cart, _event, _location


def _at(cfg, hour: int, minute: int = 0, days: int = 0) -> datetime:
    """Today (plus `days`) at hour:minute in the business's time."""
    day = datetime.now(cfg.tz).date() + timedelta(days=days)
    return datetime.combine(day, time(hour, minute), tzinfo=cfg.tz)


def test_the_welcome_says_the_images_words(cfg):
    assert c.say(cfg, "welcome") == ("Hi! Welcome to *Shero Party Orders*! 🎉\n"
                                     "Plan your event food with authentic Indian cuisine.")


async def test_no_and_later_are_buttons_unless_settings_turns_them_off(session, cfg, rec):
    await say(session, cfg, "Party Order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    assert rec.buttons() == ["Yes, Proceed", "Later", "No"]
    assert await say(session, cfg, button="party:no", title="No") == "declined"
    assert (await orders.current(session, NUMBER)) is None

    off = await config.save(session, {**cfg.model_dump(), "proceed_choices": False}, "t")
    await say(session, off, "Party Order")
    await say(session, off, button="party:start")
    await say(session, off, "Priya")
    assert rec.buttons() == ["Yes, Proceed"]
    assert await say(session, off, "later") == "asked when"            # typed still works


async def test_later_gets_a_day_a_time_and_an_owner(session, cfg, rec):
    owned = await config.save(session, {**cfg.model_dump(), "later_owner": "Kavya"}, "t")
    await say(session, owned, "Party Order")
    await say(session, owned, button="party:start")
    await say(session, owned, "Priya")
    await say(session, owned, button="party:later")
    await say(session, owned, button="party:later:1", title="Tomorrow")
    assert await say(session, owned, "5 pm") == "later set"
    order = await orders.current(session, NUMBER)
    due = orders.aware(order.followup_at).astimezone(owned.tz)
    assert (due.hour, due.minute) == (17, 0)
    assert due.date() == datetime.now(owned.tz).date() + timedelta(days=1)
    assert order.executive_name == "Kavya" and order.retarget_tag == c.RT_LATER


async def test_later_on_the_page_step_too(session, cfg, rec):
    order = await to_link(session, cfg)
    assert await say(session, cfg, "later") == "asked when"
    assert order.step == c.LATER_WHEN


async def test_a_lead_quiet_after_party_order_is_reminded_then_given_to_an_executive(
        session, cfg, rec):
    await say(session, cfg, "Party Order")
    await say(session, cfg, button="party:start")              # the name is asked
    order = await orders.current(session, NUMBER)
    start = _at(cfg, 10)
    order.last_activity_at = order.last_inbound_at = start
    await session.flush()
    rec.clear()
    assert await nudges.run(session, at=start + timedelta(minutes=30)) == 0
    assert await nudges.run(session, at=start + timedelta(hours=1, minutes=5)) == 1
    kind, body, _ = rec.last()
    assert kind == "text" and "still planning a party" in body and "May I know your name?" in body
    assert order.nudges_sent[c.NEW] == 1 and order.response_tag == c.RESP_NONE

    later = start + timedelta(hours=26, minutes=5)
    await nudges.run(session, at=start + timedelta(hours=24, minutes=5))      # reminder 2
    assert order.nudges_sent[c.NEW] == 2
    assert await nudges.run(session, at=later) == 1
    assert order.needs_executive and "not started" in order.executive_reason.lower()


async def test_a_lead_the_bot_never_wrote_to_gets_no_start_reminder(session, cfg, rec):
    order = await orders.create(session, NUMBER, source="CSV")          # an import: step idle
    order.last_activity_at = _at(cfg, 10, days=-2)
    await session.flush()
    assert nudges.plan(order, cfg) is None


async def test_no_at_pay_now_closes_the_link_and_the_order(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    order, live = await _awaiting_payment(session, cfg, client)
    order.payment_link_id = "plink_1"
    await session.flush()
    assert await say(session, live, "no") == "declined"
    recorded, _ = razorpay
    assert ("POST", "/payment_links/plink_1/cancel", None) in recorded
    assert order.payment_status == payments.CANCELLED and order.closed_at is not None
    assert order.response_tag == c.RESP_NO


async def test_later_at_pay_now_comes_back_to_pay_now(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    order, live = await _awaiting_payment(session, cfg, client)
    assert await say(session, live, "later") == "asked when"
    await say(session, live, button="party:later:1")
    assert await say(session, live, button="party:at:10") == "later set"
    # The check-in comes; they say yes: Pay Now again (the link is still open).
    order.followup_at = orders.now() - timedelta(minutes=1)
    order.payment_link_expires_at = orders.now() + timedelta(hours=12)
    order.last_inbound_at = orders.now()
    order.step = c.PROCEED
    rec.clear()
    assert await say(session, live, button="party:yes") == "pay link again"
    assert rec.last()[0] == "link" and order.step == c.PAY


async def test_a_pin_we_do_not_deliver_to_goes_to_an_executive_at_once(
        session, cfg, rec, client, kitchen):
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    rec.clear()
    found = _location(client, order, "641001")
    assert found["ok"] and not found["serviceable"]
    assert order.needs_executive and order.executive_reason.startswith("Location not delivered to")
    assert any("641001" in body and "party team will check" in body for body in rec.bodies())
    # They change it to an address a kitchen serves: the task closes itself.
    assert _location(client, order, "600001")["serviceable"]
    assert not order.needs_executive


async def test_a_failed_try_on_razorpay_goes_to_an_executive_once(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    order, live = await _awaiting_payment(session, cfg, client)
    order.payment_link_id = "plink_9"
    await session.flush()
    _, answers = razorpay
    answers[("GET", "/payment_links/plink_9")] = {"status": "created",
                                                  "payments": [{"status": "failed"}]}
    assert await payments.check_failed(session, order, live) is True
    assert order.needs_executive and order.executive_reason.startswith("Payment failed")
    assert await payments.check_failed(session, order, live) is False      # once


async def test_razorpays_payment_failed_webhook_names_the_party_order(
        session, cfg, rec, client, dishes, kitchen, razorpay_keys, razorpay):
    order, live = await _awaiting_payment(session, cfg, client)
    body, headers = _signed({"event": "payment.failed", "payload": {"payment": {"entity": {
        "id": "pay_1", "status": "failed", "error_description": "Payment was declined",
        "notes": {"party_order": order.number}}}}})
    answer = client.post("/dst/webhooks/razorpay", content=body, headers=headers).json()
    assert answer["party_order"] == order.number
    assert order.needs_executive and "declined" in order.executive_reason


async def _delivered(session, cfg, client):
    """A paid, delivered order at the rating question."""
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    _location(client, order, "600001")
    _cart(client, order, quantity=40)
    order.paid_at = orders.now()
    order.step = c.FEEDBACK
    order.last_inbound_at = orders.now()
    await session.flush()
    return order


async def test_after_delivery_a_review_consent_and_reorder(
        session, cfg, rec, client, dishes, kitchen):
    old = await _delivered(session, cfg, client)
    await say(session, cfg, button=f"party:rate:good:{old.number}", title="Good")
    assert await say(session, cfg, button="party:review:skip", title="Skip") == "asked consent"
    assert await say(session, cfg, button="party:save:yes") == "feedback"
    assert rec.buttons() == ["Reorder", "Plan next event"]
    assert old.closed_reason == "completed" and old.save_consent is True

    assert await say(session, cfg, button=f"party:reorder:{old.number}", title="Reorder") == "reorder"
    new = await orders.current(session, NUMBER)
    assert new.id != old.id and new.source == "Reorder" and new.step == c.ON_PAGE
    assert [line["retailer_id"] for line in new.items] == [line["retailer_id"] for line in old.items]
    assert new.postal_code == old.postal_code and new.event_date is None
    assert rec.last()[0] == "link" and old.number in rec.last()[1]


async def test_no_reorder_without_their_yes(session, cfg, rec, client, dishes, kitchen):
    old = await _delivered(session, cfg, client)
    await say(session, cfg, button=f"party:rate:great:{old.number}", title="Great")
    await say(session, cfg, "Superb biryani")
    assert old.feedback_text == "Superb biryani"
    assert await say(session, cfg, button="party:save:no") == "feedback"
    assert rec.buttons() == ["Plan next event"] and old.save_consent is False
    assert await say(session, cfg, button=f"party:reorder:{old.number}") == "reorder: nothing saved"
