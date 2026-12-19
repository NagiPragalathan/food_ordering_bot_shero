"""Repeat orders (Nudges -> Targeting rules, "Repeat orders"): after a
customer's 1st and 2nd delivered order, if they have not ordered again, one
message each (services/nudges/reorder.py)."""
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core import tenants
from app.db.models import NudgeSend, Order, OrderStage, PaymentStatus
from app.services.nudges import config, messages, reorder, report, runner
from app.services.nudges.config import Message, NudgeConfigError, NudgeSettings
from tests.services.test_nudges import NOW, phone, sends  # noqa: F401 - fixture

FIRST = "smo_usa_first_reorder"
SECOND = "smo_usa_repeat_order"
FIRST_TEXT = ("Hi {name}! 😊 Thank you for choosing Shero Home Food!\n\n"
              "There's so much more waiting for you to explore!\n\nWhat will you try next?")
SECOND_TEXT = ("Hi {name}! 😊 What are you craving this time?\n\n"
               "Explore more of Shero Home Food's menu and find your next favourite.")


async def repeat_on(session, **changes) -> NudgeSettings:
    data = NudgeSettings(messages=[
        Message(name=FIRST, text=FIRST_TEXT, source="whatsapp", buttons=["Order Food Again"]),
        Message(name=SECOND, text=SECOND_TEXT, source="whatsapp", buttons=["Order Food Now"]),
    ]).model_dump()
    data["enabled"] = True
    data["repeat"] = {"active": True, "first_days": 5, "first_message": FIRST,
                      "second_days": 7, "second_message": SECOND, **changes}
    return await config.save(session, data, "test")


_numbers = iter(range(1, 10_000))


def order(session, customer, *, delivered_days=None, paid_days=None, created_days=None,
          paid=True, stage=None, test=False, marked_test=False, slot_end_days=None) -> Order:
    """An order of the customer's: paid `paid_days` ago (a day before delivery
    by default), delivered `delivered_days` ago (None: not delivered)."""
    n = next(_numbers)
    if paid_days is None:
        paid_days = (delivered_days or 0) + 1
    created_days = paid_days if created_days is None else created_days
    record = Order(
        order_number=f"SHO-{n:05d}", customer_id=customer.id, items=[], item_count=1,
        dish_total=Decimal("20"), total=Decimal("20"),
        payment_status=PaymentStatus.PAID if paid else PaymentStatus.LINK_SENT,
        stage=stage or (OrderStage.DELIVERED if delivered_days is not None
                        else OrderStage.SENT_TO_KITCHEN if paid else OrderStage.PENDING_PAYMENT),
        stripe_session_id=f"mock_cs_{n}" if test else f"cs_{n}",
        stripe_payment_intent_id=None if test else f"pi_{n}", marked_test=marked_test,
        paid_at=NOW - timedelta(days=paid_days) if paid else None,
        delivered_at=NOW - timedelta(days=delivered_days) if delivered_days is not None else None,
        slot_ends_at=NOW - timedelta(days=slot_end_days) if slot_end_days is not None else None,
        created_at=NOW - timedelta(days=created_days))
    session.add(record)
    return record


async def repeat_sends(session) -> list[tuple[str, str, str]]:
    return [(s.kind, s.stage, s.template) for s in await sends(session)]


# --- after the 1st order ----------------------------------------------------------------
async def test_the_first_order_gets_the_first_message_after_the_wait(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=4.9)
    await session.flush()

    await runner.run(session, NOW)
    assert phone.nudges() == []                                      # not before 5 days

    await runner.run(session, NOW + timedelta(hours=3))
    await runner.run(session, NOW + timedelta(hours=4))
    assert phone.nudges() == [FIRST]                                 # once
    assert phone.sent[-1].payload["values"] == ["Asha"]
    assert phone.sent[-1].payload["buttons"] == ("Order Food Again",)
    assert await repeat_sends(session) == [("reorder_1", "After 1st order", FIRST)]


async def test_a_second_order_gets_the_second_message_only(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=30)
    order(session, customer, delivered_days=7.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == [SECOND]
    assert await repeat_sends(session) == [("reorder_2", "After 2nd order", SECOND)]


async def test_a_third_order_gets_nothing_without_a_later_message(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=40)
    order(session, customer, delivered_days=20)
    order(session, customer, delivered_days=7.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


# --- each later order: the cycle goes on ---------------------------------------------------
async def test_each_later_order_gets_the_later_message_once(session, customer, phone):
    await repeat_on(session, later_days=5, later_message=FIRST)
    order(session, customer, delivered_days=40)
    order(session, customer, delivered_days=20)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    await runner.run(session, NOW + timedelta(days=1))
    assert phone.nudges() == [FIRST]
    assert (await repeat_sends(session))[-1] == ("reorder_3", "After each later order", FIRST)

    # A 4th order, delivered on day 3: the same message again 5 days later.
    order(session, customer, delivered_days=-3, paid_days=-2.5)
    await session.flush()
    await runner.run(session, NOW + timedelta(days=7))
    assert phone.nudges() == [FIRST]
    await runner.run(session, NOW + timedelta(days=8, hours=1))
    assert phone.nudges() == [FIRST, FIRST]
    assert [s.attempt for s in await sends(session)] == [1, 2]


async def test_the_later_message_waits_for_its_own_days(session, customer, phone):
    await repeat_on(session, later_days=5, later_message=SECOND)
    order(session, customer, delivered_days=40)
    order(session, customer, delivered_days=20)
    order(session, customer, delivered_days=4.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []
    await runner.run(session, NOW + timedelta(days=1))
    assert phone.nudges() == [SECOND]


# --- orders nobody marked Delivered --------------------------------------------------------
async def test_with_assume_delivered_the_slot_end_counts(session, customer, phone):
    await repeat_on(session, assume_delivered=True)
    order(session, customer, paid_days=6, slot_end_days=5.5)        # still Sent to Kitchen
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == [FIRST]


async def test_without_it_an_unmarked_order_sends_nothing(session, customer, phone):
    await repeat_on(session, assume_delivered=False)
    order(session, customer, paid_days=6, slot_end_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_a_cancelled_order_never_counts_as_delivered(session, customer, phone):
    await repeat_on(session, assume_delivered=True)
    order(session, customer, paid_days=6, slot_end_days=5.5, stage=OrderStage.REFUNDED)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_each_message_goes_once_then_the_next_after_the_next_order(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    await runner.run(session, NOW + timedelta(days=2))
    assert phone.nudges() == [FIRST]

    # They order again: delivered on day 3, the second message 7 days later.
    second = order(session, customer, delivered_days=-3, paid_days=-2.5)
    await session.flush()
    await runner.run(session, NOW + timedelta(days=9))
    assert phone.nudges() == [FIRST]
    await runner.run(session, NOW + timedelta(days=10, hours=1))
    assert phone.nudges() == [FIRST, SECOND]
    assert second.delivered_at is not None


# --- what stops it ------------------------------------------------------------------------
async def test_a_new_order_since_the_delivery_stops_it(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5)
    order(session, customer, paid=False, created_days=1)             # a cart, not paid yet
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_an_order_not_marked_delivered_sends_nothing(session, customer, phone):
    await repeat_on(session)
    order(session, customer, paid_days=6)                            # still Sent to Kitchen
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_an_order_cancelled_before_delivery_does_not_count(session, customer, phone):
    await repeat_on(session)
    order(session, customer, paid_days=20, stage=OrderStage.REFUNDED)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == [FIRST]                                 # their 1st real order


async def test_test_payments_do_not_count(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=20, test=True)
    order(session, customer, delivered_days=15, marked_test=True)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == [FIRST]


async def test_a_test_payment_alone_sends_nothing(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5, test=True)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_not_to_deliveries_from_before_the_lookback(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5 + 8)                   # turned on today: not them
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_off_sends_nothing(session, customer, phone):
    await repeat_on(session, active=False)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_nudges_off_sends_nothing(session, customer, phone):
    cfg = await repeat_on(session)
    await config.save(session, cfg.model_dump() | {"enabled": False}, "test")
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_not_to_opted_out_customers(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5)
    customer.nudges_opted_out_at = NOW - timedelta(days=2)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_not_on_the_same_day_as_another_nudge(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5)
    session.add(NudgeSend(customer_id=customer.id, kind="stage", stage="Cart Created", attempt=1,
                          template="shero_nudge_cart", status="sent",
                          sent_at=NOW - timedelta(hours=20)))
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []
    await runner.run(session, NOW + timedelta(hours=4, minutes=5))
    assert phone.nudges() == [FIRST]


async def test_outside_the_send_hours_it_waits(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW.replace(hour=5))                   # 1 am in New York
    assert phone.nudges() == []
    await runner.run(session, NOW)
    assert phone.nudges() == [FIRST]


async def test_a_step_without_a_message_is_not_sent(session, customer, phone):
    await repeat_on(session, first_message=None)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    assert phone.nudges() == []


async def test_a_failed_send_is_tried_again_then_given_up(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    phone.fail = "template paused"
    for minutes in (0, 5, 10, 15, 20):
        await runner.run(session, NOW + timedelta(minutes=minutes))
    assert [s.status for s in await sends(session)] == ["failed"] * runner.MAX_FAILURES
    phone.fail = None
    await runner.run(session, NOW + timedelta(minutes=30))
    assert phone.nudges() == []


# --- replies, the settings and the report ------------------------------------------------
async def test_a_message_after_it_is_its_reply(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    assert await reorder.note_reply(session, "+1 732 555 0142", now=NOW + timedelta(hours=2))
    [sent] = await sends(session)
    assert sent.reply == "Replied" and sent.replied_at is not None
    assert not await reorder.note_reply(session, "+1 732 555 0142", now=NOW + timedelta(hours=3))
    assert not await reorder.note_reply(session, None, now=NOW)


async def test_on_needs_a_message(session):
    with pytest.raises(NudgeConfigError):
        await repeat_on(session, first_message=None, second_message=None)


async def test_a_message_that_needs_more_than_the_name_is_refused(session):
    cfg = await repeat_on(session, active=False)
    data = cfg.model_dump()
    data["messages"].append(Message(name="smo_cart_dish", source="whatsapp", buttons=[],
                                    text="Hi {name}, your {dish} is still waiting for you.").model_dump())
    data["repeat"]["first_message"] = "smo_cart_dish"
    with pytest.raises(NudgeConfigError):
        await config.save(session, data, "test")


async def test_days_out_of_range_are_refused(session):
    with pytest.raises(NudgeConfigError):
        await repeat_on(session, first_days=0)
    with pytest.raises(NudgeConfigError):
        await repeat_on(session, second_days=91)


async def test_where_a_message_is_used(session):
    cfg = await repeat_on(session)
    assert "Repeat orders" in cfg.uses(FIRST)
    assert "Repeat orders" in cfg.uses(SECOND)
    data = cfg.model_dump()
    data["repeat"].update(first_message=None, second_message=None, later_message=FIRST)
    later_only = await config.save(session, data, "test")
    assert "Repeat orders" in later_only.uses(FIRST)


def test_old_settings_load_off_with_the_clients_days():
    us = NudgeSettings.model_validate({"enabled": True})
    assert (us.repeat.active, us.repeat.first_days, us.repeat.second_days) == (False, 5, 7)
    assert (us.repeat.later_days, us.repeat.later_message, us.repeat.assume_delivered) == (5, None, False)
    with tenants.use(tenants.DST):
        india = NudgeSettings.model_validate({"enabled": True})
    assert (india.repeat.first_days, india.repeat.second_days) == (3, 5)


def test_the_us_templates_join_the_list_with_the_first_name():
    row = {"name": FIRST, "status": "APPROVED", "category": "MARKETING", "components": [
        {"type": "BODY", "text": "Hi {{1}}! 😊 Thank you for choosing Shero Home Food!"},
        {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Order Food Again"}]}]}
    found = messages.from_template(row)
    assert found["text"] == "Hi {name}! 😊 Thank you for choosing Shero Home Food!"
    assert found["buttons"] == ["Order Food Again"]


async def test_the_report_has_a_row_for_each(session, customer, phone):
    await repeat_on(session)
    order(session, customer, delivered_days=5.5)
    await session.flush()
    await runner.run(session, NOW)
    rows = {r.stage: r for r in await report.build(session, NOW - timedelta(days=1),
                                                   NOW + timedelta(days=2))}
    assert (rows["After 1st order"].stage_sent, rows["After 1st order"].followups_sent) == (1, 0)
