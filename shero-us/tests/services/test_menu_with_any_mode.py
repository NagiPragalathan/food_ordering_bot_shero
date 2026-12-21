"""The welcome menu with "Reply to any message" on (SMO India, 19 Dec 2026).

The reported chat: on SMO India's number, which Party Orders India shares
(india.shero.in), a tester wanting a party order was held by the ordering
bot - "hi" and "hello" at its name question got "Sorry, I did not catch
that. Please type your full name." Now, for the numbers that get the menu,
"hi" brings the choice list, Party Order leaves the chat to Party Orders,
and "Hungry Now? Order Food" brings it back to ordering. Everyone else is
answered as before, and the name question answers a greeting, a question
or "not interested" kindly.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.models import Customer, WelcomeMenuChat
from app.services import reply_triggers as rt
from app.services import welcome_menu as wm
from app.services.conversation import prompts as p
from app.services.conversation import validators as v

TESTER = "917401268091"
CUSTOMER = "919840011111"
ORDER, PARTY = "Hungry Now? Order Food", "Party Order"


@pytest.fixture
def india_menu(monkeypatch):
    """SMO India's settings: every message answered, its ad keywords, and the
    menu the bot sends - to the tester only."""
    monkeypatch.setattr(settings, "bot_reply_trigger", rt.ANY)
    monkeypatch.setattr(settings, "bot_trigger_keywords", rt.dump([
        rt.Trigger("Hungry now ?Order Food", rt.CONTAINS, rt.WHATSAPP),
        rt.Trigger("Order now", rt.CONTAINS, rt.WHATSAPP)]))
    monkeypatch.setattr(settings, "ask_customer_email", "off")
    monkeypatch.setattr(settings, "bot_welcome_menu", wm.dump(INDIA_MENU))


# SMO India's own menu (until now sent by its Gallabox flow), sent by the bot.
INDIA_MENU = wm.Menu(enabled=True, text=wm.DST_TEXT, buttons=wm.DST_BUTTONS, numbers=(TESTER,))
OPTIONS = [(b.label, b.label) for b in wm.DST_BUTTONS]


@pytest.fixture
async def chat(session, india_menu, monkeypatch):
    from app.api.routes import webhooks_gallabox
    from app.integrations.gallabox.sender import use_sender
    from tests.conversation.test_happy_path import FakeGallabox

    monkeypatch.setattr(webhooks_gallabox, "verify_gallabox_token", lambda t: True)
    fake, count = FakeGallabox(), iter(range(1, 1000))

    async def send(message: str | None = None, *, button: tuple[str, str] | None = None,
                   pick: str | None = None, number: str = TESTER) -> list:
        if pick:                                           # a row of the menu's list
            whatsapp = {"type": "interactive", "interactive": {"list_reply": {
                "id": pick, "title": pick}}}
        elif button:
            whatsapp = {"type": "interactive", "interactive": {"button_reply": {
                "id": button[0], "title": button[1]}}}
        else:
            whatsapp = {"type": "text", "text": {"body": message}}

        class FakeRequest:
            headers: dict = {}

            async def json(self):
                return {"whatsapp": {"from": number, "id": f"wamid.{next(count)}", **whatsapp}}

        before = len(fake.sent)
        with use_sender(fake):
            await webhooks_gallabox.gallabox_webhook(
                FakeRequest(), session=session, authorization="t",
                x_gallabox_token=None, x_webhook_secret=None, token=None)
        return fake.sent[before:]

    return send


async def _a_moment() -> None:
    """A customer reads the list before tapping: without this, the list and the
    tap can share one clock tick (Windows: about 15 ms) and look simultaneous."""
    await asyncio.sleep(0.05)


def _bodies(sent: list) -> list[str]:
    return [m.body for m in sent]


# --- the stored menu -----------------------------------------------------------------
def test_indias_menu_fits_whatsapp():
    """Four options go as a list (24 characters each), so "Hungry Now? Order
    Food" fits; as reply buttons (three or fewer) it would not (20)."""
    assert INDIA_MENU.as_list and wm.problems(INDIA_MENU) == []
    two = wm.Menu(enabled=True, buttons=(wm.MenuButton(ORDER, rt.WHATSAPP),
                                         wm.MenuButton(PARTY, wm.GALLABOX)))
    assert any("longer than 20" in found for found in wm.problems(two))


def test_the_numbers_are_kept_and_matched_by_their_last_ten_digits():
    menu = wm.Menu(enabled=True, numbers=wm.clean_numbers("91 74012 68091 | Nagi\n7401268091, x"))
    assert menu.numbers == ("917401268091", "7401268091")
    assert wm.parse(wm.dump(menu)) == menu
    assert menu.for_number("917401268091") and menu.for_number("+91 7401268091")
    assert not menu.for_number(CUSTOMER)
    assert wm.Menu(enabled=True).for_number(CUSTOMER)                 # none listed: everyone
    assert "numbers" not in wm.dump(wm.Menu(enabled=True))           # as saved before


# --- the tester: the list, then one bot at a time ----------------------------------------
async def test_hi_brings_the_list_and_party_order_is_left_to_party_orders(session, chat):
    menu = await chat("hi")
    assert [m.kind for m in menu] == ["list"]
    assert menu[0].body == "Hi!\n\nWhat are you looking for today?"
    assert menu[0].payload["rows"] == OPTIONS

    assert await chat(pick=PARTY) == []                               # Party Orders' option
    row = await session.get(WelcomeMenuChat, TESTER)
    assert row.gallabox_flow == PARTY and row.gallabox_at is not None
    assert await chat("Sam") == []                                    # its name question
    assert await chat(button=("party:yes", "Yes, Proceed")) == []     # its own button
    await _a_moment()
    # "hi" gets the list again (owner, 19 Dec 2026): Party Orders leaves a bare
    # greeting to it, and may have no order of theirs any more (deleted).
    again = await chat("hi")
    assert [m.kind for m in again] == ["list"] and again[0].payload["rows"] == OPTIONS
    assert await chat("hello") == []                                  # not twice in a row
    assert await chat("Sam Kumar") == []                              # Party Orders' answer

    back = await chat("Hungry Now? Order Food")                       # the ad's words
    assert "full name" in back[-1].body
    assert (await session.get(WelcomeMenuChat, TESTER)).gallabox_at is None
    assert await chat("Mani")
    assert (await session.execute(select(Customer.name))).scalar_one() == "Mani"


async def test_hi_after_picking_party_again_gets_the_list_again(session, chat):
    """A Party Order pick after the last list: the next "hi" gets the list even
    within OFFER_AGAIN_MINUTES (the reported chat, 19 Dec 2026: the party order
    was deleted from the dashboard, and "hi" got no answer from either bot)."""
    assert [m.kind for m in await chat("hi")] == ["list"]
    await _a_moment()
    assert await chat(pick=PARTY) == []
    await _a_moment()
    assert [m.kind for m in await chat("hi")] == ["list"]
    await _a_moment()
    assert await chat(pick=PARTY) == []
    await _a_moment()
    assert [m.kind for m in await chat("Hi!")] == ["list"]
    await _a_moment()
    assert await chat("hii") == []
    assert await chat("what is the price?") == []                     # not a greeting: Party Orders'


async def test_order_food_on_the_list_starts_ordering(session, chat):
    await chat("hi")
    asked = await chat(pick=ORDER)
    assert "full name" in asked[-1].body


async def test_the_other_options_are_left_to_gallabox(session, chat):
    await chat("hi")
    assert await chat(pick="Food Subscription") == []
    assert (await session.get(WelcomeMenuChat, TESTER)).gallabox_flow == "Food Subscription"


@pytest.mark.parametrize("typed", ["Party orders", "party", "I want a party order",
                                   "PARTY ORDER!"])
async def test_typed_party_words_are_left_to_party_orders(session, chat, typed):
    """Party Orders India starts on "party", "party order(s)" anywhere in the
    message; at the name question the ordering bot took "party" or "Party
    orders" as a name and answered too."""
    await chat("hi")
    await chat(pick=ORDER)                                            # at the name question
    assert await chat(typed) == []
    assert (await session.get(WelcomeMenuChat, TESTER)).gallabox_flow == PARTY
    assert (await session.execute(select(Customer.name))).scalar_one_or_none() is None


@pytest.mark.parametrize("typed, option", [
    ("Party orders", PARTY), ("party", PARTY), ("can I get a party order?", PARTY),
    ("Sweets", "Sweets & Snacks"), ("sweets and snacks", "Sweets & Snacks"),
    ("food subscriptions", "Food Subscription"),
    ("food", None), ("order", None), ("Order food", None), ("Mani", None), ("", None)])
def test_another_bots_option_in_what_they_typed(typed, option):
    """The option's words, or its first word alone unless this bot's own
    options use it too ("food" is in "Hungry Now? Order Food")."""
    found = INDIA_MENU.other_bots_option(typed)
    assert (found.label if found else None) == option


async def test_the_ads_words_stay_with_ordering_even_with_party_in_them(session, chat):
    await chat("hi")
    asked = await chat("Hungry Now? Order Food for my party")
    assert asked and "full name" in asked[-1].body


async def test_the_reported_chat_hi_at_the_name_question(session, chat):
    """Hi, the name question; later "hi" and "hello": once the list (to pick
    Party Order), then the welcome - never "did not catch that"."""
    await chat("hi")
    await chat(pick=ORDER)
    row = await session.get(WelcomeMenuChat, TESTER)
    row.menu_sent_at -= timedelta(hours=1)                           # the list went a while ago
    await session.flush()

    again = await chat("hi")
    assert [m.kind for m in again] == ["list"] and again[0].payload["rows"] == OPTIONS
    hello = await chat("hello")
    assert _bodies(hello) == [p.WELCOME_ASK_NAME]
    assert p.NAME_REASK not in _bodies(again + hello)


async def test_in_keyword_mode_hi_at_the_name_question_gets_the_welcome_not_the_list(
        session, chat, monkeypatch):
    """SMO US (keyword mode) is not changed: no list in the middle of ordering,
    only the welcome again instead of "did not catch that"."""
    monkeypatch.setattr(settings, "bot_reply_trigger", rt.KEYWORDS)
    asked = await chat("Hungry Now? Order Food")
    assert "full name" in asked[-1].body
    again = await chat("hi")
    assert _bodies(again) == [p.WELCOME_ASK_NAME]
    assert not any(m.kind == "list" for m in again)


async def test_party_orders_own_buttons_are_never_the_ordering_bots(session, chat):
    """Even for a number without the menu: those buttons come only from Party
    Orders or Sweet & Snacks on india.shero.in."""
    assert await chat(button=("party:start", "Start Party Order"), number=CUSTOMER) == []
    assert await chat("Sam", number=CUSTOMER) == []                  # that bot's chat now
    assert await chat(button=("sns:keep", "Keep it"), number=CUSTOMER) == []
    back = await chat("Order now", number=CUSTOMER)                  # and back
    assert back and "full name" in back[-1].body
    assert (await session.get(WelcomeMenuChat, CUSTOMER)).gallabox_at is None


# --- everyone else: as before ----------------------------------------------------------
async def test_a_customer_without_the_menu_is_answered_as_before(session, chat):
    first = await chat("hi", number=CUSTOMER)
    assert first and "full name" in first[-1].body
    assert not any(m.kind == "list" for m in first)
    assert await chat(PARTY, number=CUSTOMER)                        # still the bot's
    assert (await session.get(WelcomeMenuChat, CUSTOMER)) is None


async def test_the_name_question_answers_what_is_not_a_name(session, chat):
    await chat("Hungry Now. Order Food", number=CUSTOMER)
    assert _bodies(await chat("hello", number=CUSTOMER)) == [p.WELCOME_ASK_NAME]
    assert _bodies(await chat("Menu card and price", number=CUSTOMER)) == [p.NAME_FIRST]
    assert _bodies(await chat("Not interested", number=CUSTOMER)) == [p.NAME_NOT_NOW]
    assert _bodies(await chat("12345", number=CUSTOMER)) == [p.NAME_REASK]
    assert await chat("My neme is Gani", number=CUSTOMER)
    assert (await session.execute(select(Customer.name))).scalar_one() == "Gani"


# --- the name check --------------------------------------------------------------------
@pytest.mark.parametrize("said, kind", [
    ("hi", v.GREETING), ("Hello!", v.GREETING), ("good morning", v.GREETING),
    ("Hii", v.GREETING), ("vanakkam", v.GREETING),
    ("Menu card and price", v.QUESTION), ("Do you deliver to Anna Nagar?", v.QUESTION),
    ("price", v.QUESTION), ("what is the cost", v.QUESTION),
    ("Hello! Can I get more info on this?", v.QUESTION),
    ("Not interested", v.NOT_NOW), ("no thanks", v.NOT_NOW), ("No", v.NOT_NOW),
    ("12345", ""), ("\U0001F642", ""),
])
def test_what_a_message_that_is_not_a_name_is(said, kind):
    assert v.not_a_name(said) == kind


@pytest.mark.parametrize("said, name", [
    ("My neme is gani", "gani"), ("Myself Gani", "Gani"), ("my name is Asha", "Asha"),
    ("Not interested", None), ("Call", None), ("call me", None), ("Shrishail", "Shrishail"),
])
def test_names(said, name):
    assert v.clean_name(said) == name


# --- the Bot replies page ----------------------------------------------------------------
async def test_saving_the_menu_for_listed_numbers(session, monkeypatch):
    from starlette.datastructures import FormData

    from app.admin.routes import bot_replies

    class Form:
        async def form(self):
            return FormData([("enabled", "1"), ("text", "Hi!"), ("sent_by", wm.BOT_SENDS),
                             ("numbers", "917401268091\r\n91 98400 22222 | Mani"),
                             *[pair for b in wm.DST_BUTTONS
                               for pair in (("label", b.label), ("goes_to", b.goes_to))]])

        def url_for(self, name, **_):
            return "/admin/bot-replies"

    class Admin:
        email = "admin@shero.us"

    monkeypatch.setattr(settings, "bot_reply_trigger", rt.ANY)
    await bot_replies.save_welcome_menu(Form(), session=session, current_user=Admin())
    menu = wm.load()
    assert menu.enabled and menu.we_send and menu.numbers == ("917401268091", "919840022222")


def test_the_page_shows_the_numbers_and_the_any_mode_note(india_menu):
    from app.templating import templates

    html = templates.env.get_template("admin/_welcome_menu.html").render(
        url_for=lambda name, **_: f"/{name}", welcome=wm.load(), goes_to=wm.GOES_TO,
        sent_by=wm.SENT_BY, label_limit=wm.OPTION_LIMIT, text_limit=wm.TEXT_LIMIT,
        trigger_mode=rt.ANY)
    assert "data-menu-any-mode" in html and "data-menu-numbers" in html
    assert ">917401268091</textarea>" in html


# --- keywords set on Party Orders India's Settings page (21 Dec 2026) -------------------
@pytest.fixture
def party_india_keywords(monkeypatch):
    """india.shero.in/dst/party/keywords.json, faked: what it lists, and how
    often it was read."""
    from app.services import party_keywords

    reads = []

    async def fetch(address):
        reads.append(address)
        return [rt.Trigger("catering", rt.CONTAINS), rt.Trigger("bday party", rt.EXACT)]

    monkeypatch.setattr(party_keywords, "url", lambda: party_keywords.URL)
    monkeypatch.setattr(party_keywords, "_fetch", fetch)
    return reads


async def test_a_party_orders_india_keyword_is_left_to_it(session, chat, party_india_keywords):
    from app.services import party_keywords

    assert await chat("need catering for 40 on Sunday") == []           # its "contains" keyword
    row = await session.get(WelcomeMenuChat, TESTER)
    assert row.gallabox_flow == party_keywords.LABEL and row.gallabox_at is not None
    # Without the menu (not a listed number) too: nobody gets two replies.
    assert await chat("Bday party", number=CUSTOMER) == []                # its "exact" one
    assert await chat("bday party plans", number="919840022222") != []   # not exact: as before
    # The food bot's own words are still its own.
    assert "full name" in (await chat("Hungry Now? Order Food"))[-1].body
    assert party_india_keywords == [party_keywords.URL]                  # read once, then kept


async def test_party_orders_india_out_of_reach_changes_nothing(session, chat, monkeypatch):
    from app.services import party_keywords

    async def down(address):
        raise RuntimeError("india.shero.in did not answer")

    monkeypatch.setattr(party_keywords, "url", lambda: party_keywords.URL)
    monkeypatch.setattr(party_keywords, "_fetch", down)
    assert [m.kind for m in await chat("hi")] == ["list"]
    assert await chat(pick=PARTY) == []
