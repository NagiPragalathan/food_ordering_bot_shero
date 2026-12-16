"""What the Shero POS sets up shows on SMO India's dashboard, and our own
switches keep working beside it (16 Dec 2026, owner: "if they turn it on or
off it should reflect in our dashboard ... even if I turn it on and off it
should update properly").

    - the Shero POS page counts each store's dishes (it printed a Python
      method), shows the store's state there and here, and links each store
    - a store's own page: every dish in or out of stock as the POS last said,
      its hours, GST and packaging, and what it sent
    - kitchens following the POS take its hours too; switched off, their own
      hours stand again and the times made under the POS's are not offered
    - the Kitchens page shows each POS kitchen's store, hours and stock
    - in POS mode our own Pause stops a kitchen as well
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.admin import router as admin_router
from app.admin.deps import require_admin
from app.core import tenants
from app.core.config import settings_for
from app.db.models import AdminUser
from app.db.models.pos import PosStore
from app.db.session import get_session
from app.pos import live
from app.services import kitchen as kitchen_service
from app.services import menu as menu_service
from app.services import slots
from tests.pos.test_pos_channel import BASE, MENU, pos  # noqa: F401  (the pos fixture)
from tests.pos.test_pos_sync import DRUMSTICK, NEAR, TOMATO, _store

DST = settings_for(tenants.DST)
WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@pytest.fixture
def admin(session):
    app = FastAPI()
    app.include_router(admin_router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def follow(monkeypatch):
    """Kitchens open and close with the POS (Settings page switch on)."""
    monkeypatch.setattr(DST, "pos_kitchen_sync", "on")
    monkeypatch.setattr(DST, "pos_sync", "")


@pytest.fixture
def not_following(monkeypatch):
    monkeypatch.setattr(DST, "pos_kitchen_sync", "")
    monkeypatch.setattr(DST, "pos_sync", "")


async def _the_store(session) -> PosStore:
    return (await session.execute(select(PosStore))).scalar_one()


# --- the Shero POS page -----------------------------------------------------------------------
async def test_the_pos_page_counts_each_stores_dishes(admin, pos, session, outlet, not_following):
    assert pos.post(f"{BASE}/menu", json=MENU).status_code == 200
    page = admin.get("/dst/admin/pos")
    assert page.status_code == 200
    assert "built-in method" not in page.text
    store = await _the_store(session)
    row = page.text.split(f'data-pos-store="{store.store_code}"', 1)[1].split("</tr>", 1)[0]
    # 2 of its 3 dishes are sold (the biryani needs an add-on), both in stock.
    assert f"/dst/admin/pos/stores/{store.id}" in row
    assert "taking orders" in row and "of 3" in row and "(0 out)" in row


async def test_a_store_without_its_menu_says_its_dish_toggles_could_not_be_applied(
        admin, pos, session, outlet, not_following):
    pos.post(f"{BASE}/store-status", json={"restId": "EDISON", "orderingEnabled": True})
    pos.post(f"{BASE}/item-status", json={"restId": "EDISON", "items": ["ITM9"], "addOns": [],
                                          "inStock": False})
    store = await _the_store(session)
    assert "1 dish toggle could not be applied" in admin.get("/dst/admin/pos").text
    page = admin.get(f"/dst/admin/pos/stores/{store.id}").text
    assert "data-pos-no-menu" in page and "press <b>Sync</b> for store EDISON" in page
    assert "It has switched 1 dish on or off" in page


# --- one store's page -------------------------------------------------------------------------
async def test_a_stores_page_shows_every_dish_as_the_pos_last_said(admin, pos, session, outlet,
                                                                    not_following):
    assert pos.post(f"{BASE}/menu", json=MENU).status_code == 200
    store = await _the_store(session)
    url = f"/dst/admin/pos/stores/{store.id}"

    def stock_of(page: str, name: str) -> str:
        row = page.split(f'data-dish="{name.lower()}', 1)[1].split("</tr>", 1)[0]
        return row.split('data-stock="', 1)[1].split('"', 1)[0]

    page = admin.get(url)
    assert page.status_code == 200
    assert "Drumstick Sambar" in page.text and "Chicken Dum Biryani" in page.text
    assert stock_of(page.text, "Drumstick Sambar") == "in"
    assert stock_of(page.text, "Chicken Dum Biryani") == "out"
    assert "Sambar" in page.text and "GST 5%" in page.text and "Packaging Charge" in page.text

    # The POS switches the sambar off: the page says so straight away.
    answer = pos.post(f"{BASE}/item-status", json={
        "restId": "EDISON", "items": ["CHETTINAD-SAMBAR-DRUMSTICK-SAMBAR"], "addOns": [],
        "inStock": False})
    assert answer.status_code == 200
    page = admin.get(url).text
    assert stock_of(page, "Drumstick Sambar") == "out"
    assert "1 dish out of stock" in page                       # the call, in its log

    only_out = admin.get(url + "?show=out").text
    assert "Drumstick Sambar" in only_out and "Extra Raita" not in only_out
    only_in = admin.get(url + "?show=in").text
    assert "Drumstick Sambar" not in only_in


async def test_a_store_closed_on_the_pos_shows_closed_there_and_paused_here(
        admin, pos, session, outlet, follow):
    pos.post(f"{BASE}/menu", json=MENU)
    pos.post(f"{BASE}/store-status", json={"restId": "EDISON", "orderingEnabled": False})
    store = await _the_store(session)
    page = admin.get(f"/dst/admin/pos/stores/{store.id}").text
    state = page.split("data-pos-store-state", 1)[1].split("data-pos-hours", 1)[0]
    assert "Closed" in state and "Paused" in state and "Follows the POS" in state
    assert "opened" not in page and "closed, kitchen switched off" in page


async def test_the_store_page_is_smo_india_only(admin, pos, session, outlet):
    pos.post(f"{BASE}/menu", json=MENU)
    store = await _the_store(session)
    assert admin.get(f"/admin/pos/stores/{store.id}").status_code in (302, 303, 307)


# --- the POS's hours --------------------------------------------------------------------------
async def _with_pos_hours(session, outlet, menu) -> None:
    """The kitchen (own hours 11:00-21:00) as a POS store open 12:30-14:30."""
    await _store(session, outlet, menu, hours={day: [["12:30", "14:30"]] for day in WEEK})


async def _start_minutes(session, outlet) -> set[int]:
    with tenants.use(tenants.DST):
        options = await slots.list_available_slots(session, outlet, days_ahead=3, limit=100)
    tz = slots.outlet_tz(outlet)
    assert options
    return {o.starts_at.astimezone(tz).minute for o in options}


async def test_a_kitchen_following_the_pos_takes_its_hours(session, outlet, menu, follow):
    await _with_pos_hours(session, outlet, menu)
    assert await _start_minutes(session, outlet) == {30}


async def test_switched_off_its_own_hours_stand_again(session, outlet, menu, follow, monkeypatch):
    await _with_pos_hours(session, outlet, menu)
    assert await _start_minutes(session, outlet) == {30}          # slots made under the POS's
    monkeypatch.setattr(DST, "pos_kitchen_sync", "")
    with tenants.use(tenants.DST):
        assert await live.hours_for(session, outlet) == outlet.operating_hours
    # Its own windows again, and none of those made under the POS's hours.
    assert await _start_minutes(session, outlet) == {0}


async def test_other_kitchens_keep_their_own_hours(session, outlet, follow):
    with tenants.use(tenants.DST):
        assert await live.hours_for(session, outlet) is None       # the POS never named it
    assert await live.hours_for(session, outlet) is None           # Shero US


# --- the Kitchens page ------------------------------------------------------------------------
async def test_the_kitchens_page_shows_the_pos_store_its_hours_and_stock(admin, session, outlet,
                                                                          menu, follow):
    await _with_pos_hours(session, outlet, menu)
    store = await _the_store(session)
    page = admin.get("/dst/admin/kitchens").text
    assert f"/dst/admin/pos/stores/{store.id}" in page and "POS EDISON" in page
    assert "(POS hours)" in page
    stock = page.split("data-pos-stock", 1)[1].split("</a>", 1)[0]
    assert "2</b> of 3 dishes in stock" in stock

    store.ordering_enabled = False                                # closed on the POS
    outlet.is_active = True                                       # but resumed here by hand
    await session.flush()
    card = admin.get("/dst/admin/kitchens").text
    assert "Closed on the POS" in card


async def test_not_following_the_kitchens_page_shows_our_own_hours(admin, session, outlet, menu,
                                                                   not_following):
    await _with_pos_hours(session, outlet, menu)
    page = admin.get("/dst/admin/kitchens").text
    assert "(POS hours)" not in page and "POS EDISON" in page


# --- POS mode: our own Pause works too --------------------------------------------------------
async def test_in_pos_mode_a_paused_kitchen_takes_no_orders(session, outlet, menu, monkeypatch):
    monkeypatch.setattr(DST, "pos_sync", "on")
    await _store(session, outlet, menu)
    with tenants.use(tenants.DST):
        assert (await kitchen_service.check_service(session, NEAR, dishes=[DRUMSTICK])).is_serviceable
        assert DRUMSTICK in await menu_service.get_by_retailer_ids(session, [DRUMSTICK])

        outlet.is_active = False                                  # Pause on the Kitchens page
        await session.flush()
        check = await kitchen_service.check_service(session, NEAR, dishes=[DRUMSTICK, TOMATO])
        assert not check.is_serviceable and "not taking orders" in check.reason
        assert await menu_service.get_by_retailer_ids(session, [DRUMSTICK]) == {}

        outlet.is_active = True                                   # Resume
        await session.flush()
        assert (await kitchen_service.check_service(session, NEAR, dishes=[DRUMSTICK])).is_serviceable


async def test_the_settings_card_counts_only_stores_not_paused_here(session, outlet, menu, monkeypatch):
    from app.admin.routes.settings import pos_card

    monkeypatch.setattr(DST, "pos_sync", "on")
    await _store(session, outlet, menu)
    with tenants.use(tenants.DST):
        assert (await pos_card(session))["open"] == 1
        outlet.is_active = False
        await session.flush()
        assert (await pos_card(session))["open"] == 0



async def test_the_kitchen_form_says_when_the_pos_hours_are_in_use(admin, session, outlet, menu,
                                                                  follow, monkeypatch):
    await _with_pos_hours(session, outlet, menu)
    note = admin.get(f"/dst/admin/kitchens/{outlet.id}").text
    assert "data-pos-hours-note" in note and "its delivery times use the POS" in note
    monkeypatch.setattr(DST, "pos_kitchen_sync", "")
    assert "It uses the hours below" in admin.get(f"/dst/admin/kitchens/{outlet.id}").text
    assert "data-pos-hours-note" not in admin.get(f"/admin/kitchens/{outlet.id}").text   # Shero US
