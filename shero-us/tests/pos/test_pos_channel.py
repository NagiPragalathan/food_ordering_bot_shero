"""The Shero POS channel (app/pos/): SMO India's five endpoints for the POS,
checked and recorded as agreed, without touching live ordering."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.admin import router as admin_router
from app.admin.deps import require_admin
from app.core import tenants
from app.db.models import AdminUser, MenuItem, Order, OrderStage, Outlet
from app.db.models.pos import PosCall, PosStore, PosStoreItem
from app.db.session import get_session
from app.pos import keys, web

BASE = "/dst/pos/api/v1"

MENU = {
    "restaurant": {"id": "edison", "minPrepTime": 25, "timings": "store_hours",
                   "cuisine": "Chettinad"},
    "categories": [{"id": "12", "name": "Sambar", "sortOrder": 1, "items": []},
                   {"id": "13", "name": "Extras", "sortOrder": 2, "items": []}],
    "items": [
        {"id": "CHETTINAD-SAMBAR-DRUMSTICK-SAMBAR", "name": "Drumstick Sambar", "price": 120.0,
         "inStock": True, "foodType": "veg", "categoryId": "12", "addOnGroupIds": [],
         "billComponents": {"charges": ["packaging_charge"], "taxIds": ["gst_5"]},
         "fulfillmentModes": ["delivery"], "sortOrder": 1},
        {"id": "ITM1002", "name": "Chicken Dum Biryani", "price": 249, "inStock": False,
         "foodType": "non veg", "categoryId": "12", "addOnGroupIds": ["45"],
         "billComponents": {"charges": [], "taxIds": ["gst_5"]},
         "fulfillmentModes": ["delivery"], "sortOrder": 2},
        {"id": "ITM2001", "name": "Extra Raita", "price": 30.0, "inStock": True,
         "foodType": "veg", "categoryId": "13", "addOnGroupIds": [],
         "billComponents": {"charges": [], "taxIds": ["gst_5"]},
         "fulfillmentModes": ["delivery"], "sortOrder": 1},
    ],
    "addonGroups": [{"id": "45", "name": "Extras", "minimumNeeded": 1, "maximumAllowed": 2,
                     "addOns": []}],
    "variantGroups": [], "variants": [],
    "timings": [{"id": "store_hours", "days": [
        {"day": "Monday", "slots": [{"startTime": "11:00", "endTime": "15:00"},
                                    {"startTime": "18:00", "endTime": "23:00"}]},
        {"day": "Tuesday", "slots": [{"startTime": "00:00", "endTime": "23:59"}]}]}],
    "billComponents": {
        "charges": [{"id": "packaging_charge", "name": "Packaging Charge", "value": 5.0,
                     "type": "FIXED", "taxes": ["gst_0"]}],
        "taxes": [{"id": "gst_0", "name": "GST 0%", "value": 0.0},
                  {"id": "gst_5", "name": "GST 5%", "value": 5.0}]},
}


@pytest.fixture
async def pos(session):
    """A client for the POS's calls, with a key made as the dashboard makes it."""
    key = await keys.generate(session, "test")
    app = FastAPI()
    app.include_router(web.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)
    client.headers["key"] = key
    return client


def menu(**changes) -> dict:
    body = copy.deepcopy(MENU)
    body.update(changes)
    return body


async def _items(session) -> dict[str, PosStoreItem]:
    return {row.code: row for row in (await session.execute(select(PosStoreItem))).scalars()}


async def _store(session) -> PosStore:
    return (await session.execute(select(PosStore))).scalar_one()


# --- the door ---------------------------------------------------------------------------------
async def test_only_smo_india_has_the_endpoints(pos, outlet):
    answer = pos.post("/pos/api/v1/menu", json=MENU)
    assert answer.status_code == 404 and answer.json()["success"] is False


async def test_no_key_made_means_switched_off(session, outlet):
    app = FastAPI()
    app.include_router(web.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    answer = TestClient(app).post(f"{BASE}/store-status", headers={"key": "anything"},
                                  json={"restId": "EDISON", "orderingEnabled": False})
    assert answer.status_code == 503
    assert answer.json() == {"success": False,
                             "message": "The Shero POS channel is not switched on yet."}


async def test_a_wrong_or_missing_key_is_refused_and_logged(pos, session, outlet):
    body = {"restId": "EDISON", "orderingEnabled": False}
    assert pos.post(f"{BASE}/store-status", json=body, headers={"key": "posk_wrong"}).status_code == 401
    del pos.headers["key"]
    answer = pos.post(f"{BASE}/store-status", json=body)
    assert answer.status_code == 401 and answer.json() == {"success": False, "message": "Invalid key"}
    assert await session.scalar(select(func.count()).select_from(PosCall)) == 2
    assert await session.scalar(select(func.count()).select_from(PosStore)) == 0


async def test_a_new_key_stops_the_old_one(pos, session, outlet):
    body = {"restId": "EDISON", "orderingEnabled": True}
    assert pos.post(f"{BASE}/store-status", json=body).status_code == 200
    await keys.generate(session, "test")
    assert pos.post(f"{BASE}/store-status", json=body).status_code == 401
    await keys.switch_off(session, "test")
    assert pos.post(f"{BASE}/store-status", json=body).status_code == 503


async def test_the_body_must_be_a_json_object(pos, outlet):
    assert pos.post(f"{BASE}/menu", content=b"not json",
                    headers={"Content-Type": "application/json"}).status_code == 400
    assert pos.post(f"{BASE}/menu", json=[1, 2]).status_code == 400


# --- 2.1 menu push ----------------------------------------------------------------------------
async def test_a_menu_push_is_saved_for_its_store(pos, session, outlet, menu):
    answer = pos.post(f"{BASE}/menu", json=MENU)
    assert answer.status_code == 200
    # Accepted, but the item that needs an add-on is not offered, and says so.
    assert answer.json() == {"success": True, "message": "Menu updated", "data": [
        {"type": "item", "resourceId": "ITM1002", "reason": "not offered: needs an add-on"}]}

    store = await _store(session)
    assert store.outlet_id == outlet.id and store.store_code == "edison"
    assert store.cuisine == "Chettinad" and store.min_prep_minutes == 25
    assert [c["name"] for c in store.categories] == ["Sambar", "Extras"]
    assert store.operating_hours["mon"] == [["11:00", "15:00"], ["18:00", "23:00"]]
    assert store.operating_hours["wed"] == []                    # a day left out is closed
    assert {t["id"] for t in store.bill_components["taxes"]} == {"gst_0", "gst_5"}

    items = await _items(session)
    assert set(items) == {"CHETTINAD-SAMBAR-DRUMSTICK-SAMBAR", "ITM1002", "ITM2001"}
    sambar = items["CHETTINAD-SAMBAR-DRUMSTICK-SAMBAR"]
    assert sambar.price == Decimal("120.00") and sambar.tax_ids == ["gst_5"]
    assert sambar.charge_ids == ["packaging_charge"] and sambar.offered and sambar.in_stock
    # Matched to our own dish without regard to case.
    assert sambar.menu_item_id == menu["chettinad-sambar-drumstick-sambar"].id
    assert items["ITM2001"].menu_item_id is None
    assert not items["ITM1002"].offered and not items["ITM1002"].in_stock


async def test_a_menu_push_changes_nothing_in_live_ordering(pos, session, outlet, menu):
    pos.post(f"{BASE}/menu", json=menu_with_price(1.0))
    dish = menu["chettinad-sambar-drumstick-sambar"]
    await session.refresh(dish)
    assert dish.price == Decimal("12.50") and dish.is_available
    await session.refresh(outlet)
    assert outlet.operating_hours["wed"] == [["11:00", "21:00"]]
    assert await session.scalar(select(func.count()).select_from(MenuItem)) == 4


def menu_with_price(price: float) -> dict:
    body = menu()
    body["items"][0]["price"] = price
    return body


async def test_a_bad_menu_is_rejected_whole_with_every_problem(pos, session, outlet):
    body = menu()
    body["items"][0]["price"] = -1
    body["items"][2]["foodType"] = "chicken"
    body["items"][2]["categoryId"] = "99"
    body["items"].append({"id": "ITM3001", "name": "No", "price": 10, "inStock": True,
                          "foodType": "veg", "categoryId": "12",
                          "billComponents": {"charges": [], "taxIds": ["gst_18"]}})
    answer = pos.post(f"{BASE}/menu", json=body)
    assert answer.status_code == 422
    reply = answer.json()
    assert reply["success"] is False and reply["message"].startswith("Menu rejected")
    assert {(p["resourceId"], p["reason"]) for p in reply["data"]} == {
        ("CHETTINAD-SAMBAR-DRUMSTICK-SAMBAR", "price must be a number of 0 or more"),
        ("ITM2001", "foodType must be veg, non veg, egg or vegan"),
        ("ITM2001", "categoryId 99 is not in categories[]"),
        ("ITM3001", "name must be 3 to 75 characters"),
        ("ITM3001", "tax gst_18 is not in billComponents.taxes"),
    }
    assert await session.scalar(select(func.count()).select_from(PosStoreItem)) == 0
    log = (await session.execute(select(PosCall))).scalar_one()
    assert log.http_status == 422 and log.details["listed"] == 5


async def test_bad_hours_and_duplicate_ids_are_problems(pos, outlet):
    body = menu()
    body["timings"][0]["days"][0]["slots"] = [{"startTime": "7pm", "endTime": "23:00"}]
    body["items"].append(copy.deepcopy(body["items"][2]))
    reasons = [p["reason"] for p in pos.post(f"{BASE}/menu", json=body).json()["data"]]
    assert "startTime and endTime must be HH:mm, 24-hour (got 7pm-23:00)" in reasons
    assert "this id appears twice" in reasons


async def test_an_unknown_store_is_404(pos, outlet):
    answer = pos.post(f"{BASE}/menu", json=menu(restaurant={"id": "SHERO999"}))
    assert answer.status_code == 404
    assert answer.json() == {"success": False, "message": "Unknown store: SHERO999"}


async def test_a_second_push_replaces_the_store_menu(pos, session, outlet):
    pos.post(f"{BASE}/menu", json=MENU)
    body = menu()
    body["items"] = body["items"][2:]
    assert pos.post(f"{BASE}/menu", json=body).json() == {"success": True, "message": "Menu updated"}
    assert set(await _items(session)) == {"ITM2001"}


# --- 2.2 item toggle --------------------------------------------------------------------------
async def test_item_toggle_applies_known_codes_and_lists_unknown(pos, session, outlet):
    pos.post(f"{BASE}/menu", json=MENU)
    answer = pos.post(f"{BASE}/item-status", json={
        "restId": "EDISON", "items": ["itm2001", "ITM9999"], "variants": [], "addOns": [],
        "inStock": False})
    assert answer.status_code == 200
    assert answer.json() == {"success": True, "message": "Item status updated", "data": [
        {"type": "item", "resourceId": "ITM9999", "reason": "not in this store's menu"}]}
    items = await _items(session)
    assert items["ITM2001"].in_stock is False
    assert items["CHETTINAD-SAMBAR-DRUMSTICK-SAMBAR"].in_stock is True


async def test_item_toggle_needs_codes_and_a_boolean(pos, outlet):
    assert pos.post(f"{BASE}/item-status", json={"restId": "EDISON", "items": [],
                                                 "inStock": True}).status_code == 400
    assert pos.post(f"{BASE}/item-status", json={"restId": "EDISON", "items": ["A"],
                                                 "inStock": "no"}).status_code == 400


# --- 2.3 store toggle and 2.4 hours -----------------------------------------------------------
async def test_store_toggle_is_recorded_and_the_kitchen_is_untouched(pos, session, outlet):
    answer = pos.post(f"{BASE}/store-status", json={"restId": "EDISON", "orderingEnabled": False})
    assert answer.json() == {"success": True, "message": "Store status updated"}
    assert (await _store(session)).ordering_enabled is False
    await session.refresh(outlet)
    assert outlet.is_active is True


async def test_operating_hours_replace_the_week(pos, session, outlet):
    days = [{"day": "Friday", "slots": [{"startTime": "11:00", "endTime": "23:30"}]},
            {"day": "Sunday", "slots": []}]
    answer = pos.post(f"{BASE}/store-operating-hours",
                      json={"storeId": "EDISON", "timings": {"days": days}})
    assert answer.json() == {"success": True, "message": "Operating hours updated"}
    week = (await _store(session)).operating_hours
    assert week["fri"] == [["11:00", "23:30"]] and week["sun"] == [] and week["mon"] == []
    # restId works too, and a slot that ends before it starts is refused.
    bad = pos.post(f"{BASE}/store-operating-hours", json={"restId": "EDISON", "timings": {"days": [
        {"day": "Monday", "slots": [{"startTime": "23:00", "endTime": "02:00"}]}]}})
    assert bad.status_code == 422
    assert bad.json()["data"] == [{"type": "timing", "resourceId": "Monday",
                                   "reason": "the slot 23:00-02:00 does not end after it starts"}]


# --- 2.5 order status -------------------------------------------------------------------------
async def _paid_order(session, customer, outlet, stage=OrderStage.SENT_TO_KITCHEN) -> Order:
    order = Order(order_number="DST-261202-K7Q2M", customer_id=customer.id, outlet_id=outlet.id,
                  items=[], dish_total=Decimal("500"), total=Decimal("531.50"), currency="INR",
                  payment_status="paid", stage=stage, paid_at=datetime.now(timezone.utc))
    session.add(order)
    await session.flush()
    return order


def status(pos, value, *, order="DST-261202-K7Q2M", store="EDISON", **extra):
    return pos.post(f"{BASE}/order-status", json={"orderId": order, "restId": store,
                                                   "status": value, **extra})


async def test_order_statuses_are_recorded_in_order(pos, session, customer, outlet):
    order = await _paid_order(session, customer, outlet)
    assert status(pos, "RESTAURANT_ACCEPTED").json() == {"success": True,
                                                        "message": "Order status recorded"}
    assert status(pos, "RESTAURANT_ACCEPTED").json()["message"] == "Order status already up to date"
    assert status(pos, "FOOD_READY").json()["message"] == "Order status recorded"
    assert status(pos, "RESTAURANT_ACCEPTED").json()["message"] == "Order status already up to date"
    # Nothing happens to the order itself yet: no rider, no stage change.
    await session.refresh(order)
    assert order.stage == OrderStage.SENT_TO_KITCHEN and order.ready_at is None


async def test_a_cancellation_after_pick_up_is_409(pos, session, customer, outlet):
    await _paid_order(session, customer, outlet, stage=OrderStage.OUT_FOR_DELIVERY)
    answer = status(pos, "RESTAURANT_CANCELLED", reason="Item out of stock")
    assert answer.status_code == 409
    assert answer.json()["message"] == "DST-261202-K7Q2M is out for delivery: it cannot be cancelled now"
    assert status(pos, "FOOD_READY").json()["message"] == "Order status already up to date"


async def test_after_a_cancellation_only_cancelled_is_taken(pos, session, customer, outlet):
    await _paid_order(session, customer, outlet)
    assert status(pos, "RESTAURANT_CANCELLED", reason="Kitchen closed").status_code == 200
    assert status(pos, "FOOD_READY").status_code == 409
    assert status(pos, "RESTAURANT_CANCELLED").json()["message"] == "Order status already up to date"
    log = (await session.execute(select(PosCall).order_by(PosCall.at))).scalars().first()
    assert log.status == "RESTAURANT_CANCELLED" and log.details["reason"] == "Kitchen closed"


async def test_unknown_orders_and_other_stores_are_404(pos, session, customer, outlet):
    await _paid_order(session, customer, outlet)
    assert status(pos, "FOOD_READY", order="DST-000000-NOPE1").status_code == 404
    other = status(pos, "FOOD_READY", store="SHERO001")
    assert other.status_code == 404
    assert other.json()["message"] == "Order DST-261202-K7Q2M is not an order of store SHERO001"
    assert status(pos, "PREPARING").status_code == 400


# --- the dashboard page -----------------------------------------------------------------------
@pytest.fixture
def admin(session):
    app = FastAPI()
    app.include_router(admin_router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


async def test_the_page_makes_a_key_once_and_shows_the_log(admin, session, outlet):
    page = admin.get("/dst/admin/pos")
    assert page.status_code == 200 and "Switch on: generate a key" in page.text
    assert "https://india.shero.in/dst/pos/api/v1/" in page.text and "POS mode is off" in page.text

    made = admin.post("/dst/admin/pos/key/generate")
    key = made.text.split('id="pos-key-value">', 1)[1].split("<", 1)[0]
    assert key.startswith("posk_") and keys.matches(await keys.load(session), key)

    again = admin.get("/dst/admin/pos").text
    assert key not in again and f"…{key[-4:]}" in again.replace("&hellip;", "…")


async def test_the_page_is_smo_india_only(admin):
    answer = admin.get("/admin/pos")
    assert answer.status_code == 303 and answer.headers["location"].endswith("/admin/")
    assert "Shero POS" not in admin.get("/admin/").text
    assert "Shero POS" in admin.get("/dst/admin/").text


# --- a busy database --------------------------------------------------------------------------
def _locked_once(monkeypatch, times: int = 1):
    """keys.load raises SQLite's "database is locked" the first `times` calls."""
    from sqlalchemy.exc import OperationalError

    real, calls = keys.load, {"n": 0}

    async def load(session):
        calls["n"] += 1
        if calls["n"] <= times:
            raise OperationalError("SELECT", {}, Exception("database is locked"))
        return await real(session)

    monkeypatch.setattr(web.keys, "load", load)
    monkeypatch.setattr(web, "LOCK_BACKOFF_SECONDS", 0)
    return calls


async def test_a_toggle_that_meets_a_locked_database_is_retried_not_a_500(
        pos, session, outlet, monkeypatch):
    await session.commit()  # the key and kitchen are saved, as on the live server
    calls = _locked_once(monkeypatch, times=2)
    answer = pos.post(f"{BASE}/store-status", json={"restId": "EDISON", "orderingEnabled": False})
    assert answer.status_code == 200
    assert calls["n"] == 3
    assert (await _store(session)).ordering_enabled is False
    logged = (await session.execute(select(func.count()).select_from(PosCall))).scalar_one()
    assert logged == 1  # the failed tries left nothing behind


async def test_an_order_status_is_never_retried(pos, outlet, monkeypatch):
    calls = _locked_once(monkeypatch)
    with pytest.raises(Exception, match="database is locked"):
        pos.post(f"{BASE}/order-status", json={"orderId": "DST-261202-K7Q2M",
                                               "restId": "EDISON", "status": "food_ready"})
    assert calls["n"] == 1
