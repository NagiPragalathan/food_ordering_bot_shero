"""Set delivery times (FIXED_SLOTS, e.g. Sweets & Snacks in SMO India): a cart
holding a dish from a FIXED_SLOT_CUISINES tab - alone or mixed with others -
is offered only those windows, in the bot and on the order page alike. Every
other cart keeps its usual slots, and with FIXED_SLOTS empty nothing changes
(app/services/slots.py)."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.core import tenants
from app.core.config import settings_for
from app.db.models import DeliverySlot
from app.services import settings_store, slots

IST = ZoneInfo("Asia/Kolkata")
SLACK = timedelta(seconds=5)
KERALA = "kerala-sambar-appam"                       # the set-times tab below
CHETTINAD = "chettinad-sambar-drumstick-sambar"      # an ordinary dish
WINDOWS = {(time(11, 0), time(13, 0)), (time(17, 0), time(19, 0))}


@pytest.fixture(autouse=True)
def _each_test_starts_with_no_cart():
    slots._cooked_to_order.set(False)
    slots._fixed_times.set(False)
    yield
    slots._cooked_to_order.set(False)
    slots._fixed_times.set(False)


@pytest.fixture
async def kitchen(outlet):
    outlet.timezone = "Asia/Kolkata"
    outlet.operating_hours = {day: [["00:00", "00:00"]]
                              for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    return outlet


@pytest.fixture
def kerala_set_times(monkeypatch):
    dst = settings_for(tenants.DST)
    monkeypatch.setattr(dst, "fixed_slot_cuisines", "Kerala")
    monkeypatch.setattr(dst, "fixed_slots", "17:00-19:00, 11:00-13:00")


def local_window(option) -> tuple[time, time]:
    return option.starts_at.astimezone(IST).time(), option.ends_at.astimezone(IST).time()


# --- the setting ---------------------------------------------------------------
def test_windows_are_read_in_order_and_once():
    assert slots.parse_windows(" 17:00-19:00 ,11:00 - 13:00, 17:00-19:00,, ") == [
        (time(11, 0), time(13, 0)), (time(17, 0), time(19, 0))]
    assert slots.parse_windows("9:30–10:30") == [(time(9, 30), time(10, 30))]
    assert slots.parse_windows("") == [] and slots.parse_windows(None) == []


@pytest.mark.parametrize("value, says", [
    ("11-13", "is not a delivery time"),
    ("11:00 to 13:00", "is not a delivery time"),
    ("25:00-26:00", "is not a delivery time"),
    ("11:60-13:00", "is not a delivery time"),
    ("13:00-11:00", "ends before it starts"),
    ("22:00-00:00", "ends before it starts"),
    ("11:00-13:00, lunch", '"lunch" is not a delivery time'),
])
def test_the_settings_page_refuses_a_bad_time_with_a_clear_message(value, says):
    with pytest.raises(settings_store.SettingValueError) as caught:
        settings_store.check_value("FIXED_SLOTS", value)
    assert says in str(caught.value) and "11:00-13:00" in str(caught.value)


def test_the_settings_page_takes_good_times_and_empty():
    settings_store.check_value("FIXED_SLOTS", "11:00-13:00, 17:00-19:00")
    settings_store.check_value("FIXED_SLOTS", "")


async def test_saving_a_bad_time_is_refused_before_anything_is_stored(session):
    with tenants.use(tenants.DST), pytest.raises(settings_store.SettingValueError):
        await settings_store.save_many(session, {"FIXED_SLOTS": "noon-2pm"})
    with tenants.use(tenants.DST):
        assert settings_for(tenants.DST).fixed_slots == ""


def test_a_bad_value_set_by_hand_counts_as_none(monkeypatch):
    monkeypatch.setattr(settings_for(tenants.DST), "fixed_slots", "noon")
    with tenants.use(tenants.DST):
        assert slots.fixed_windows() == []


def test_the_settings_page_offers_it_to_smo_india_only():
    def fields():
        return {key: label for group in settings_store.setting_groups().values()
                for key, label, _ in group}

    assert "FIXED_SLOTS" not in fields()                        # Shero US
    with tenants.use(tenants.DST):
        shown = fields()
        assert "FIXED_SLOT_CUISINES" in shown and "FIXED_SLOTS" in shown
        assert "11:00-13:00, 17:00-19:00" in shown["FIXED_SLOTS"]
        # Sweets & Snacks is the tab out of the box.
        assert slots.fixed_time_tabs() == {"sweets-snacks"}


# --- which slots are offered ------------------------------------------------------
async def test_a_set_times_cart_is_offered_only_the_set_times(session, kitchen, menu, kerala_set_times):
    with tenants.use(tenants.DST):
        # Mixed with an ordinary dish: only the set times, for the whole cart.
        for cart in ([KERALA], [CHETTINAD, KERALA]):
            await slots.for_cart(session, cart)
            assert slots.fixed_times() and not slots.instant()
            options = await slots.list_available_slots(session, kitchen, days_ahead=2, limit=50)
            assert len(options) >= 4
            assert {local_window(o) for o in options} == WINDOWS
            soonest = datetime.now(timezone.utc) + slots.lead_time() - SLACK
            assert all(o.starts_at >= soonest and not o.now for o in options)
            assert await slots.now_slot(session, kitchen) is None


async def test_the_set_times_keep_the_usual_lead_time(
        session, kitchen, menu, kerala_set_times, monkeypatch):
    """A set time already past, or inside the lead time, is not offered: here
    today's window starts 20 minutes from now (lead time 45 minutes)."""
    start = (datetime.now(IST) + timedelta(minutes=20)).replace(second=0, microsecond=0)
    end = start + timedelta(hours=1)
    if end.date() != start.date():
        pytest.skip("too close to midnight to place a window today")
    monkeypatch.setattr(settings_for(tenants.DST), "fixed_slots", f"{start:%H:%M}-{end:%H:%M}")
    with tenants.use(tenants.DST):
        assert slots.lead_time() == timedelta(minutes=45)
        await slots.for_cart(session, [KERALA])
        options = await slots.list_available_slots(session, kitchen, days_ahead=2, limit=50)
        days = [o.starts_at.astimezone(IST).date() for o in options]
        assert start.date() not in days
        assert start.date() + timedelta(days=1) in days


async def test_no_set_time_on_a_day_the_kitchen_is_closed(session, kitchen, menu, kerala_set_times):
    closed = datetime.now(IST).date() + timedelta(days=1)
    hours = dict(kitchen.operating_hours)
    hours.pop(slots.WEEKDAY_KEYS[closed.weekday()])
    kitchen.operating_hours = hours
    with tenants.use(tenants.DST):
        await slots.for_cart(session, [KERALA])
        options = await slots.list_available_slots(session, kitchen, days_ahead=3, limit=50)
        assert options
        assert closed not in {o.starts_at.astimezone(IST).date() for o in options}


async def test_every_other_cart_keeps_its_usual_slots(session, kitchen, menu, kerala_set_times):
    with tenants.use(tenants.DST):
        # The set times are made first, as a Sweets & Snacks order would.
        await slots.for_cart(session, [KERALA])
        assert await slots.list_available_slots(session, kitchen, days_ahead=2, limit=50)

        await slots.for_cart(session, [CHETTINAD])
        assert not slots.fixed_times() and slots.instant()
        options = await slots.list_available_slots(session, kitchen, days_ahead=2, limit=300)
        assert options[0].now
        # Hour-long windows only: no two-hour set time slips in...
        assert all(o.ends_at - o.starts_at == timedelta(hours=1) for o in options)
        # ...and the usual 11:00-12:00 is still made where 11:00-13:00 starts.
        assert (time(11, 0), time(12, 0)) in {local_window(o) for o in options}
        now_window = await slots.now_slot(session, kitchen)
        assert now_window is not None
        assert now_window.ends_at - now_window.starts_at == timedelta(hours=1)


async def test_nothing_changes_while_fixed_slots_is_empty(session, kitchen, menu, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.DST), "fixed_slot_cuisines", "Kerala")
    with tenants.use(tenants.DST):
        await slots.for_cart(session, [KERALA])
        assert not slots.fixed_times() and slots.instant()
        options = await slots.list_available_slots(session, kitchen, days_ahead=1)
        assert options and options[0].now


# --- booking: the page and the order check again -------------------------------
async def test_a_slot_must_suit_the_cart_being_bought(session, kitchen, menu, kerala_set_times):
    """A page (or chat list) shown before the cart changed: the order page's
    pricing/confirm and the order itself refuse a slot the cart may not have."""
    from app.api.routes import order_web

    with tenants.use(tenants.DST):
        await slots.for_cart(session, [KERALA])
        set_time = (await slots.list_available_slots(session, kitchen, days_ahead=2, limit=50))[-1]
        await slots.for_cart(session, [CHETTINAD])
        usual = (await slots.list_available_slots(session, kitchen, days_ahead=2, limit=300))[-1]

        # An ordinary cart may not book a set-times-only window...
        assert await order_web._kitchen_slot(session, kitchen, set_time.slot_id) is None
        assert (await order_web._kitchen_slot(session, kitchen, usual.slot_id)).id is not None

        # ...and a set-times cart only a set time, never "Now".
        await slots.for_cart(session, [KERALA, CHETTINAD])
        assert await order_web._kitchen_slot(session, kitchen, usual.slot_id) is None
        assert await order_web._kitchen_slot(session, kitchen, usual.slot_id, now=True) is None
        assert order_web._wants_now({"now": True}) is False
        picked = await order_web._kitchen_slot(session, kitchen, set_time.slot_id)
        assert picked is not None and str(picked.id) == set_time.slot_id
        slot = await session.get(DeliverySlot, picked.id)
        assert await slots.fits_cart(session, kitchen, slot)


async def test_the_bot_offers_the_set_times(session, kitchen, menu, kerala_set_times):
    """The chat's slot list comes from the same call: for_cart, then
    list_available_slots (handlers/delivery.show_slots)."""
    import inspect

    from app.services.conversation.handlers import delivery

    source = inspect.getsource(delivery.show_slots)
    assert source.index("for_cart(") < source.index("list_available_slots(")
    with tenants.use(tenants.DST):
        await slots.for_cart(session, [KERALA])
        options = await slots.list_available_slots(session, kitchen, limit=delivery.MAX_SLOT_ROWS)
        assert options and {local_window(o) for o in options} <= WINDOWS
