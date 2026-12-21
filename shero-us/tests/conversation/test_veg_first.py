"""Shero US asks Veg or Non-veg before the menu (handlers/menu.show_cuisines):
Veg opens the menu as usual, Non-veg goes to the website's pickup page.
DST India never asks."""

from __future__ import annotations

import pytest

from app.core.config import DstSettings, Settings, settings
from app.core.exceptions import IntegrationError
from app.db.models import ConversationStep
from app.services.conversation import prompts as p
from app.services.conversation.engine import handle_event
from app.services.conversation.handlers.menu import NONVEG, VEG, food_type_of
from tests.conversation.test_happy_path import (  # noqa: F401 - `bot` is a fixture
    _sign_up,
    _state,
    _with_signed_links,
    bot,
    reply,
    text,
)

PICKUP = "https://www.shero.us/pickup"


@pytest.fixture
def asks(monkeypatch):
    """Shero US as it ships: the question on, menu links signed."""
    monkeypatch.setattr(settings, "ask_veg_first", True)
    _with_signed_links(monkeypatch)


def menu_link_sent(bot) -> bool:
    return any(m.kind == "template" and m.body == "menu_link_v2" for m in bot.sent)


def asked(bot) -> bool:
    last = bot.last()
    return (last.kind == "buttons" and last.body == p.FOOD_TYPE_PROMPT
            and last.payload["buttons"] == [(p.FOOD_VEG, "Veg"), (p.FOOD_NONVEG, "Non-veg")])


async def _to_the_question(session, bot):
    await _sign_up(session, bot)
    bot.clear()
    await handle_event(session, reply(p.MENU_ORDER))


def test_shero_us_asks_and_dst_india_does_not():
    assert Settings.model_fields["ask_veg_first"].default is True
    assert DstSettings.model_fields["ask_veg_first"].default is False
    assert Settings.model_fields["nonveg_order_url"].default == PICKUP


async def test_the_question_comes_before_the_menu(session, outlet, menu, bot, asks):
    await _to_the_question(session, bot)

    assert asked(bot) and not menu_link_sent(bot)
    _, conversation = await _state(session)
    assert conversation.step == ConversationStep.AWAIT_FOOD_TYPE
    assert all(len(title) <= 20 for _, title in bot.last().payload["buttons"])


async def test_veg_opens_our_menu(session, outlet, menu, bot, asks):
    await _to_the_question(session, bot)
    bot.clear()

    await handle_event(session, reply(p.FOOD_VEG))

    assert menu_link_sent(bot)
    _, conversation = await _state(session)
    assert conversation.step == ConversationStep.CUISINE_MENU


async def test_non_veg_goes_to_the_pickup_page(session, outlet, menu, bot, asks):
    await _to_the_question(session, bot)
    bot.clear()

    await handle_event(session, reply(p.FOOD_NONVEG))

    assert [m.kind for m in bot.sent] == ["cta_url"]
    assert bot.last().payload == {"url": PICKUP, "label": p.NONVEG_BUTTON_LABEL}
    assert not menu_link_sent(bot)

    # Still on the question: typing "veg" now opens the menu.
    bot.clear()
    await handle_event(session, text("veg"))
    assert menu_link_sent(bot)


async def test_without_a_button_the_link_is_written_out(session, outlet, menu, bot, asks,
                                                        monkeypatch):
    async def refused(*args, **kwargs):
        raise IntegrationError("gallabox", "cta_url not supported")

    await _to_the_question(session, bot)
    monkeypatch.setattr(bot, "send_cta_url", refused)
    bot.clear()

    await handle_event(session, text("Non veg"))

    assert bot.last().kind == "text" and PICKUP in bot.last().body


async def test_an_unclear_answer_asks_again(session, outlet, menu, bot, asks):
    await _to_the_question(session, bot)
    bot.clear()

    await handle_event(session, text("not sure"))

    assert asked(bot) and not menu_link_sent(bot)


async def test_a_fresh_link_does_not_ask_again_but_a_new_hi_does(session, outlet, menu, bot,
                                                                 asks):
    await _to_the_question(session, bot)
    await handle_event(session, reply(p.FOOD_VEG))
    bot.clear()

    await handle_event(session, reply(p.BTN_NEW_LINK))      # "Get new link"
    assert menu_link_sent(bot)

    await handle_event(session, text("hi"))                 # a new start
    bot.clear()
    await handle_event(session, reply(p.MENU_ORDER))
    assert asked(bot)


@pytest.mark.parametrize("said, kind", [
    ("food:veg", VEG), ("Veg", VEG), (" veg ", VEG), ("Pure veg", VEG), ("vegetarian", VEG),
    ("food:nonveg", NONVEG), ("Non-veg", NONVEG), ("non veg", NONVEG), ("NONVEG", NONVEG),
    ("non-vegetarian", NONVEG), ("Chicken", NONVEG),
    ("not sure", None), ("", None), ("vegan please", None),
])
def test_typed_answers(said, kind):
    assert food_type_of(said) == kind
