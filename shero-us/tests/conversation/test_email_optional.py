"""The email question, switched on or off on the Bot replies page."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.db.models import AdminUser, ConversationStep, Customer, LeadStage
from app.services.conversation import prompts as p
from app.services.conversation.engine import handle_event
from tests.conversation.test_happy_path import _state, bot, reply, text  # noqa: F401


@pytest.fixture
def no_email(monkeypatch):
    monkeypatch.setattr(settings, "ask_customer_email", "off")


async def test_switched_off_the_name_leads_straight_to_the_menu(session, outlet, menu, bot, no_email):
    await handle_event(session, text("hi"))
    await handle_event(session, text("Asha Menon"))

    customer, conversation = await _state(session)
    assert conversation.step == ConversationStep.MAIN_MENU
    assert customer.name == "Asha Menon" and customer.email is None
    assert customer.lead_stage == LeadStage.DETAILS_CAPTURED
    assert not any("email" in m.body.lower() for m in bot.sent)

    # Coming back later: greeted by name, never asked for the email.
    bot.clear()
    await handle_event(session, text("hi"))
    _, conversation = await _state(session)
    assert conversation.step == ConversationStep.MAIN_MENU
    assert not any("email" in m.body.lower() for m in bot.sent)


async def test_switched_on_the_email_is_still_asked(session, outlet, menu, bot, monkeypatch):
    monkeypatch.setattr(settings, "ask_customer_email", "")          # nothing saved = on
    await handle_event(session, text("hi"))
    await handle_event(session, text("Asha Menon"))

    _, conversation = await _state(session)
    assert conversation.step == ConversationStep.AWAIT_EMAIL
    assert bot.last().body == p.ASK_EMAIL.format(name="Asha Menon")


@pytest.mark.parametrize("answer, email", [("ok", None), ("asha@example.com", "asha@example.com")])
async def test_asked_just_before_it_was_switched_off(session, outlet, menu, bot, monkeypatch,
                                                     answer, email):
    monkeypatch.setattr(settings, "ask_customer_email", "")
    await handle_event(session, text("hi"))
    await handle_event(session, text("Asha Menon"))
    monkeypatch.setattr(settings, "ask_customer_email", "off")

    await handle_event(session, text(answer))

    customer, conversation = await _state(session)
    assert conversation.step == ConversationStep.MAIN_MENU and customer.email == email


def test_details_need_the_email_only_while_it_is_asked(monkeypatch):
    customer = Customer(whatsapp_number="17325550142", name="Asha")
    monkeypatch.setattr(settings, "ask_customer_email", "on")
    assert not customer.has_details
    monkeypatch.setattr(settings, "ask_customer_email", "off")
    assert customer.has_details


async def test_the_switch_on_the_bot_replies_page(session, monkeypatch):
    from app.admin import router
    from app.admin.deps import require_admin
    from app.db.session import get_session

    monkeypatch.setattr(settings, "ask_customer_email", "")      # restored after the test
    monkeypatch.setattr(settings, "admin_session_secret", "test-secret")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@test", name="Ops", password_hash="x", is_active=True)
    client = TestClient(app, follow_redirects=False)

    page = client.get("/admin/bot-replies").text
    assert "Their email" in page and 'name="ask_email" value="on" checked' in page

    assert client.post("/admin/bot-replies/email", data={}).status_code == 303
    assert not settings.asks_customer_email
    assert "never asks for an email" in client.get("/admin/bot-replies").text

    client.post("/admin/bot-replies/email", data={"ask_email": "1"})
    assert settings.asks_customer_email

    client.post("/admin/bot-replies/email", data={"ask_email": "optional"})
    assert settings.email_skippable and not settings.email_required
    assert 'value="optional" checked' in client.get("/admin/bot-replies").text

    client.post("/admin/bot-replies/email", data={"ask_email": "rubbish"})
    assert not settings.asks_customer_email


# --- optional: asked, with a Skip button ------------------------------------------------------
@pytest.fixture
def optional(monkeypatch):
    monkeypatch.setattr(settings, "ask_customer_email", "optional")


async def test_optional_asks_with_skip_and_change_name(session, outlet, menu, bot, optional):
    await handle_event(session, text("hi"))
    await handle_event(session, text("Asha Menon"))

    _, conversation = await _state(session)
    assert conversation.step == ConversationStep.AWAIT_EMAIL
    asked = bot.last()
    assert asked.body == p.ASK_EMAIL_OPTIONAL.format(name="Asha Menon")
    assert asked.payload["buttons"] == [(p.CHANGE_NAME, p.BTN_CHANGE_NAME),
                                      (p.SKIP_EMAIL, p.BTN_SKIP_EMAIL)]


@pytest.mark.parametrize("answer", [reply(p.SKIP_EMAIL), text("Skip"), text("no"), text("later")])
async def test_skip_goes_to_the_menu_and_is_never_asked_again(session, outlet, menu, bot,
                                                             optional, answer):
    await handle_event(session, text("hi"))
    await handle_event(session, text("Asha Menon"))
    await handle_event(session, answer)

    customer, conversation = await _state(session)
    assert conversation.step == ConversationStep.MAIN_MENU
    assert customer.email is None and customer.has_details
    assert customer.lead_stage == LeadStage.DETAILS_CAPTURED

    bot.clear()
    await handle_event(session, text("hi"))
    assert not any("email" in m.body.lower() for m in bot.sent)


async def test_optional_still_keeps_an_email_and_re_asks_a_bad_one(session, outlet, menu, bot,
                                                                  optional):
    await handle_event(session, text("hi"))
    await handle_event(session, text("Asha Menon"))
    await handle_event(session, text("asha@"))
    assert bot.last().body == p.EMAIL_REASK
    assert (p.SKIP_EMAIL, p.BTN_SKIP_EMAIL) in bot.last().payload["buttons"]

    await handle_event(session, text("asha@example.com"))
    customer, conversation = await _state(session)
    assert conversation.step == ConversationStep.MAIN_MENU
    assert customer.email == "asha@example.com"


async def test_required_never_shows_skip_and_skip_is_not_an_email(session, outlet, menu, bot,
                                                                 monkeypatch):
    monkeypatch.setattr(settings, "ask_customer_email", "on")
    await handle_event(session, text("hi"))
    await handle_event(session, text("Asha Menon"))
    assert bot.last().payload["buttons"] == [(p.CHANGE_NAME, p.BTN_CHANGE_NAME)]
    await handle_event(session, text("skip"))
    _, conversation = await _state(session)
    assert conversation.step == ConversationStep.AWAIT_EMAIL


# -- a name that came in after the question (client, 29 Dec 2026: reorder asks the name) ---
async def test_a_name_filled_in_later_is_not_asked_again(session, outlet, menu, bot, no_email):
    await handle_event(session, text("hi"))                  # asked for the name, no answer
    customer, conversation = await _state(session)
    assert conversation.step == ConversationStep.AWAIT_NAME
    customer.name = "Asha Menon"                             # e.g. from their WhatsApp profile
    await session.flush()

    bot.clear()
    await handle_event(session, text("I want to order biryani"))
    customer, conversation = await _state(session)
    assert customer.name == "Asha Menon"                     # not replaced by the message
    assert conversation.step == ConversationStep.MAIN_MENU
    assert not any("name" in m.body.lower() and "?" in m.body for m in bot.sent)
    assert any("Asha" in m.body for m in bot.sent)           # greeted by name


async def test_change_name_still_asks_for_the_name(session, outlet, menu, bot, optional):
    await handle_event(session, text("hi"))
    await handle_event(session, text("Asha Menon"))
    await handle_event(session, reply(p.CHANGE_NAME))
    assert bot.last().body == p.ASK_NAME_AGAIN
    await handle_event(session, text("Asha Nair"))
    customer, conversation = await _state(session)
    assert customer.name == "Asha Nair" and conversation.step == ConversationStep.AWAIT_EMAIL
