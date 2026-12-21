"""The Ops API's additions (app/api/routes/ops.py): the kitchen's own steps,
notify-kitchen, reassign, refund after delivery, cancel with a reason, the
kitchen and dish switches; the status webhook (services/ops_webhooks.py); the
Uber courier moving the order (services/dispatch.track); and the fields the
integration API gained for them."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.routes import integration, ops
from app.core.config import settings
from app.db.models import Order, OrderStage, Outlet, PaymentStatus
from app.db.models.ops_webhook import OpsWebhook
from app.db.session import get_session
from app.integrations.uber import direct as uber
from app.services import dispatch, kitchen_alerts, order_updates, ops_webhooks, payments

pytestmark = pytest.mark.asyncio
HEAD = {"X-Ops-Key": "k"}


class Sender:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send_template(self, to, spec, *values, button_value=None):
        self.sent.append((to, spec.name, values))

    async def send_document(self, to, *, url, filename, caption=None):
        self.sent.append((to, "document", filename))


@pytest.fixture
def sender(monkeypatch):
    sender = Sender()
    for module in (order_updates, payments, kitchen_alerts):
        monkeypatch.setattr(module, "current_sender", lambda: sender)
    monkeypatch.setattr(ops.gallabox, "send_template", sender.send_template)
    monkeypatch.setattr(settings, "admin_session_secret", "s")
    monkeypatch.setattr(settings, "public_base_url", "https://shero.test")

    async def nothing(*_a, **_kw):
        return None
    monkeypatch.setattr(ops.crm_sync, "push_order_stage", nothing)
    return sender


@pytest.fixture
def api(session, monkeypatch, sender):
    monkeypatch.setattr(settings, "ops_api_key", "k")
    app = FastAPI()
    app.include_router(ops.router)
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)
    client.headers.update(HEAD)
    return client


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setattr(settings, "ops_webhook_url", "https://them.test/hook")
    monkeypatch.setattr(settings, "ops_webhook_secret", "whsec_test")


async def _order(session, customer, outlet, *, number="SHO-261203-OPS01",
                 stage=OrderStage.SENT_TO_KITCHEN, total="40.00", test_payment=False,
                 **extra) -> Order:
    order = Order(order_number=number, customer_id=customer.id, outlet_id=outlet.id,
                  total=Decimal(total), dish_total=Decimal(total), currency="USD",
                  items=[{"retailer_id": "chettinad-sambar-drumstick-sambar",
                          "name": "Drumstick Sambar", "quantity": 2, "unit_price": "12.50",
                          "unit_ppp": "8.16"},
                         {"retailer_id": "kerala-sambar-appam", "name": "Appam",
                          "quantity": 1, "unit_price": "3.25"}],
                  item_count=3, slot_label="Today, 6 PM", payment_status=PaymentStatus.PAID,
                  stage=stage, paid_at=datetime.now(timezone.utc),
                  stripe_payment_intent_id=None if test_payment else "pi_123",
                  stripe_session_id="mock_abc" if test_payment else "cs_123",
                  delivery_address="12 Maple Street", **extra)
    session.add(order)
    await session.flush()
    return order


@pytest.fixture
async def second_kitchen(session) -> Outlet:
    kitchen = Outlet(code="PISCATAWAY", name="Shero Piscataway", address_line1="1 River Rd",
                     city="Piscataway", state="NJ", postal_code="08854", country="US",
                     latitude=40.55, longitude=-74.46, delivery_radius_km=12.0,
                     kitchen_whatsapp="17325550199", phone="17325550199",
                     timezone="America/New_York")
    session.add(kitchen)
    await session.flush()
    return kitchen


# --- the kitchen's steps ------------------------------------------------------------------
async def test_accepted_and_preparing_record_times_once(api, session, customer, outlet):
    order = await _order(session, customer, outlet, stage=OrderStage.PAID_SLOT_BOOKED)
    first = api.post(f"/ops/orders/{order.order_number}/accepted").json()
    assert first["changed"] and first["stage"] == "Sent to Kitchen" and first["kitchen_accepted_at"]
    again = api.post(f"/ops/orders/{order.order_number}/accepted").json()
    assert not again["changed"] and again["kitchen_accepted_at"] == first["kitchen_accepted_at"]
    cooking = api.post(f"/ops/orders/{order.order_number}/preparing").json()
    assert cooking["changed"] and cooking["preparing_at"]
    assert cooking["kitchen_accepted_at"] == first["kitchen_accepted_at"]


async def test_the_kitchen_steps_are_refused_once_it_left_the_kitchen(api, session, customer,
                                                                     outlet):
    order = await _order(session, customer, outlet, stage=OrderStage.DELIVERED)
    answer = api.post(f"/ops/orders/{order.order_number}/preparing")
    assert answer.status_code == 409 and "Delivered" in answer.json()["detail"]


async def test_notify_kitchen_sends_the_alert_again(api, session, customer, outlet, sender,
                                                    monkeypatch):
    async def lines(_session, _order):
        return ["2 x Drumstick Sambar"]
    monkeypatch.setattr(kitchen_alerts, "partner_items", lines)
    outlet.kitchen_whatsapp = "17325550100"
    order = await _order(session, customer, outlet,
                         kitchen_notified_at=datetime.now(timezone.utc) - timedelta(hours=1))
    answer = api.post(f"/ops/orders/{order.order_number}/notify-kitchen")
    assert answer.status_code == 200, answer.text
    assert [s[0] for s in sender.sent] == ["17325550100"]


async def test_notify_kitchen_without_a_kitchen_number_says_so(api, session, customer, outlet):
    outlet.kitchen_whatsapp = None
    order = await _order(session, customer, outlet)
    answer = api.post(f"/ops/orders/{order.order_number}/notify-kitchen")
    assert answer.status_code == 409 and "WhatsApp" in answer.json()["detail"]


# --- reassign -----------------------------------------------------------------------------
async def test_reassign_moves_the_order_and_alerts_the_new_kitchen(
        api, session, customer, outlet, second_kitchen, sender, monkeypatch):
    async def lines(_session, _order):
        return ["2 x Drumstick Sambar"]
    monkeypatch.setattr(kitchen_alerts, "partner_items", lines)
    order = await _order(session, customer, outlet,
                         kitchen_notified_at=datetime.now(timezone.utc))
    answer = api.post(f"/ops/orders/{order.order_number}/reassign",
                      json={"kitchen_code": "piscataway"}).json()
    assert answer["changed"] and answer["kitchen_code"] == "PISCATAWAY"
    assert answer["previous_kitchen_code"] == "EDISON" and answer["kitchen_alert"] == "sent"
    assert order.outlet_id == second_kitchen.id
    assert [s[0] for s in sender.sent] == ["17325550199"]


async def test_reassign_books_the_courier_again_from_the_new_kitchen(
        api, session, customer, outlet, second_kitchen, monkeypatch):
    calls = []

    async def cancel(order):
        calls.append(("cancel", order.uber_delivery_id))
        order.uber_delivery_status = "canceled"
        return True

    async def book(_session, order, **_kw):
        calls.append(("book", order.outlet_id))
        order.uber_delivery_id = "del_new"
        return True
    monkeypatch.setattr(dispatch, "cancel", cancel)
    monkeypatch.setattr(dispatch, "dispatch", book)
    order = await _order(session, customer, outlet, uber_delivery_id="del_old",
                         uber_delivery_status="pending")
    answer = api.post(f"/ops/orders/{order.order_number}/reassign",
                      json={"kitchen_code": "PISCATAWAY"}).json()
    assert calls == [("cancel", "del_old"), ("book", second_kitchen.id)]
    assert answer["courier"] == "booked" and order.uber_delivery_id == "del_new"


async def test_reassign_refused_when_ready_unknown_or_same(api, session, customer, outlet):
    order = await _order(session, customer, outlet)
    assert api.post(f"/ops/orders/{order.order_number}/reassign",
                    json={"kitchen_code": "NOPE"}).status_code == 404
    same = api.post(f"/ops/orders/{order.order_number}/reassign",
                    json={"kitchen_code": "EDISON"}).json()
    assert same["changed"] is False
    order.ready_at = datetime.now(timezone.utc)
    assert api.post(f"/ops/orders/{order.order_number}/reassign",
                    json={"kitchen_code": "EDISON"}).status_code == 409


# --- refunds and cancelling ---------------------------------------------------------------
@pytest.fixture
def gateway(monkeypatch):
    class Calls(list):
        keys: list

    calls = Calls()
    keys = []

    async def create_refund(intent, amount=None, *, idempotency_key=None):
        calls.append((intent, amount))
        keys.append(idempotency_key)
        # Stripe answers with what it refunded: all of it (40.00 here) when no amount is sent.
        return {"id": f"re_{len(calls)}", "amount": amount if amount is not None else Decimal("40.00"),
                "status": "succeeded"}

    class Gateway:
        pass
    Gateway.create_refund = staticmethod(create_refund)
    monkeypatch.setattr(payments.payment_gateway, "current", lambda: Gateway)
    calls.keys = keys
    return calls


async def test_a_delivered_order_is_refunded_in_parts_and_stays_delivered(
        api, session, customer, outlet, sender, gateway):
    order = await _order(session, customer, outlet, stage=OrderStage.DELIVERED)
    first = api.post(f"/ops/orders/{order.order_number}/refund",
                     json={"amount": "10.00", "reason": "Sambar was cold"})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["stage"] == "Delivered" and body["payment_status"] == "paid"
    assert body["refunded"] == "10.00" and body["left_to_refund"] == "30.00"
    assert gateway == [("pi_123", Decimal("10.00"))]
    assert sender.sent[-1][1] == "refund_processed" and sender.sent[-1][2][0] == "10.00"

    too_much = api.post(f"/ops/orders/{order.order_number}/refund",
                        json={"amount": "31", "reason": "x"})
    assert too_much.status_code == 409 and "30.00" in too_much.json()["detail"]
    repeat = api.post(f"/ops/orders/{order.order_number}/refund",
                      json={"amount": "10.00", "reason": "Sambar was cold"})
    assert repeat.status_code == 409 and "seconds ago" in repeat.json()["detail"]

    rest = api.post(f"/ops/orders/{order.order_number}/refund",
                    json={"reason": "Goodwill"}).json()
    assert rest["refunded"] == "30.00" and rest["payment_status"] == "refunded"
    assert order.stage == "Delivered" and order.refund_reason == "Goodwill"
    assert [r["amount"] for r in order.refunds] == ["10.00", "30.00"]
    # Each refund its own key, so Stripe makes each once and both of them.
    assert len(set(gateway.keys)) == 2 and all(str(order.id) in k for k in gateway.keys)
    assert api.post(f"/ops/orders/{order.order_number}/refund",
                    json={"reason": "again"}).status_code == 409


async def test_refund_needs_a_reason_and_a_delivered_order(api, session, customer, outlet,
                                                           gateway):
    order = await _order(session, customer, outlet)
    assert api.post(f"/ops/orders/{order.order_number}/refund",
                    json={"amount": "5"}).status_code == 422
    early = api.post(f"/ops/orders/{order.order_number}/refund", json={"reason": "x"})
    assert early.status_code == 409 and "/cancel" in early.json()["detail"]
    assert gateway == []


async def test_a_test_payment_is_refunded_on_paper_only(api, session, customer, outlet,
                                                        gateway):
    order = await _order(session, customer, outlet, stage=OrderStage.DELIVERED,
                         test_payment=True)
    body = api.post(f"/ops/orders/{order.order_number}/refund",
                    json={"amount": "5", "reason": "test"}).json()
    assert body["test"] is True and body["refunded"] == "5.00" and gateway == []


async def test_cancel_records_the_reason_and_releases_the_uber_courier(
        api, session, customer, outlet, sender, gateway, monkeypatch):
    cancelled = []

    async def cancel(order):
        cancelled.append(order.uber_delivery_id)
        return True
    monkeypatch.setattr(dispatch, "cancel", cancel)
    order = await _order(session, customer, outlet, uber_delivery_id="del_1",
                         uber_delivery_status="pending")
    body = api.post(f"/ops/orders/{order.order_number}/cancel",
                    json={"reason": "Kitchen closed"}).json()
    assert body["refunded"] and body["cancel_reason"] == "Kitchen closed"
    assert order.stage == "Refunded" and order.refund_reason == "Kitchen closed"
    assert cancelled == ["del_1"]
    again = api.post(f"/ops/orders/{order.order_number}/cancel").json()
    assert again["changed"] is False and len(gateway) == 1


async def test_a_delivered_order_is_not_cancelled(api, session, customer, outlet):
    order = await _order(session, customer, outlet, stage=OrderStage.DELIVERED)
    answer = api.post(f"/ops/orders/{order.order_number}/cancel")
    assert answer.status_code == 409 and "/refund" in answer.json()["detail"]


# --- kitchens and dishes ------------------------------------------------------------------
async def test_a_kitchen_is_paused_and_resumed(api, session, outlet):
    off = api.put("/ops/kitchens/edison/active", json={"is_active": False}).json()
    assert off == {"kitchen_code": "EDISON", "name": "Shero Edison", "is_active": False,
                   "changed": True, "kitchens_taking_orders": 0}
    assert outlet.is_active is False
    on = api.put("/ops/kitchens/EDISON/active", json={"is_active": True}).json()
    assert on["changed"] and on["kitchens_taking_orders"] == 1
    assert api.put("/ops/kitchens/NOPE/active", json={"is_active": True}).status_code == 404


async def test_a_dish_is_switched_off_and_repriced(api, session, menu):
    sku = "chettinad-sambar-drumstick-sambar"
    body = api.put(f"/ops/menu/{sku}", json={"is_available": False, "price": "13.75"}).json()
    assert body["is_available"] is False and body["price"] == "13.75" and body["changed"]
    assert menu[sku].price == Decimal("13.75") and menu[sku].is_available is False
    same = api.put(f"/ops/menu/{sku}", json={"price": 13.75}).json()
    assert same["changed"] is False
    assert api.put(f"/ops/menu/{sku}", json={}).status_code == 422
    assert api.put(f"/ops/menu/{sku}", json={"price": 0}).status_code == 422
    assert api.put("/ops/menu/no-such-dish", json={"price": 1}).status_code == 404


async def test_kitchen_and_dish_switches_need_the_ops_key(session, outlet, monkeypatch):
    monkeypatch.setattr(settings, "ops_api_key", "k")
    app = FastAPI()
    app.include_router(ops.router)
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)
    assert client.put("/ops/kitchens/EDISON/active",
                      json={"is_active": False}).status_code == 401
    assert client.put("/ops/menu/x", json={"price": 1},
                      headers={"X-Ops-Key": "wrong"}).status_code == 401


# --- the status webhook -------------------------------------------------------------------
async def test_every_stage_change_is_queued_only_when_set_up(api, session, customer, outlet,
                                                            monkeypatch):
    order = await _order(session, customer, outlet)
    api.post(f"/ops/orders/{order.order_number}/out-for-delivery")
    assert (await session.execute(select(OpsWebhook))).scalars().all() == []

    monkeypatch.setattr(settings, "ops_webhook_url", "https://them.test/hook")
    monkeypatch.setattr(settings, "ops_webhook_secret", "whsec_test")
    api.post(f"/ops/orders/{order.order_number}/delivered")
    rows = (await session.execute(select(OpsWebhook))).scalars().all()
    assert [(r.event, r.payload["stage"], r.payload["previous_stage"]) for r in rows] == [
        ("order.stage_changed", "Delivered", "Out for Delivery")]


class FakeClient:
    sent: list = []
    status = 200

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, *, content, headers):
        FakeClient.sent.append((url, content, headers))

        class Answer:
            status_code = FakeClient.status
            text = "no"
        return Answer()


async def test_events_are_signed_and_carry_the_order(session, customer, outlet, webhook,
                                                     monkeypatch):
    FakeClient.sent, FakeClient.status = [], 200
    monkeypatch.setattr(ops_webhooks.httpx, "AsyncClient", FakeClient)
    order = await _order(session, customer, outlet)
    from app.services import orders
    orders.set_stage(order, OrderStage.OUT_FOR_DELIVERY)
    await session.flush()
    counts = await ops_webhooks.flush(session)
    assert counts["sent"] == 1
    url, raw, headers = FakeClient.sent[0]
    assert url == "https://them.test/hook" and headers["x-shero-event"] == "order.stage_changed"
    expected = hmac.new(b"whsec_test", f"{headers['x-shero-timestamp']}.".encode() + raw,
                        hashlib.sha256).hexdigest()
    assert headers["x-shero-signature"] == f"sha256={expected}"
    body = json.loads(raw)
    assert body["stage"] == "Out for Delivery" and body["previous_stage"] == "Sent to Kitchen"
    assert body["order"]["number"] == order.order_number and body["business"] == "us"
    assert body["id"] == headers["x-shero-delivery"]


async def test_a_refused_event_holds_the_orders_later_ones(session, customer, outlet, webhook,
                                                           monkeypatch):
    FakeClient.sent, FakeClient.status = [], 410
    monkeypatch.setattr(ops_webhooks.httpx, "AsyncClient", FakeClient)
    order = await _order(session, customer, outlet)
    from app.services import orders
    orders.set_stage(order, OrderStage.OUT_FOR_DELIVERY)
    orders.set_stage(order, OrderStage.DELIVERED)
    await session.flush()
    counts = await ops_webhooks.flush(session)
    assert counts == {"sent": 0, "retry": 0, "failed": 1} and len(FakeClient.sent) == 1
    FakeClient.status = 500
    assert await ops_webhooks.retry_failed(session) == 1


# --- the Uber courier moves the order -----------------------------------------------------
@pytest.fixture
def uber_on(monkeypatch):
    monkeypatch.setattr(settings, "delivery_provider", "uber")


@pytest.mark.parametrize("status,stage,message", [
    ("pickup", "Sent to Kitchen", None),
    ("pickup_complete", "Out for Delivery", "order_out_for_delivery"),
    ("dropoff", "Out for Delivery", "order_out_for_delivery"),
    ("delivered", "Delivered", "order_delivered_v2"),
    ("canceled", "Sent to Kitchen", None),
])
async def test_the_uber_status_moves_the_order(session, customer, outlet, sender, uber_on,
                                               monkeypatch, status, stage, message):
    async def where(delivery_id):
        return uber.Delivery(delivery_id=delivery_id, status=status,
                             tracking_url="https://track.test/1", fee=Decimal("7.50"))
    monkeypatch.setattr(uber, "get_delivery", where)
    order = await _order(session, customer, outlet, uber_delivery_id="del_1",
                         uber_delivery_status="pending",
                         uber_dispatched_at=datetime.now(timezone.utc))
    assert [o.order_number for o in await dispatch.tracked_orders(session)] == [order.order_number]
    await dispatch.track(session, order)
    assert order.stage == stage and order.uber_delivery_status == status
    assert [s[1] for s in sender.sent if s[1] != "document"] == ([message] if message else [])
    if status == "delivered":
        assert order.out_for_delivery_at and order.delivered_at
        assert await dispatch.tracked_orders(session) == []


async def test_a_courier_booked_long_ago_is_left_to_our_team(session, customer, outlet, uber_on,
                                                             monkeypatch):
    monkeypatch.setattr(settings, "uber_dispatch_hours_before", 2.0)
    now = datetime.now(timezone.utc)
    recent = await _order(session, customer, outlet, number="SHO-261203-RECNT",
                          uber_delivery_id="del_r", uber_delivery_status="pending",
                          uber_dispatched_at=now - timedelta(hours=5, minutes=50))
    await _order(session, customer, outlet, number="SHO-261202-OLDER",
                 uber_delivery_id="del_o", uber_delivery_status="pending",
                 uber_dispatched_at=now - timedelta(hours=6, minutes=10))
    assert [o.order_number for o in await dispatch.tracked_orders(session, now)] == [
        recent.order_number]


async def test_no_courier_is_booked_for_a_delivered_or_cancelled_order(session, customer,
                                                                       outlet, uber_on):
    for number, stage in (("SHO-1", OrderStage.DELIVERED), ("SHO-2", OrderStage.CANCELLED)):
        order = await _order(session, customer, outlet, number=number, stage=stage)
        assert await dispatch.dispatch(session, order) is False
        assert "needs no courier" in order.uber_dispatch_error


# --- what the integration API now shows ---------------------------------------------------
async def test_the_order_shows_ppp_courier_refunds_and_kitchen_times(session, customer, outlet,
                                                                     menu):
    now = datetime.now(timezone.utc)
    order = await _order(session, customer, outlet, stage=OrderStage.DELIVERED,
                         uber_delivery_id="del_9", uber_delivery_status="delivered",
                         uber_fee=Decimal("7.50"), uber_tracking_url="https://track.test/9",
                         kitchen_accepted_at=now, preparing_at=now, refund_reason="Cold",
                         refund_amount=Decimal("5"), cancel_reason=None,
                         feedback_received_at=now, feedback_rating="Great")
    body = (await integration.orders_out(session, [order]))[0]
    assert [line["unit_ppp"] for line in body["items"]] == ["8.16", "2.12"]   # 2nd from the menu
    assert body["courier"] == {"provider": "uber", "status": "delivered", "cost": "7.50",
                               "tracking_url": "https://track.test/9", "delivery_id": "del_9"}
    assert body["timeline"]["kitchen_accepted_at"] and body["timeline"]["preparing_at"]
    assert body["refund_amount"] == "5.00" and body["refund_reason"] == "Cold"
    assert body["feedback_at"] and body["customer"]["email"] == "asha@example.com"


def test_the_checkout_email_is_kept_when_we_had_none():
    from app.api.routes.webhooks_stripe import _remember_email
    from app.db.models import Customer

    someone = Customer(whatsapp_number="1", email=None)
    _remember_email(someone, {"customer_details": {"email": "new@example.com"}})
    assert someone.email == "new@example.com"
    _remember_email(someone, {"customer_details": {"email": "other@example.com"}})
    assert someone.email == "new@example.com"


# --- the Settings page's Status webhook card ------------------------------------------------
async def test_the_webhook_card_saves_the_address_and_shows_the_secret_once(
        session, monkeypatch):
    from app.admin import router as admin_router
    from app.admin.deps import require_admin
    from app.core import tenants
    from app.core.config import settings_for
    from app.db.models import AdminUser
    from app.services import settings_store

    us = settings_for(tenants.US)
    monkeypatch.setattr(us, "settings_encryption_key",
                        "kzX0ZqkP8m7G0fq2pX4Q1v9w3Jt6Yb5Hs8Lc2Nd4Re0=")
    monkeypatch.setattr(us, "ops_webhook_url", "")
    monkeypatch.setattr(us, "ops_webhook_secret", "")
    monkeypatch.setattr(settings_store, "_applied", settings_store.tenants.PerTenant(set))
    app = FastAPI()
    app.include_router(admin_router)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    admin = TestClient(app, follow_redirects=False)

    assert "data-ops-webhook-card" in admin.get("/admin/settings").text
    refused = admin.post("/admin/settings/ops-webhook/save", data={"address": "http://x.test"})
    assert refused.status_code == 303 and us.ops_webhook_url == ""
    admin.post("/admin/settings/ops-webhook/save", data={"address": "https://them.test/hook"})
    assert us.ops_webhook_url == "https://them.test/hook"
    made = admin.post("/admin/settings/ops-webhook/secret")
    assert made.status_code == 200 and "data-ops-webhook-new-secret" in made.text
    assert us.ops_webhook_secret.startswith("whsec_") and us.ops_webhook_secret in made.text
    assert us.ops_webhook_secret not in admin.get("/admin/settings").text   # never shown again
    assert ops_webhooks.connected()
    admin.post("/admin/settings/ops-webhook/off")
    assert us.ops_webhook_url == "" and us.ops_webhook_secret == "" and not ops_webhooks.connected()
