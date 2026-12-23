"""POS mode (app/pos/live.py, outbound.py): with the Settings page's switch on,
the Shero POS runs SMO India's menu, kitchens, hours and orders; off, nothing
changes from our own database."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.admin import router as admin_router
from app.admin.deps import require_admin
from app.core import tenants
from app.core.config import settings, settings_for
from app.db.models import AdminUser, Category, Cuisine, MenuItem, Order, OrderStage
from app.db.models.pos import OUT_FAILED, OUT_PENDING, OUT_SENT, PosCall, PosOutbox, PosStore, PosStoreItem
from app.db.session import get_session
from app.integrations.geo.geocoder import GeoPoint
from app.pos import keys, live, outbound, web
from app.services import kitchen as kitchen_service
from app.services import menu as menu_service
from app.services import orders as order_service
from app.services import pricing, slots
from app.services.order_updates import Result
from tests.pos.test_pos_channel import MENU

DRUMSTICK, BEANS = "chettinad-sambar-drumstick-sambar", "chettinad-sambar-beans-sambar"
TOMATO, APPAM = "chettinad-rasam-tomato-rasam", "kerala-sambar-appam"
NEAR = GeoPoint(latitude=40.5200, longitude=-74.4100, postal_code="08820")
DST = settings_for(tenants.DST)


@pytest.fixture
def pos_mode(monkeypatch):
    """POS mode on, for SMO India."""
    monkeypatch.setattr(DST, "pos_sync", "on")
    return DST


async def _store(session, outlet, menu, *, stock=None, price=None, open_=None, hours=None) -> PosStore:
    """The outlet as a POS store selling the fixture's Chettinad dishes:
    5% GST each, and Rs 5 packaging a unit with 18% GST on it."""
    store = PosStore(outlet_id=outlet.id, store_code="EDISON", ordering_enabled=open_,
                     operating_hours=hours, categories=[{"id": "12", "name": "Sambar"}],
                     bill_components={
                         "taxes": [{"id": "gst_5", "name": "GST 5%", "value": "5"},
                                   {"id": "gst_18", "name": "GST 18%", "value": "18"}],
                         "charges": [{"id": "pack", "name": "Packaging", "value": "5",
                                      "type": "FIXED", "taxes": ["gst_18"]}]},
                     menu_pushed_at=datetime.now(timezone.utc))
    session.add(store)
    await session.flush()
    stock = stock or {DRUMSTICK: True, BEANS: False, TOMATO: True}
    for code, in_stock in stock.items():
        dish = menu[code]
        session.add(PosStoreItem(store_id=store.id, code=code.upper(), code_key=code, name=dish.name,
                                 price=Decimal(str((price or {}).get(code, 150))), in_stock=in_stock,
                                 tax_ids=["gst_5"], charge_ids=["pack"], offered=True,
                                 menu_item_id=dish.id))
    await session.flush()
    return store


# --- off: our own database -------------------------------------------------------------------
async def test_off_the_menu_is_our_own(session, outlet, menu):
    await _store(session, outlet, menu)
    with tenants.use(tenants.DST):
        found = await menu_service.get_by_retailer_ids(session, [DRUMSTICK, BEANS, APPAM])
    assert set(found) == {DRUMSTICK, BEANS, APPAM}
    assert found[DRUMSTICK].price == Decimal("12.50")


async def test_shero_us_never_runs_on_the_pos(session, outlet, menu, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.DEFAULT), "pos_sync", "on")
    await _store(session, outlet, menu)
    assert not live.enabled()
    assert BEANS in await menu_service.get_by_retailer_ids(session, [BEANS])


# --- on: the menu, prices and kitchens are the POS's ----------------------------------------
async def test_the_menu_is_what_open_stores_sell_at_their_price(session, outlet, menu, pos_mode):
    store = await _store(session, outlet, menu)
    with tenants.use(tenants.DST):
        found = await menu_service.get_by_retailer_ids(session, [DRUMSTICK, BEANS, TOMATO, APPAM])
        assert set(found) == {DRUMSTICK, TOMATO}          # Beans out of stock, Appam not on the POS
        assert found[DRUMSTICK].price == Decimal("150")
        cuisines = [c.slug for c in await menu_service.list_cuisines(session)]
        assert cuisines == ["chettinad"]

        store.ordering_enabled = False                    # the store toggle: closed
        await session.flush()
        assert await menu_service.get_by_retailer_ids(session, [DRUMSTICK]) == {}


async def test_a_kitchen_must_have_every_dish_of_the_cart(session, outlet, menu, pos_mode):
    # (A kitchen paused here takes no orders in POS mode either: test_pos_dashboard.py.)
    await _store(session, outlet, menu)
    with tenants.use(tenants.DST):
        ok = await kitchen_service.check_service(session, NEAR, dishes=[DRUMSTICK, TOMATO])
        assert ok.is_serviceable and ok.kitchen.id == outlet.id

        short = await kitchen_service.check_service(session, NEAR, dishes=[DRUMSTICK, BEANS])
        assert not short.is_serviceable and not short.kitchen_name
        assert "Beans Sambar" in short.reason


async def test_no_open_store_means_no_orders(session, outlet, menu, pos_mode):
    await _store(session, outlet, menu, open_=False)
    with tenants.use(tenants.DST):
        check = await kitchen_service.check_service(session, NEAR, dishes=[DRUMSTICK])
    assert not check.is_serviceable and "not taking orders" in check.reason


async def test_the_pos_hours_decide_the_delivery_times(session, outlet, menu, pos_mode):
    week = {day: [["12:00", "14:00"]] for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    await _store(session, outlet, menu, hours=week)
    with tenants.use(tenants.DST):
        options = await slots.list_available_slots(session, outlet, days_ahead=3, limit=50)
    tz = slots.outlet_tz(outlet)
    assert options and {o.starts_at.astimezone(tz).hour for o in options} <= {12, 13}


async def test_off_the_kitchens_own_hours_stand(session, outlet, menu):
    week = {day: [["12:00", "14:00"]] for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    await _store(session, outlet, menu, hours=week)
    with tenants.use(tenants.DST):
        options = await slots.list_available_slots(session, outlet, days_ahead=3, limit=50)
    tz = slots.outlet_tz(outlet)
    assert any(o.starts_at.astimezone(tz).hour >= 15 for o in options)


async def test_each_dish_pays_its_own_gst_and_packaging(session, outlet, menu, pos_mode):
    await _store(session, outlet, menu)
    with tenants.use(tenants.DST):
        priced = await pricing.price_cart(session, [{"retailer_id": DRUMSTICK, "quantity": 2}],
                                          outlet=outlet)
    assert priced.dish_total == Decimal("300.00")
    assert priced.extra_fees == Decimal("10.00")                 # Rs 5 a unit
    assert priced.tax == Decimal("16.80")                        # 5% of 300 + 18% of 10
    assert priced.total == Decimal("326.80")
    line = priced.items_as_dicts()[0]
    assert line["tax"] == "15.00" and line["tax_name"] == "GST 5%" and line["discount"] == "0.00"


# --- the POS's calls in POS mode ------------------------------------------------------------
@pytest.fixture
async def pos(session):
    key = await keys.generate(session, "test")
    app = FastAPI()
    app.include_router(web.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)
    client.headers["key"] = key
    return client


async def test_a_dish_we_do_not_have_joins_our_menu_hidden(pos, session, outlet, menu, pos_mode):
    answer = pos.post("/dst/pos/api/v1/menu", json=MENU)
    assert answer.status_code == 200
    raita = (await session.execute(select(MenuItem).where(MenuItem.retailer_id == "itm2001"))).scalar_one()
    assert raita.is_available is False and raita.price == Decimal("30.00")
    category = await session.get(Category, raita.category_id)
    cuisine = await session.get(Cuisine, category.cuisine_id)
    assert (cuisine.name, category.name) == ("Chettinad", "Extras")
    call = (await session.execute(select(PosCall))).scalars().one()
    assert call.details["added"] == 1
    with tenants.use(tenants.DST):
        assert (await menu_service.get_by_retailer_ids(session, ["itm2001"]))["itm2001"].price == Decimal("30")


async def _paid_order(session, customer, outlet, *, number="DST-261202-K7Q2M", **fields) -> Order:
    order = Order(order_number=number, customer_id=customer.id, outlet_id=outlet.id,
                  items=[{"retailer_id": DRUMSTICK, "name": "Drumstick Sambar", "quantity": 2,
                          "unit_price": "150.00", "line_total": "300.00", "tax": "15.00",
                          "discount": "0.00", "tax_name": "GST 5%"}],
                  dish_total=Decimal("300"), delivery_fee=Decimal("40"), extra_fees=Decimal("10"),
                  tax=Decimal("16.80"), total=Decimal("366.80"), currency="INR",
                  payment_status="paid", stage=OrderStage.SENT_TO_KITCHEN,
                  paid_at=datetime.now(timezone.utc), stripe_session_id="plink_1",
                  stripe_payment_intent_id="pay_123", delivery_address="12 Anna Nagar 2nd Avenue",
                  apartment_unit="Flat 4", postal_code="600040",
                  delivery_latitude=13.08, delivery_longitude=80.21,
                  slot_label=f"Thu 03 Dec, next {DST.instant_lead_minutes} min",
                  slot_starts_at=datetime.now(timezone.utc),
                  slot_ends_at=datetime.now(timezone.utc) + timedelta(hours=1), **fields)
    session.add(order)
    await session.flush()
    return order


def status(pos, value, *, order="DST-261202-K7Q2M", **extra):
    return pos.post("/dst/pos/api/v1/order-status",
                    json={"orderId": order, "restId": "EDISON", "status": value, **extra})


async def test_food_ready_marks_the_order_ready(pos, session, customer, outlet, menu, pos_mode,
                                                monkeypatch):
    await _store(session, outlet, menu)
    order = await _paid_order(session, customer, outlet, pos_store_code="EDISON")
    pressed = []

    async def mark_ready(_session, an_order):
        pressed.append(an_order.order_number)
        return Result(True, "ready; a rider is booked")

    monkeypatch.setattr("app.services.order_updates.mark_ready", mark_ready)
    assert status(pos, "RESTAURANT_ACCEPTED").json() == {"success": True, "message": "Order status updated"}
    assert status(pos, "FOOD_READY").json()["message"] == "Order status updated"
    assert pressed == [order.order_number] and order.pos_status == "FOOD_READY"


async def test_a_restaurant_cancel_refunds_and_is_not_sent_back(session, customer, outlet, menu,
                                                                 pos_mode, monkeypatch):
    order = await _paid_order(session, customer, outlet, pos_store_code="EDISON")
    sent, refunded = [], []
    reasons = []

    async def send_template(*args, **kwargs):
        sent.append(args)

    async def refund_order(_session, an_order, _customer, amount=None, *, reason=None):
        refunded.append(an_order.order_number)
        reasons.append(reason)
        order_service.set_stage(an_order, OrderStage.REFUNDED)
        return True

    monkeypatch.setattr("app.integrations.gallabox.client.gallabox.send_template", send_template)
    monkeypatch.setattr("app.services.payments.refund_order", refund_order)
    with tenants.use(tenants.DST), live.from_pos():
        outcome = await live.cancel_by_restaurant(session, order, "Item out of stock")
    await session.flush()
    assert "refunded in full" in outcome and refunded == [order.order_number] and sent
    # The kitchen's reason is kept on the order and its refund (owner, 19 Dec 2026:
    # "why refunded this" - a POS cancel showed Refunded with no reason).
    why = "Cancelled by the kitchen (POS): Item out of stock"
    assert order.cancel_reason == why and reasons == [why]
    assert order.edits[-1]["by"] == "Kitchen POS" and order.edits[-1]["what"] == why
    assert (await session.execute(select(PosOutbox))).scalars().all() == []


# --- our calls to the POS -------------------------------------------------------------------
async def test_a_paid_order_is_queued_for_its_store(session, customer, outlet, menu, pos_mode,
                                                    monkeypatch):
    monkeypatch.setattr(DST, "whatsapp_business_number", "919876543210")
    await _store(session, outlet, menu)
    order = await _paid_order(session, customer, outlet)
    with tenants.use(tenants.DST):
        row = await outbound.order_paid(session, order, customer)
    assert order.pos_store_code == "EDISON" and row.endpoint == "order"
    body = row.payload
    info = body["orderInfo"]
    assert (info["orderId"], info["restId"], info["deliveryMode"]) == (order.order_number, "EDISON", "delivery")
    assert (info["subTotal"], info["totalPackingCharge"], info["deliveryCharge"],
            info["totalTaxes"], info["total"]) == (300.0, 10.0, 40.0, 16.8, 366.8)
    assert info["asap"] is True and info["deliveryWindow"]["from"] < info["deliveryWindow"]["to"]
    assert body["payment"] == {"mode": "online", "provider": "razorpay", "reference": "pay_123"}
    assert body["customer"]["phoneNumber"] == "7325550142"        # the customer's, never the bot's
    assert body["customer"]["firstName"] == "Asha" and body["customer"]["lastName"] == "Menon"
    assert body["customer"]["location"]["address"] == "12 Anna Nagar 2nd Avenue, Flat 4"
    assert body["items"] == [{"itemId": "CHETTINAD-SAMBAR-DRUMSTICK-SAMBAR", "name": "Drumstick Sambar",
                              "quantity": 2, "unitPrice": 150.0, "subTotal": 300.0, "discount": 0.0,
                              "taxes": [{"name": "GST 5%", "value": 15.0}], "total": 315.0}]
    with tenants.use(tenants.DST):
        assert await outbound.order_paid(session, order, customer) is None   # once


async def test_the_number_given_for_the_delivery_comes_first(session, customer, outlet, menu,
                                                             pos_mode):
    await _store(session, outlet, menu)
    order = await _paid_order(session, customer, outlet, contact_number="+91 98400 12345")
    with tenants.use(tenants.DST):
        row = await outbound.order_paid(session, order, customer)
    assert row.payload["customer"]["phoneNumber"] == "9840012345"


async def test_off_or_a_test_payment_sends_nothing(session, customer, outlet, menu, monkeypatch):
    await _store(session, outlet, menu)
    order = await _paid_order(session, customer, outlet, number="DST-261202-AAAAA")
    with tenants.use(tenants.DST):
        assert await outbound.order_paid(session, order, customer) is None   # POS mode off
        monkeypatch.setattr(DST, "pos_sync", "on")
        test = await _paid_order(session, customer, outlet, number="DST-261202-TEST1")
        test.stripe_session_id = "mock_plink"
        assert await outbound.order_paid(session, test, customer) is None    # a test payment
        monkeypatch.setattr(DST, "pos_test_orders", "on")
        row = await outbound.order_paid(session, test, customer)
    assert row.payload["orderInfo"]["instruction"] == outbound.TEST_NOTE
    assert row.payload["payment"]["reference"] == "TEST"


async def test_the_later_steps_follow_the_order(session, customer, outlet):
    order = await _paid_order(session, customer, outlet, pos_store_code="EDISON")
    order_service.set_stage(order, OrderStage.CANCELLED)
    order_service.set_stage(order, OrderStage.REFUNDED)           # one cancellation, not two
    other = await _paid_order(session, customer, outlet, number="DST-261202-B2B2B",
                              pos_store_code="EDISON")
    outbound.ready(other)
    order_service.set_stage(other, OrderStage.OUT_FOR_DELIVERY)
    order_service.set_stage(other, OrderStage.DELIVERED)
    outbound.rider(other, "RIDER_ASSIGNED", name="Ravi K", phone="+91 90000 00002")
    with live.from_pos():
        outbound.ready(other)                                     # the POS's own: not sent back
    untracked = await _paid_order(session, customer, outlet, number="DST-261202-C3C3C")
    order_service.set_stage(untracked, OrderStage.CANCELLED)      # never sent to the POS
    await session.flush()
    rows = (await session.execute(select(PosOutbox).order_by(PosOutbox.queued_at))).scalars().all()
    assert [(r.order_number[-5:], r.endpoint, r.kind) for r in rows] == [
        ("K7Q2M", "order-status", "CANCELLED"), ("B2B2B", "order-status", "READY_FOR_PICKUP"),
        ("B2B2B", "rider-status", "OUT_FOR_DELIVERY"), ("B2B2B", "rider-status", "DELIVERED"),
        ("B2B2B", "rider-status", "RIDER_ASSIGNED")]
    assert rows[-1].payload["riderDetails"] == {"name": "Ravi K", "phone": "9000000002"}


async def test_a_cancelled_order_marked_delivered_later_is_not_sent(session, customer, outlet):
    # DST-261218-WZR09: the kitchen cancelled it on the POS, our team marked it
    # Delivered days later. The POS must not hear of a delivery.
    order = await _paid_order(session, customer, outlet, pos_store_code="EDISON")
    with live.from_pos():
        order_service.set_stage(order, OrderStage.CANCELLED)      # the kitchen's own cancel
    order_service.set_stage(order, OrderStage.REFUNDED)
    order_service.set_stage(order, OrderStage.OUT_FOR_DELIVERY)
    order_service.set_stage(order, OrderStage.DELIVERED)
    await session.flush()
    assert (await session.execute(select(PosOutbox))).scalars().all() == []


@pytest.fixture
def connected(monkeypatch):
    monkeypatch.setattr(DST, "pos_base_url", "https://pos.test")
    monkeypatch.setattr(DST, "pos_api_token", "tok_123")


async def test_posting_uses_the_token_and_the_slug(connected, monkeypatch):
    seen = {}

    async def fake_post(self, url, json=None, headers=None):
        seen.update(url=url, headers=headers, json=json)
        return httpx.Response(201, json={"success": True, "message": "Order created successfully",
                                         "order_id": 98231})

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    with tenants.use(tenants.DST):
        code, body = await outbound.post("order", {"orderInfo": {}})
    assert code == 201 and body["order_id"] == 98231
    assert seen["url"] == "https://pos.test/api/external/shero-smo/order"
    assert seen["headers"]["x-api-token"] == "tok_123"


async def test_flush_sends_in_order_retries_and_refuses(session, customer, outlet, connected,
                                                        monkeypatch):
    first = await _paid_order(session, customer, outlet, pos_store_code="EDISON")
    second = await _paid_order(session, customer, outlet, number="DST-261202-D4D4D",
                               pos_store_code="EDISON")
    third = await _paid_order(session, customer, outlet, number="DST-261202-E5E5E",
                              pos_store_code="EDISON")
    for order in (first, second, third):
        outbound._queue(session, order, "order", "order", {"orderInfo": {"orderId": order.order_number}})
    outbound._queue(session, second, "order-status", "CANCELLED", {"orderId": second.order_number})
    await session.flush()

    async def fake_post(endpoint, payload):
        number = payload.get("orderId") or payload["orderInfo"]["orderId"]
        if number.endswith("D4D4D"):
            raise outbound._Retry("POS answered 503: busy", 503)
        if number.endswith("E5E5E"):
            raise outbound._Refused("POS answered 404: Kitchen not found", 404)
        return 201, {"message": "Order created successfully", "order_id": 98231}

    monkeypatch.setattr(outbound, "post", fake_post)
    with tenants.use(tenants.DST):
        counts = await outbound.flush(session)
    assert counts == {"sent": 1, "retry": 1, "failed": 1}
    rows = {(r.order_number[-5:], r.kind): r for r in (await session.execute(select(PosOutbox))).scalars()}
    assert rows[("K7Q2M", "order")].status == OUT_SENT and first.pos_order_id == "98231"
    retry = rows[("D4D4D", "order")]
    assert retry.status == OUT_PENDING and retry.attempts == 1 and retry.http_status == 503
    # Its cancellation waits behind it: never ahead of the order it is about.
    assert rows[("D4D4D", "CANCELLED")].attempts == 0
    assert rows[("E5E5E", "order")].status == OUT_FAILED

    with tenants.use(tenants.DST):
        assert await outbound.retry_failed(session) == 1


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


async def test_the_switch_is_on_smo_indias_settings_page(admin, session, outlet, menu, monkeypatch):
    monkeypatch.setattr(DST, "pos_sync", "")
    page = admin.get("/dst/admin/settings")
    assert page.status_code == 200 and "Turn POS mode on" in page.text
    assert "data-pos-card" not in admin.get("/admin/settings").text      # Shero US: none

    answer = admin.post("/dst/admin/settings/pos/switch", data={"on": "1"})
    assert answer.status_code == 303
    assert DST.pos_sync_on
    assert "Turn POS mode off" in admin.get("/dst/admin/settings").text

    admin.post("/dst/admin/settings/pos", data={"base_url": "https://pos.test/"})
    assert DST.pos_base_url == "https://pos.test" and not DST.pos_test_orders_on
    refused = admin.post("/dst/admin/settings/pos", data={"base_url": "http://pos.test"})
    assert "must start with https" in refused.headers.get("location", "") or refused.status_code == 303

    admin.post("/dst/admin/settings/pos/switch", data={"on": "0"})
    assert not DST.pos_sync_on
