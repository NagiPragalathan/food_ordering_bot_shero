"""After the rating, one optional comment (handlers/feedback.py): kept on the
order, sent on the status webhook, and never mistaken for a keyword or for a
new conversation days later."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.api.routes import integration
from app.core.config import settings
from app.db.models import ConversationStep, OrderStage
from app.db.models.ops_webhook import OpsWebhook
from app.services.conversation import prompts as p
from app.services.conversation.engine import handle_event
from tests.conversation.test_happy_path import _state, bot, reply, text  # noqa: F401
from tests.test_ops_api import _order


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setattr(settings, "ops_webhook_url", "https://them.test/hook")
    monkeypatch.setattr(settings, "ops_webhook_secret", "whsec_test")


async def _asked_to_rate(session, customer, outlet):
    order = await _order(session, customer, outlet, stage=OrderStage.DELIVERED)
    _, conversation = await _state(session)
    conversation.step = str(ConversationStep.AWAIT_FEEDBACK)
    await session.flush()
    return order


async def test_the_rating_then_a_comment_are_kept_and_sent(session, customer, outlet, bot,
                                                          webhook):
    order = await _asked_to_rate(session, customer, outlet)

    await handle_event(session, reply("rating:good"))
    _, conversation = await _state(session)
    assert order.feedback_rating == "Good" and order.feedback_received_at
    assert bot.last().body == p.FEEDBACK_ASK_COMMENT
    assert conversation.step == ConversationStep.AWAIT_FEEDBACK_COMMENT

    await handle_event(session, text("  The sambar was a little   cold. "))
    _, conversation = await _state(session)
    assert order.feedback_comment == "The sambar was a little cold."
    assert bot.last().body == p.FEEDBACK_COMMENT_THANKS
    assert conversation.step == ConversationStep.COMPLETED

    events = (await session.execute(select(OpsWebhook).where(
        OpsWebhook.event == "order.feedback").order_by(OpsWebhook.queued_at))).scalars().all()
    assert [e.payload["feedback_comment"] for e in events] == [None, "The sambar was a little cold."]
    assert all(e.payload["feedback"] == "Good" for e in events)

    await session.refresh(order)                 # as the API reads it: fresh from the database
    body = (await integration.orders_out(session, [order]))[0]
    assert body["feedback"] == "Good" and body["feedback_comment"] == "The sambar was a little cold."
    assert body["feedback_at"]


async def test_a_keyword_after_the_rating_is_not_a_comment(session, customer, outlet, bot):
    order = await _asked_to_rate(session, customer, outlet)
    await handle_event(session, reply("rating:great"))

    await handle_event(session, text("hi"))

    _, conversation = await _state(session)
    assert order.feedback_comment is None
    assert conversation.step == ConversationStep.MAIN_MENU


async def test_a_message_days_later_starts_afresh(session, customer, outlet, bot):
    order = await _asked_to_rate(session, customer, outlet)
    await handle_event(session, reply("rating:great"))
    order.feedback_received_at = datetime.now(timezone.utc) - timedelta(days=2)
    await session.flush()

    await handle_event(session, text("Do you have biryani this weekend?"))

    _, conversation = await _state(session)
    assert order.feedback_comment is None
    assert conversation.step == ConversationStep.MAIN_MENU


async def test_tapping_another_rating_changes_it(session, customer, outlet, bot):
    order = await _asked_to_rate(session, customer, outlet)
    await handle_event(session, reply("rating:great"))

    await handle_event(session, reply("rating:poor"))

    _, conversation = await _state(session)
    assert order.feedback_rating == "Poor" and order.feedback_comment is None
    assert conversation.step == ConversationStep.AWAIT_FEEDBACK_COMMENT


async def test_a_new_rating_request_replaces_an_unanswered_comment(session, customer, outlet,
                                                                   bot):
    from app.workers.jobs import _park_for_feedback

    await _asked_to_rate(session, customer, outlet)
    await handle_event(session, reply("rating:good"))

    await _park_for_feedback(session, customer)

    _, conversation = await _state(session)
    assert conversation.step == ConversationStep.AWAIT_FEEDBACK
