"""The Party Orders conversation on WhatsApp: the welcome, the name, the
number confirmed (Yes, Proceed), the email only when its
question is switched on, and then one link to the party page."""

from __future__ import annotations

from app.party import config, orders
from app.party import content as c
from tests.party.conftest import NUMBER, say, to_link


async def _order(session):
    return await orders.current(session, NUMBER)


async def test_party_order_gets_the_welcome_then_the_name_then_the_link(session, cfg, rec):
    assert await say(session, cfg, "Party Order") == "welcome"
    kind, body, buttons = rec.last()
    assert kind == "buttons" and "Welcome to *Shero Party Orders*" in body
    assert buttons == [("party:start", "Start Party Order"), ("party:track", "Track Existing Order")]

    assert await say(session, cfg, button="party:start", title="Start Party Order") == "asked name"
    assert rec.last()[1] == "May I know your name?"          # no "Lovely!" (Anand, 18 Dec)

    assert await say(session, cfg, "priya raman") == "asked to proceed"
    kind, body, buttons = rec.last()
    assert body.startswith("Thanks Priya!") and "••••• 0001" in body
    assert [t for _, t in buttons] == ["Yes, Proceed"]       # no Later / No (Anand, 18 Dec)

    # The email question is off by default: Yes goes straight to the link.
    assert await say(session, cfg, button="party:yes", title="Yes, Proceed") == "link sent"
    kind, body, (url, label) = rec.last()
    order = await _order(session)
    assert kind == "link" and label == "Open Party Menu" and url.endswith(f"/party/{order.token}")
    assert "Event details" in body and "Delivery location" in body
    assert order.customer_name == "Priya Raman" and order.stage == c.LINK_SENT
    assert order.response_tag == c.RESP_YES and order.step == c.ON_PAGE
    assert order.number.startswith("PO-")


async def test_the_email_is_asked_only_while_its_question_is_switched_on(session, cfg, rec):
    cfg = await config.save(session, {**cfg.model_dump(), "ask_email": True}, "test@shero")
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    assert await say(session, cfg, button="party:yes") == "asked email"
    assert "email address" in rec.last()[1] and rec.buttons() == ["Skip"]

    assert await say(session, cfg, "not an email") == "email re-asked"
    assert await say(session, cfg, "Priya@Example.com") == "link sent"
    assert (await _order(session)).email == "priya@example.com"


async def test_the_email_question_can_be_skipped(session, cfg, rec):
    cfg = await config.save(session, {**cfg.model_dump(), "ask_email": True}, "test@shero")
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    await say(session, cfg, button="party:yes")
    assert await say(session, cfg, button="party:skip_email", title="Skip") == "link sent"
    assert (await _order(session)).email is None


async def test_no_closes_the_journey_politely(session, cfg, rec):
    # No is no longer a button; typed (or tapped in an older chat) it still works.
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    assert await say(session, cfg, button="party:no", title="No") == "declined"
    assert "No problem, Priya" in rec.last()[1]
    assert await _order(session) is None            # closed: nothing open for the number


async def test_typed_later_and_no_still_work(session, cfg, rec):
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    assert await say(session, cfg, "later") == "asked when"
    assert rec.buttons() == ["Tomorrow", "In 3 days", "Next week"]


async def test_later_asks_when_and_keeps_the_date(session, cfg, rec):
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    assert await say(session, cfg, button="party:later", title="Later") == "asked when"
    assert rec.buttons() == ["Tomorrow", "In 3 days", "Next week"]
    assert await say(session, cfg, button="party:later:3", title="In 3 days") == "later set"
    order = await _order(session)
    assert order.followup_at is not None and order.response_tag == c.RESP_LATER
    assert order.retarget_tag == c.RT_LATER and "I'll message you on" in rec.last()[1]


async def test_a_keyword_is_not_taken_as_a_name(session, cfg, rec):
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    assert await say(session, cfg, "Party Order") == "asked name"
    assert await say(session, cfg, "12345") == "name re-asked"
    assert (await _order(session)).customer_name is None


async def test_help_hands_the_chat_to_an_executive_and_the_bot_goes_quiet(session, cfg, rec):
    order = await to_link(session, cfg)
    assert await say(session, cfg, "help") == "to team"
    assert order.with_team and order.needs_executive and "handover" in rec.kinds()
    rec.clear()
    assert await say(session, cfg, "are you there?") == "with team"
    assert rec.to_customer() == []


async def test_a_returning_customer_is_not_asked_their_name_again(session, cfg, rec):
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    await say(session, cfg, button="party:no")
    rec.clear()
    await say(session, cfg, "party order")
    assert await say(session, cfg, button="party:start") == "asked to proceed"
    assert rec.last()[1].startswith("Thanks Priya!")


async def test_writing_again_while_on_the_page_sends_the_link_again(session, cfg, rec):
    order = await to_link(session, cfg)
    rec.clear()
    assert await say(session, cfg, "ok thanks") == "link sent"
    kind, body, (url, _) = rec.last()
    assert kind == "link" and url.endswith(order.token) and "still" not in body.lower()


async def test_a_closed_task_does_not_leave_the_chat_silent_for_good(session, cfg, rec):
    """The executive closes the task but does not hand the chat back: the bot
    stays quiet to ordinary messages, and answers once the customer starts
    again. While the task is open it stays quiet even then."""
    order = await to_link(session, cfg)
    await say(session, cfg, "help")
    assert await say(session, cfg, "Party Order") == "with team"         # task still open
    await orders.resolve(session, order, "called them", by="Ops")
    assert order.with_team
    assert await say(session, cfg, "thanks") == "with team"
    rec.clear()
    assert await say(session, cfg, "Party Order") == "link sent"
    assert not order.with_team and rec.last()[0] == "link"


async def test_a_paid_customer_mentioning_the_party_does_not_start_a_new_order(session, cfg, rec):
    from datetime import datetime, timezone

    order = await to_link(session, cfg)
    order.paid_at, order.step = datetime.now(timezone.utc), c.FEEDBACK
    await session.flush()
    rec.clear()
    # Their feedback holds the word "party": it is kept as feedback.
    assert await say(session, cfg, "The party was great, thank you") == "feedback"
    assert order.feedback_text == "The party was great, thank you"
    assert (await orders.current(session, NUMBER)) is None            # closed, and no new lead
    assert "Welcome" not in " ".join(str(s[1]) for s in rec.to_customer())


async def test_a_paid_customer_asking_about_their_party_order_gets_its_status(session, cfg, rec):
    from datetime import datetime, timezone

    order = await to_link(session, cfg)
    order.paid_at, order.step = datetime.now(timezone.utc), c.PAID
    await session.flush()
    assert await say(session, cfg, "when will my party order arrive?") == "paid status"
    assert (await orders.current(session, NUMBER)).id == order.id
    # The keyword by itself, or the button, still plans the next one.
    assert await say(session, cfg, "Party Order") == "welcome"
    assert (await orders.current(session, NUMBER)).id != order.id


async def test_no_is_understood_after_later_and_on_the_page(session, cfg, rec):
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    await say(session, cfg, button="party:later")
    order = await _order(session)
    assert await say(session, cfg, "no") == "declined"
    assert order.closed_at is not None and order.response_tag == c.RESP_NO

    order = await to_link(session, cfg)                      # a new one, up to the page
    assert await say(session, cfg, "No") == "declined"
    assert order.closed_at is not None


async def test_stop_ends_the_reminders(session, cfg, rec):
    order = await to_link(session, cfg)
    assert await say(session, cfg, "STOP") == "stopped"
    assert order.opted_out and order.retarget_tag == c.RT_SUPPRESSED


# -- questions the bot can't answer (client, 29 Dec 2026: "Sorry, I do not understand") -------
async def test_a_question_at_the_welcome_offers_the_team_not_the_same_card(session, cfg, rec):
    await say(session, cfg, "Party Order")
    rec.clear()
    assert await say(session, cfg, "How many people can be served per tray size?") \
        == "question: team offered"
    kind, body, buttons = rec.last()
    assert kind == "buttons" and "Talk to our team" in body and "Welcome" not in body
    assert [t for _, t in buttons] == ["Start Party Order", "Talk to our team"]

    # Asking again: a person answers, not the bot.
    assert await say(session, cfg, "Are you based in Baltimore?") == "question: to the team"
    order = await _order(session)
    assert order.with_team and "party team" in rec.last()[1]
    assert await say(session, cfg, "hello?") == "with team"     # the bot stays quiet


async def test_the_journey_still_starts_after_a_question(session, cfg, rec):
    await say(session, cfg, "Party Order")
    await say(session, cfg, "What are your menu options and prices?")
    assert await say(session, cfg, button="party:start", title="Start Party Order") == "asked name"


async def test_a_thank_you_at_the_welcome_gets_no_reply(session, cfg, rec):
    await say(session, cfg, "Party Order")
    rec.clear()
    assert await say(session, cfg, "Got it") == "thanked: no reply"
    assert rec.sent == []


async def test_a_short_unexpected_reply_still_gets_the_step_again(session, cfg, rec):
    await say(session, cfg, "party order")
    await say(session, cfg, button="party:start")
    await say(session, cfg, "Priya")
    rec.clear()
    assert await say(session, cfg, "Biryani") == "asked to proceed"
    assert rec.last()[1].startswith("Thanks Priya!")


async def test_a_question_on_the_page_offers_the_team(session, cfg, rec):
    await to_link(session, cfg)
    rec.clear()
    assert await say(session, cfg, "Can I order for a larger party of 80?") == "question: team offered"
    kind, body, buttons = rec.last()
    assert "party page" in body and [t for _, t in buttons] == ["Talk to our team"]
    assert await say(session, cfg, "ok thanks") == "link sent"   # a thank-you: the link again
