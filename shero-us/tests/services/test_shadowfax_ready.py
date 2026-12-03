"""SMO India's second rider partner: Mark ready: Shadowfax books a forward
order beside Shiprocket's button, status pushes update it, and SMO US never
sees it (services/shadowfax_booking.py, integrations/shadowfax/client.py,
api/routes/webhooks_shadowfax.py)."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import webhooks_shadowfax
from app.core import tenants
from app.core.config import settings_for
from app.db.session import get_session
from app.integrations.shadowfax import client as sfx
from app.services import order_updates, shadowfax_booking, shiprocket_booking
from tests.services.test_shiprocket_ready import (  # noqa: F401 - fixtures
    FakeShiprocket, _admin, _order, connected, kitchen,
)

TOKEN = "hook-test-000000000000"


@pytest.fixture
def both(connected, monkeypatch):
    """SMO India with Shiprocket and Shadowfax connected (no network)."""
    monkeypatch.setattr(connected, "shadowfax_token", "sfx-test-000000000000")
    monkeypatch.setattr(connected, "shadowfax_webhook_token", TOKEN)
    return connected


class FakeShadowfax:
    def __init__(self, monkeypatch):
        self.created, self.cancelled, self.refuse = [], [], None

        async def create_order(payload):
            if self.refuse:
                raise sfx.ShadowfaxError(self.refuse)
            self.created.append(payload)
            return {"id": 1, "awb_number": f"SF{len(self.created):010d}", "status": "new",
                    "promised_delivery_date": "2026-12-04"}

        async def cancel_order(request_id, remarks=""):
            self.cancelled.append(request_id)
            return {"responseMsg": "Request has been marked as cancelled", "responseCode": 200}

        async def track(awb):
            return {"message": "Success", "order_details": {"awb_number": awb, "status": "ofd"},
                    "tracking_details": [{"status_id": "ofd", "location": "CHENNAI HUB"}]}

        for name, fn in (("create_order", create_order), ("cancel_order", cancel_order),
                         ("track", track)):
            monkeypatch.setattr(sfx, name, fn)


async def test_the_order_goes_to_shadowfax_from_the_kitchen_to_the_customer(
        session, customer, kitchen, both, monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    kitchen.kitchen_whatsapp = "919840011111"
    order = await _order(session, customer, kitchen)
    result = await order_updates.mark_ready(session, order, "shadowfax")
    assert result.ok and "SF0000000001" in result.message and "Staging" in result.message
    body = fake.created[0]
    assert body["order_type"] == "marketplace"
    assert body["order_details"] == {"client_order_id": order.order_number, "product_value": 261.5,
                                     "payment_mode": "prepaid", "cod_amount": 0,
                                     "order_service": "Regular"}
    assert body["pickup_details"]["contact"] == "9840011111"
    assert body["pickup_details"]["pincode"] == 600040 and body["pickup_details"]["state"] == "Tamil Nadu"
    assert body["return_details"]["return_type"] == "seller"
    assert body["customer_details"]["contact"] == "9840012345"
    assert body["customer_details"]["latitude"] == 13.085
    assert [p["price"] for p in body["product_details"]] == [120.0, 110.0]
    assert order.courier["provider"] == "shadowfax" and order.courier["assigned"]
    assert order.ready_at is not None

    # Booked once: neither partner books it again.
    assert (await order_updates.mark_ready(session, order, "shadowfax")).ok
    shiprocket = await shiprocket_booking.mark_ready(session, order)
    assert "already has" in shiprocket.message and len(fake.created) == 1


async def test_a_refusal_is_kept_and_pressing_again_books(session, customer, kitchen, both,
                                                          monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    kitchen.phone = "+91 44 2626 0000"
    order = await _order(session, customer, kitchen)
    fake.refuse = "Invalid Pickup Pincode. Pickup pincode 600040 is not serviceable"
    failed = await shadowfax_booking.mark_ready(session, order)
    assert not failed.ok and "not serviceable" in failed.message
    assert order.courier["error"].startswith("Invalid Pickup") and not order.courier.get("assigned")
    fake.refuse = None
    assert (await shadowfax_booking.mark_ready(session, order)).ok
    assert order.courier["error"] is None


async def test_cancel_then_book_again_with_a_new_client_order_id(session, customer, kitchen, both,
                                                                 monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    kitchen.phone = "4426260000"
    order = await _order(session, customer, kitchen)
    await shadowfax_booking.mark_ready(session, order)
    cancelled = await shadowfax_booking.cancel_booking(session, order)
    assert cancelled.ok and fake.cancelled == ["SF0000000001"] and not order.courier["assigned"]
    await shadowfax_booking.mark_ready(session, order)
    assert fake.created[1]["order_details"]["client_order_id"] == f"{order.order_number}-R2"
    assert shadowfax_booking.order_number_of(f"{order.order_number.lower()}-r2") == order.order_number


async def test_pushes_update_the_booking_and_need_the_token(session, customer, kitchen, both,
                                                            monkeypatch):
    FakeShadowfax(monkeypatch)
    kitchen.phone = "4426260000"
    order = await _order(session, customer, kitchen)
    await shadowfax_booking.mark_ready(session, order)
    app = FastAPI()
    app.include_router(webhooks_shadowfax.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)
    push = {"awb_number": "SF0000000001", "client_order_id": order.order_number,
            "status_id": "picked", "status": "Picked", "current_location": "ANNA NAGAR",
            "rider_name": "Ravi", "rider_contact": "9000000000"}
    url = "/dst/webhooks/shadowfax"
    assert client.post(url, json=push).status_code == 401
    assert client.post(url, json=push, headers={"Authorization": "Token wrong"}).status_code == 401
    for header in (TOKEN, f"Token {TOKEN}", f"Bearer {TOKEN}"):
        answer = client.post(url, json=push, headers={"Authorization": header})
        assert answer.status_code == 200 and answer.json() == {"status": "updated"}
    assert order.courier["status"] == "Picked up" and order.courier["location"] == "ANNA NAGAR"
    assert order.courier["rider"] == "Ravi · 9000000000"
    stray = dict(push, awb_number="SF999", client_order_id="DST-NOPE")
    assert client.post(url, json=stray, headers={"Authorization": TOKEN}).json() == {
        "status": "no matching booking"}
    # SMO US has no Shadowfax: the same push there is refused.
    assert client.post("/webhooks/shadowfax", json=push,
                       headers={"Authorization": TOKEN}).status_code == 401


async def test_check_rider_reads_shadowfax_tracking(session, customer, kitchen, both, monkeypatch):
    FakeShadowfax(monkeypatch)
    kitchen.phone = "4426260000"
    order = await _order(session, customer, kitchen)
    await shadowfax_booking.mark_ready(session, order)
    result = await shadowfax_booking.check_rider(session, order)
    assert result.ok and "Out for delivery" in result.message and "CHENNAI HUB" in result.message


async def test_the_pages_show_both_buttons_and_book_the_one_pressed(session, customer, kitchen,
                                                                    both, monkeypatch):
    FakeShiprocket(monkeypatch)
    fake = FakeShadowfax(monkeypatch)
    kitchen.phone = "4426260000"
    order = await _order(session, customer, kitchen)
    client = _admin(session)
    for url in ("/dst/admin/orders", "/dst/admin/deliveries"):
        page = client.get(url).text
        assert 'aria-label="Mark ready: Shiprocket"' in page, url
        assert 'aria-label="Mark ready: Shadowfax"' in page, url
        assert 'name="partner" value="shadowfax"' in page

    done = client.post(f"/dst/admin/orders/{order.order_number}/ready",
                       data={"partner": "shadowfax", "back": "http://testserver/dst/admin/orders"},
                       follow_redirects=False)
    assert done.status_code in (302, 303) and len(fake.created) == 1
    page = client.get("/dst/admin/orders").text
    assert "Shadowfax rider" in page and "SF0000000001" in page and "Mark ready:" not in page

    client.post(f"/dst/admin/orders/{order.order_number}/rider/cancel",
                data={"back": "http://testserver/dst/admin/orders"})
    assert fake.cancelled == ["SF0000000001"]
    assert "Last Shadowfax booking cancelled" in client.get("/dst/admin/orders").text


async def test_smo_us_never_offers_shadowfax(session, customer, kitchen, monkeypatch):
    us = settings_for(tenants.US)
    monkeypatch.setattr(us, "shadowfax_token", "sfx-test-000000000000")
    monkeypatch.setattr(us, "delivery_provider", "own")
    with tenants.use(tenants.US):
        assert not shadowfax_booking.enabled()
    page = _admin(session).get("/admin/orders").text
    assert "Shadowfax" not in page


async def test_a_failure_answered_with_200_is_a_refusal(both, monkeypatch):
    def reply(request):
        assert request.headers["Authorization"] == "Token sfx-test-000000000000"
        return httpx.Response(200, json={"message": "Failure", "errors": {"pincode": ["bad"]}})
    transport = httpx.MockTransport(reply)
    real = httpx.AsyncClient
    monkeypatch.setattr(sfx.httpx, "AsyncClient",
                        lambda **kw: real(transport=transport, **kw))
    with pytest.raises(sfx.ShadowfaxError, match="pincode: bad"):
        await sfx.create_order({})


async def test_a_shipment_shadowfax_gives_up_on_frees_the_order(session, customer, kitchen, both,
                                                                monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    kitchen.phone = "4426260000"
    order = await _order(session, customer, kitchen)
    await shadowfax_booking.mark_ready(session, order)
    result = await shadowfax_booking.apply_push(session, {
        "awb_number": "SF0000000001", "client_order_id": order.order_number, "status_id": "lost"})
    assert result == "updated"
    assert not order.courier["assigned"] and order.courier["awb"] is None
    assert "Lost" in order.courier["error"]
    assert shiprocket_booking.can_mark_ready(order)            # Mark ready shows again
    # The same push again changes nothing; booking again takes a new reference.
    assert await shadowfax_booking.apply_push(session, {
        "awb_number": "SF0000000001", "client_order_id": order.order_number,
        "status_id": "lost"}) == "no matching booking"
    assert (await shadowfax_booking.mark_ready(session, order)).ok
    assert fake.created[-1]["order_details"]["client_order_id"] == f"{order.order_number}-R2"


async def test_shadowfax_waits_while_a_shiprocket_order_is_open(session, customer, kitchen, both,
                                                                monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    kitchen.phone = "4426260000"
    order = await _order(session, customer, kitchen)
    # Shiprocket made its order, then could not assign a rider.
    order.courier = {"provider": "shiprocket", "assigned": False, "order_id": "9001"}
    result = await order_updates.mark_ready(session, order, "shadowfax")
    assert not result.ok and "still has a Shiprocket order (9001)" in result.message
    assert fake.created == [] and order.courier["provider"] == "shiprocket"


async def test_the_shiprocket_button_never_books_shadowfax(session, customer, kitchen, both,
                                                           monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    monkeypatch.setattr(both, "shiprocket_email", "")             # Shiprocket not connected
    kitchen.phone = "4426260000"
    order = await _order(session, customer, kitchen)
    result = await order_updates.mark_ready(session, order, "shiprocket")
    assert not result.ok and "Shiprocket is not connected" in result.message
    assert fake.created == []
