"""Menu tabs cooked to order (PREORDER_CUISINES, e.g. "Sweets & Snacks"): where
orders are taken for now (DST India), a cart holding one of their dishes keeps
the day's notice (SLOT_MIN_LEAD_HOURS) and is never offered "Now". Every other
cart, and Shero US, stay exactly as they were (app/services/slots.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.core import tenants
from app.core.config import settings_for
from app.services import settings_store, slots

SLACK = timedelta(seconds=5)
KERALA = "kerala-sambar-appam"                       # the tab cooked to order below
CHETTINAD = "chettinad-sambar-drumstick-sambar"


@pytest.fixture(autouse=True)
def _each_test_starts_with_no_cart():
    slots._cooked_to_order.set(False)
    yield
    slots._cooked_to_order.set(False)


@pytest.fixture
async def kitchen(outlet):
    outlet.timezone = "Asia/Kolkata"
    outlet.operating_hours = {day: [["00:00", "00:00"]]
                              for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    return outlet


@pytest.fixture
def kerala_cooked_to_order(monkeypatch):
    monkeypatch.setattr(settings_for(tenants.DST), "preorder_cuisines", "Kerala")


def test_tab_names_and_slugs_both_work(monkeypatch):
    monkeypatch.setattr(settings_for(tenants.DST), "preorder_cuisines", " Sweets & Snacks , kerala,, ")
    with tenants.use(tenants.DST):
        assert slots.preorder_tabs() == {"sweets-snacks", "kerala"}
    assert slots.preorder_tabs() == set()            # Shero US names none


async def test_a_cooked_to_order_dish_puts_the_order_on_a_days_notice(
        session, kitchen, menu, kerala_cooked_to_order):
    with tenants.use(tenants.DST):
        # Mixed with an ordinary dish: the whole order waits.
        assert await slots.for_cart(session, [CHETTINAD, KERALA]) is True
        assert not slots.instant() and slots.lead_time() == timedelta(hours=24)
        options = await slots.list_available_slots(session, kitchen, days_ahead=2, limit=50)
        assert options
        soonest = datetime.now(timezone.utc) + timedelta(hours=24) - SLACK
        assert all(o.starts_at >= soonest and not o.now for o in options)
        assert await slots.now_slot(session, kitchen) is None
        now = datetime.now(timezone.utc)
        assert not slots.is_bookable(now - timedelta(minutes=10), now + timedelta(minutes=50), now)
        assert not slots.is_bookable(now + timedelta(hours=5), now + timedelta(hours=6), now)
        assert slots.is_bookable(now + timedelta(hours=25), now + timedelta(hours=26), now)


async def test_every_other_cart_still_orders_for_now(session, kitchen, menu, kerala_cooked_to_order):
    with tenants.use(tenants.DST):
        assert await slots.for_cart(session, [CHETTINAD]) is False
        options = await slots.list_available_slots(session, kitchen, days_ahead=1)
        assert slots.instant() and options and options[0].now
        # Taking the dish back out of the cart brings "Now" back.
        assert await slots.for_cart(session, [KERALA]) is True
        assert await slots.for_cart(session, [CHETTINAD]) is False and slots.instant()
        assert await slots.for_cart(session, []) is False


async def test_nothing_changes_until_a_tab_is_named_or_for_shero_us(
        session, kitchen, menu, monkeypatch):
    with tenants.use(tenants.DST):
        assert await slots.for_cart(session, [KERALA]) is False and slots.instant()
    # Shero US takes no orders for now: its own day's notice, untouched.
    monkeypatch.setattr(settings_for(tenants.US), "preorder_cuisines", "Kerala")
    assert await slots.for_cart(session, [KERALA]) is False
    assert slots.lead_time() == timedelta(hours=24)


async def test_the_page_cannot_book_now_for_a_cooked_to_order_cart(
        session, kitchen, menu, kerala_cooked_to_order):
    """A page left open, or a hand-made request, asking for "Now" or a window
    inside the notice is refused at pricing and at ordering."""
    from app.api.routes import order_web

    with tenants.use(tenants.DST):
        window = await slots.now_slot(session, kitchen)
        assert window is not None
        await slots.for_cart(session, [KERALA])
        assert order_web._wants_now({"now": True}) is False
        assert await order_web._kitchen_slot(session, kitchen, str(window.id), now=True) is None
        assert order_web._slot_gone({"now": True}) == order_web.SLOT_GONE


def test_the_settings_page_offers_it_where_orders_are_for_now(monkeypatch):
    def keys():
        return {key for fields in settings_store.setting_groups().values() for key, _, _ in fields}

    assert "PREORDER_CUISINES" not in keys()                      # Shero US
    with tenants.use(tenants.DST):
        assert "PREORDER_CUISINES" in keys() and "SLOT_MIN_LEAD_HOURS" not in keys()
        # Its hours appear once a tab is named, as they now apply here too.
        monkeypatch.setattr(settings_for(tenants.DST), "preorder_cuisines", "Sweets & Snacks")
        assert {"PREORDER_CUISINES", "SLOT_MIN_LEAD_HOURS", "INSTANT_LEAD_MINUTES"} <= keys()
