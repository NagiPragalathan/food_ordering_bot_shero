"""SMO India's welcome is its own (the owner's words, 21 Dec 2026); SMO US
keeps its welcome."""

from app.core import tenants
from app.services.conversation import prompts as p


def test_smo_us_keeps_its_welcome():
    assert p.welcome_ask_name() == p.WELCOME_ASK_NAME
    assert "Authentic home-style meals, delivered." in p.welcome_ask_name()


def test_smo_india_says_the_owners_words():
    with tenants.use(tenants.DST):
        assert p.welcome_ask_name() == (
            "Welcome to Shero Home Food! \U0001F957\n\n"
            "Delicious homemade food, prepared with love and care. \u2764\ufe0f\n\n"
            "To get started, what is your full name?")
    assert p.welcome_ask_name() == p.WELCOME_ASK_NAME     # back to SMO US after
