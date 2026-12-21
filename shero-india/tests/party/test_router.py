"""Which WhatsApp messages are Party Orders', and that everything else goes
to the ordering bot exactly as before."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.api.routes import webhooks_gallabox
from app.core.config import settings
from app.party import config, orders, router
from app.party import content as c
from tests.party.conftest import NUMBER, event, to_link


async def test_off_it_takes_nothing(session, rec):
    assert await router.route(session, event("Party Order")) is None
    assert rec.sent == [] and await orders.current(session, NUMBER) is None


async def test_test_mode_answers_only_the_test_numbers(session, cfg, rec):
    assert await router.route(session, event("Party Order", number="919999900000")) is None
    taken = await router.route(session, event("Party Order"))
    assert taken == {"status": "ok", "reason": "party: welcome"}


async def test_the_keyword_starts_it_also_as_a_welcome_menu_button(session, cfg, rec):
    taken = await router.route(session, event(button="menu:3", title="Party Order"))
    assert taken["reason"] == "party: welcome"
    assert rec.last()[2] == [("party:start", "Start Party Order"),
                             ("party:track", "Track Existing Order")]


async def test_an_unrelated_message_is_left_to_the_ordering_bot(session, cfg, rec):
    assert await router.route(session, event("hi")) is None
    assert await router.route(session, event(button="cart:checkout", title="Checkout")) is None
    assert rec.sent == []


async def test_someone_mid_journey_is_answered_without_the_keyword(session, cfg, rec):
    await router.route(session, event("party order"))
    await router.route(session, event(button="party:start", title="Start Party Order"))
    taken = await router.route(session, event("Priya"))              # their name
    assert taken["reason"] == "party: asked to proceed"


async def test_a_day_later_free_text_is_the_ordering_bots_again(session, cfg, rec):
    order = await to_link(session, cfg)
    order.last_outbound_at = orders.now() - timedelta(hours=25)
    assert await router.route(session, event("what's on the menu today")) is None
    # Their party buttons still work, whenever they are tapped.
    assert (await router.route(session, event(button="party:team")))["reason"] == "party: to team"


async def test_the_ordering_bots_own_keywords_stay_its_own(session, cfg, rec):
    """Mid party journey, "Hungry Now? Order Food" still starts the food bot."""
    await to_link(session, cfg)
    assert settings.bot_trigger_keywords == ""            # India's built-in triggers apply
    assert await router.route(session, event("Hungry Now? Order Food")) is None
    assert await router.route(session, event("ok")) is not None


async def _typing_an_address(session, *, ago: timedelta = timedelta(0)) -> None:
    """The ordering bot asked this customer for their address."""
    from app.db.models import Conversation, ConversationStep
    from app.services.customers import get_or_create_customer

    customer, _ = await get_or_create_customer(session, NUMBER)
    session.add(Conversation(customer_id=customer.id, step=ConversationStep.AWAIT_ADDRESS,
                             last_message_at=orders.now() - ago))
    await session.flush()


async def test_an_address_typed_for_a_food_order_is_not_taken(session, cfg, rec):
    order = await to_link(session, cfg)
    order.last_outbound_at = orders.now() - timedelta(hours=2)       # the party link, earlier
    await _typing_an_address(session)
    rec.clear()
    assert await router.route(session, event("12 Lake View Road, Anna Nagar")) is None
    assert rec.sent == []
    # Party Orders by name still gets there.
    assert await router.route(session, event("party order")) is not None


async def test_when_party_orders_spoke_last_the_answer_is_its_own(session, cfg, rec):
    await router.route(session, event("party order"))
    await _typing_an_address(session, ago=timedelta(hours=3))        # an older food order
    await router.route(session, event(button="party:start", title="Start Party Order"))
    taken = await router.route(session, event("Priya"))
    assert taken["reason"] == "party: asked to proceed"


async def test_with_an_executive_the_food_bots_keywords_still_reach_it(session, cfg, rec):
    order = await to_link(session, cfg)
    await router.route(session, event("help"))
    assert order.with_team
    assert await router.route(session, event("Hungry Now? Order Food")) is None


async def test_a_closed_task_does_not_hold_the_chat_for_ever(session, cfg, rec):
    order = await to_link(session, cfg)
    await router.route(session, event("help"))
    order.executive_since = None                         # the task was closed, not handed back
    order.last_outbound_at = orders.now() - timedelta(days=8)
    order.last_activity_at = orders.now()                # they wrote a minute ago
    assert await router.route(session, event("is anyone there")) is None


async def test_an_order_with_an_executive_keeps_its_chat_and_the_bot_stays_silent(
        session, cfg, rec):
    order = await to_link(session, cfg)
    await router.route(session, event("help"))
    assert order.with_team
    rec.clear()
    taken = await router.route(session, event("hello, anyone?"))
    assert taken == {"status": "ok", "reason": "party: with team"}
    assert rec.to_customer() == []


async def test_a_repeated_webhook_is_answered_once(session, cfg, rec):
    first = event("Party Order")
    assert (await router.route(session, first))["status"] == "ok"
    rec.clear()
    again = await router.route(session, first)                        # Gallabox retried
    assert again == {"status": "ignored", "reason": "party: duplicate"} and rec.sent == []


async def test_the_webhook_asks_party_orders_before_the_ordering_bot(session, cfg, rec):
    ev = event("Party Order")
    answer = await webhooks_gallabox._handle({}, ev, "", session)
    assert answer == {"status": "ok", "reason": "party: welcome"}
    assert (await orders.current(session, NUMBER)).stage == c.NEW


async def test_live_mode_answers_everyone(session, cfg, rec):
    await config.save(session, {**cfg.model_dump(), "mode": "live"}, "t")
    taken = await router.route(session, event("party", number="919999900000"))
    assert taken["reason"] == "party: welcome"


async def _closed(session, cfg, rec, *, days_ago: float = 0):
    order = await to_link(session, cfg)
    order.closed_at = orders.now() - timedelta(days=days_ago)
    order.closed_reason = "closed by the team"
    await session.flush()
    rec.sent.clear()
    return order


async def test_after_the_team_closes_it_the_customer_is_answered(session, cfg, rec):
    """17 Dec 2026: after the team closed PO-261217-LVX9K, the customer's "hi"
    went to the ordering bot (keywords only) and nobody answered. Now: told it
    is closed, with Start Party Order and Talk to our team."""
    order = await _closed(session, cfg, rec)
    taken = await router.route(session, event("is it confirmed?"))
    assert taken["reason"] == "party: after closing: told it is closed"
    assert order.number in rec.last()[1] or order.number in str(rec.last())
    assert ("party:start", "Start Party Order") in rec.last()[2]
    assert ("party:team", "Talk to our team") in rec.last()[2]
    assert order.closed_at is not None                       # still closed after one message
    # Writing again the same day: the order comes back for the team.
    again = await router.route(session, event("please reply"))
    assert again["reason"] == "party: after closing: to the team"
    assert order.closed_at is None and order.needs_executive and order.with_team


async def test_talk_to_our_team_after_closing_reopens_it_for_the_team(session, cfg, rec):
    order = await _closed(session, cfg, rec)
    taken = await router.route(session, event(button="party:team", title="Talk to our team"))
    assert taken["reason"] == "party: after closing: to the team"
    assert order.closed_at is None and order.needs_executive
    assert await orders.current(session, NUMBER) is order        # back on the open list


async def test_after_closing_food_keywords_and_old_orders_stay_the_ordering_bots(session, cfg, rec):
    await _closed(session, cfg, rec)
    assert await router.route(session, event("Hungry Now? Order Food")) is None
    assert await router.route(session, event(button="cart:checkout", title="Checkout")) is None


async def test_an_order_closed_long_ago_is_left_to_the_ordering_bot(session, cfg, rec):
    await _closed(session, cfg, rec, days_ago=orders.CLOSED_REPLY_DAYS + 1)
    assert await router.route(session, event("hi")) is None


async def test_start_party_order_after_closing_starts_a_new_one(session, cfg, rec):
    old = await _closed(session, cfg, rec)
    await router.route(session, event(button="party:start", title="Start Party Order"))
    new = await orders.current(session, NUMBER)
    assert new is not None and new.id != old.id and old.closed_at is not None


# --- a bare "hi" is SMO India's menu's (21 Dec 2026) --------------------------------
@pytest.mark.parametrize("said, is_greeting", [
    ("hi", True), ("Hi!", True), ("Hello", True), ("hii", True), ("good morning", True),
    ("Vanakkam", True), ("hi, I want a party order for 50", False), ("Priya", False),
    ("hi 👋", False), ("", False)])
def test_what_a_bare_greeting_is(said, is_greeting):
    assert router.greeting(event(said)) is is_greeting


async def test_hi_mid_journey_is_left_to_the_welcome_menu(session, cfg, rec):
    """SMO India's list answers it; Party Order on the list carries on."""
    await router.route(session, event("party order"))
    await router.route(session, event(button="party:start", title="Start Party Order"))
    rec.clear()
    assert await router.route(session, event("hi")) is None
    assert await router.route(session, event("Hello!")) is None
    assert rec.sent == []
    taken = await router.route(session, event(button="menu:3", title="Party Order"))
    assert taken["reason"] != "party: welcome"                         # carried on, not new
    assert (await router.route(session, event("Priya")))["reason"] == "party: asked to proceed"


async def test_hi_after_closing_is_left_to_the_welcome_menu(session, cfg, rec):
    await _closed(session, cfg, rec)
    assert await router.route(session, event("hi")) is None
    assert await router.route(session, event("good evening")) is None
    assert rec.sent == []


async def test_with_an_executive_a_hi_stays_with_the_executive(session, cfg, rec):
    order = await to_link(session, cfg)
    await router.route(session, event("help"))
    assert order.with_team
    rec.clear()
    assert (await router.route(session, event("hi")))["reason"] == "party: with team"
    assert rec.to_customer() == []
