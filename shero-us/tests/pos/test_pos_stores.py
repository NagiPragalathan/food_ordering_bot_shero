"""A POS store code names one of our kitchens by its Shero id ("1A" is
"... SKID-IND-1 A"), and kitchens can open and close with their POS store
(app/pos/stores.py, the Settings page's switch)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.admin import router as admin_router
from app.admin.deps import require_admin
from app.core import tenants
from app.core.config import settings_for
from app.db.models import AdminUser, Order, OrderStage, Outlet
from app.db.models.pos import PosCall, PosStore
from app.db.session import get_session
from app.pos import stores
from tests.pos.test_pos_channel import BASE, MENU, menu, pos  # noqa: F401  (the pos fixture)

DST = settings_for(tenants.DST)


async def _kitchen(session, name: str, code: str) -> Outlet:
    kitchen = Outlet(name=name, code=code, address_line1="1 Anna Salai", city="Chennai",
                     state="TN", postal_code="600002", country="IN", latitude=13.06,
                     longitude=80.25, timezone="Asia/Kolkata", is_active=True)
    session.add(kitchen)
    await session.flush()
    return kitchen


@pytest.fixture
async def kitchens(session):
    """Three SMO India kitchens whose Shero ids start alike: 1A, 11A and 1E."""
    return {
        "1A": await _kitchen(session, "Shero Home Food-Chettinad SKID-IND-1 A",
                             "SHERO-HOME-FOOD-CHETTINAD-SKID-I"),
        "11A": await _kitchen(session, "Shero Home Food-Chettinad SKID-IND-11 A",
                              "SHERO-HOME-FOOD-CHETTINAD-SKID-2"),
        "1E": await _kitchen(session, "Shero Home Food-Chettinad SKID-IND-1 E",
                             "SHERO-HOME-FOOD-CHETTINAD-SKID-3"),
    }


@pytest.fixture
def follow(monkeypatch):
    """Kitchens open and close with the POS (Settings page switch on)."""
    monkeypatch.setattr(DST, "pos_kitchen_sync", "on")


def toggle(pos, code: str, open_: bool):
    return pos.post(f"{BASE}/store-status", json={"restId": code, "orderingEnabled": open_})


async def _store_of(session, kitchen: Outlet) -> PosStore:
    return (await session.execute(select(PosStore).where(
        PosStore.outlet_id == kitchen.id))).scalar_one()


# --- the store code ---------------------------------------------------------------------------
def test_a_shero_id_is_read_from_the_name_and_from_any_spelling():
    assert stores.shero_id("Shero Home Food-Chettinad SKID-IND-1 A") == "1A"
    assert stores.shero_id("Shero Home Food-Chettinad SKID-IND-470 A") == "470A"
    assert stores.shero_id("Shero Edison") == ""
    for spelling in ("1A", "1a", "1 A", " 1A ", "SKID-IND-1 A", "SKID-IND-1A", "skid-ind-01 a"):
        assert stores.short_code(spelling) == "1A", spelling
    for not_an_id in ("", "EDISON", "SHERO001", "A1", "1AB", "SHERO-HOME-FOOD-CHETTINAD-SKID-I"):
        assert stores.short_code(not_an_id) == "", not_an_id


async def test_the_pos_store_1a_is_the_kitchen_skid_ind_1_a(pos, session, kitchens):
    answer = toggle(pos, "1A", False)
    assert answer.status_code == 200
    assert answer.json() == {"success": True, "message": "Store status updated"}
    store = await _store_of(session, kitchens["1A"])
    assert store.store_code == "1A" and store.ordering_enabled is False
    # 11A and 1E are other kitchens, not 1A's.
    assert toggle(pos, "11A", True).status_code == 200
    assert (await _store_of(session, kitchens["11A"])).ordering_enabled is True
    assert (await session.execute(select(PosStore).where(
        PosStore.outlet_id == kitchens["1E"].id))).scalar_one_or_none() is None


async def test_our_kitchen_code_still_works_and_an_unknown_id_is_404(pos, session, kitchens):
    assert toggle(pos, "SHERO-HOME-FOOD-CHETTINAD-SKID-3", True).status_code == 200
    assert (await _store_of(session, kitchens["1E"])).ordering_enabled is True
    unknown = toggle(pos, "999Z", True)
    assert unknown.status_code == 404
    assert unknown.json() == {"success": False, "message": "Unknown store: 999Z"}


async def test_a_menu_push_for_1a_is_saved_for_that_kitchen(pos, session, kitchens):
    answer = pos.post(f"{BASE}/menu", json=menu(restaurant={**MENU["restaurant"], "id": "1A"}))
    assert answer.status_code == 200 and answer.json()["message"] == "Menu updated"
    store = await _store_of(session, kitchens["1A"])
    assert store.menu_pushed_at is not None and store.store_code == "1A"


async def test_an_order_status_may_name_the_store_by_its_shero_id(pos, session, customer, kitchens):
    order = Order(order_number="DST-261210-A1A1A", customer_id=customer.id,
                  outlet_id=kitchens["1A"].id, items=[], dish_total=Decimal("500"),
                  total=Decimal("531.50"), currency="INR", payment_status="paid",
                  stage=OrderStage.SENT_TO_KITCHEN, paid_at=datetime.now(timezone.utc))
    session.add(order)
    await session.flush()
    body = {"orderId": order.order_number, "status": "RESTAURANT_ACCEPTED"}
    assert pos.post(f"{BASE}/order-status", json={**body, "restId": "1A"}).status_code == 200
    other = pos.post(f"{BASE}/order-status", json={**body, "restId": "11A"})
    assert other.status_code == 404
    assert other.json()["message"] == "Order DST-261210-A1A1A is not an order of store 11A"


# --- kitchens that follow the POS -------------------------------------------------------------
async def test_off_a_store_toggle_leaves_the_kitchen_alone(pos, session, kitchens):
    assert not DST.pos_kitchen_sync_on
    toggle(pos, "1A", False)
    await session.refresh(kitchens["1A"])
    assert kitchens["1A"].is_active is True


async def test_on_the_kitchen_is_switched_off_and_on_with_its_store(pos, session, kitchens, follow):
    assert toggle(pos, "1A", False).json() == {"success": True, "message": "Store status updated"}
    await session.refresh(kitchens["1A"])
    assert kitchens["1A"].is_active is False
    assert kitchens["11A"].is_active is True and kitchens["1E"].is_active is True

    toggle(pos, "1A", False)          # again: nothing more to do
    toggle(pos, "1A", True)
    await session.refresh(kitchens["1A"])
    assert kitchens["1A"].is_active is True
    said = [c.details.get("kitchen") for c in
            (await session.execute(select(PosCall).order_by(PosCall.at))).scalars()]
    assert said == ["kitchen switched off", "kitchen already off", "kitchen switched on"]


# --- the Settings page's switch ---------------------------------------------------------------
@pytest.fixture
def admin(session):
    app = FastAPI()
    app.include_router(admin_router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


async def test_switching_on_applies_what_the_pos_already_sent(admin, pos, session, kitchens,
                                                              monkeypatch):
    monkeypatch.setattr(DST, "pos_kitchen_sync", "")
    toggle(pos, "1A", False)                         # recorded while off
    toggle(pos, "11A", True)
    page = " ".join(admin.get("/dst/admin/settings").text.split())
    assert "data-pos-kitchen-sync" in page and "Follow the POS" in page
    assert "2 stores sent open or closed &middot; 1 closed" in page

    answer = admin.post("/dst/admin/settings/pos/kitchens", data={"on": "1"})
    assert answer.status_code == 303 and DST.pos_kitchen_sync_on
    await session.refresh(kitchens["1A"])
    assert kitchens["1A"].is_active is False and kitchens["11A"].is_active is True
    assert "Stop following the POS" in admin.get("/dst/admin/settings").text

    admin.post("/dst/admin/settings/pos/kitchens", data={"on": "0"})
    assert not DST.pos_kitchen_sync_on
    await session.refresh(kitchens["1A"])
    assert kitchens["1A"].is_active is False         # switching off undoes nothing


async def test_the_switch_is_smo_india_only(admin):
    assert "data-pos-kitchen-sync" not in admin.get("/admin/settings").text
    answer = admin.post("/admin/settings/pos/kitchens", data={"on": "1"})
    assert answer.status_code == 303
    assert not settings_for(tenants.DEFAULT).pos_kitchen_sync_on


# --- POS kitchens only (Kitchens page switch) -------------------------------------------------
@pytest.fixture
def pos_only(monkeypatch):
    """SMO India takes orders only through the kitchens the POS has sent."""
    monkeypatch.setattr(DST, "pos_kitchens_only", "on")


async def _taking(session) -> list:
    from app.services import kitchen as kitchen_service
    with tenants.use(tenants.DST):
        return [k.id for k in await kitchen_service.taking_kitchens(session)]


async def test_off_every_active_kitchen_takes_orders(pos, session, kitchens):
    toggle(pos, "1A", True)
    toggle(pos, "11A", False)              # recorded; the kitchen itself stays on (sync off)
    assert set(await _taking(session)) == {k.id for k in kitchens.values()}


async def test_on_only_the_kitchens_the_pos_sent_and_did_not_close(pos, session, kitchens, pos_only):
    toggle(pos, "1A", True)
    toggle(pos, "11A", False)
    assert await _taking(session) == [kitchens["1A"].id]      # 1E: never sent; 11A: closed


async def test_on_a_kitchen_the_pos_never_sent_is_not_used(pos, session, customer, kitchens, pos_only):
    from app.services import kitchen as kitchen_service
    toggle(pos, "1A", True)
    customer.preferred_outlet_id = kitchens["1E"].id
    with tenants.use(tenants.DST):
        assert (await kitchen_service.kitchen_for(session, customer)).id == kitchens["1A"].id
        assert (await kitchen_service.get_kitchen(session)).id == kitchens["1A"].id


async def test_on_with_nothing_from_the_pos_no_kitchen_takes_orders(session, kitchens, pos_only):
    from app.services import kitchen as kitchen_service
    assert await _taking(session) == []
    with tenants.use(tenants.DST):
        check = await kitchen_service.check_service(session, None, postal_code="600037")
    assert not check.is_serviceable
    assert check.reason == "Our kitchens are not taking orders right now. Please try again a little later."


async def test_the_kitchens_page_switch_lists_only_the_pos_kitchens(admin, pos, session, kitchens,
                                                                    monkeypatch):
    monkeypatch.setattr(DST, "pos_kitchens_only", "")
    toggle(pos, "1A", True)
    page = " ".join(admin.get("/dst/admin/kitchens").text.split())
    assert "data-pos-kitchens" in page and "Use POS kitchens only" in page
    assert "SKID-IND-11 A" in page and "SKID-IND-1 E" in page
    assert "The Shero POS has sent <b>1</b> of them" in page
    assert "data-pos-kitchens" not in admin.get("/admin/kitchens").text      # SMO US: none

    answer = admin.post("/dst/admin/kitchens/pos-only", data={"on": "1"})
    assert answer.status_code == 303 and DST.pos_kitchens_only_on
    page = " ".join(admin.get("/dst/admin/kitchens").text.split())
    assert "SKID-IND-1 A" in page and "Show all kitchens" in page
    assert "SKID-IND-11 A" not in page and "SKID-IND-1 E" not in page
    assert "<b>1</b> of 3 kitchens" in page

    admin.post("/dst/admin/kitchens/pos-only", data={"on": "0"})
    assert not DST.pos_kitchens_only_on
    assert "SKID-IND-11 A" in admin.get("/dst/admin/kitchens").text


async def test_the_pos_only_switch_is_smo_india_only(admin):
    assert admin.post("/admin/kitchens/pos-only", data={"on": "1"}).status_code == 303
    assert not settings_for(tenants.DEFAULT).pos_kitchens_only_on
