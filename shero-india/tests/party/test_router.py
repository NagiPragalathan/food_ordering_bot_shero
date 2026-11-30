"""Which WhatsApp messages are Party Orders', and that everything else goes
to the ordering bot exactly as before."""

from __future__ import annotations

from datetime import timedelta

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
    assert rec.last()[2] == [("party:start", "Start Party Order")]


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
