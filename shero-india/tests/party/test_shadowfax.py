"""Ready for Shadowfax on a confirmed party order, its status pushes, and the
one webhook URL passing SMO India's own pushes on to Shero-US
(app/party/shadowfax.py, api/routes/webhooks_shadowfax.py)."""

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
from tests.party.test_web import _planned

PAGE = "/dst/admin/party"
TOKEN = "hook-test-000000000000"


@pytest.fixture
def connected(monkeypatch):
    dst = settings_for(tenants.DST)
    monkeypatch.setattr(dst, "shadowfax_token", "sfx-test-000000000000")
    monkeypatch.setattr(dst, "shadowfax_webhook_token", TOKEN)
    monkeypatch.setattr(dst, "shadowfax_forward_url", "https://smo.example/dst/webhooks/shadowfax")
    return dst


class FakeShadowfax:
    def __init__(self, monkeypatch):
        self.created, self.cancelled, self.refuse = [], [], None

        async def create_order(payload):
            if self.refuse:
                raise sfx.ShadowfaxError(self.refuse)
            self.created.append(payload)
            return {"awb_number": f"SF{len(self.created):010d}", "status": "new"}

        async def cancel_order(request_id, remarks=""):
            self.cancelled.append(request_id)
            return {"responseCode": 200}

        async def track(awb):
            return {"order_details": {"status": "ofd"},
                    "tracking_details": [{"location": "CHENNAI HUB"}]}

        for name, fn in (("create_order", create_order), ("cancel_order", cancel_order),
                         ("track", track)):
            monkeypatch.setattr(sfx, name, fn)


async def _paid(session, cfg, client, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    kitchen.phone = "+91 44 2626 0000"
    order.outlet_id, order.outlet_name = kitchen.id, kitchen.name
    assert client.post(f"{PAGE}/order/{order.number}/paid", data={"sure": "1"}).status_code == 303
    assert order.is_paid
    return order


async def test_a_paid_party_order_is_booked_cancelled_and_booked_again(
        session, cfg, rec, client, dishes, kitchen, connected, monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    order = await _paid(session, cfg, client, kitchen)
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "Ready for Shadowfax" in page and "/sfx_ready" in page   # the button's form

    client.post(f"{PAGE}/order/{order.number}/sfx_ready")
    body = fake.created[0]
    assert body["order_details"]["client_order_id"] == order.number
    assert body["order_details"]["payment_mode"] == "prepaid"
    assert body["pickup_details"]["contact"] == "4426260000"
    assert body["pickup_details"]["state"] == "Tamil Nadu"
    assert body["customer_details"]["pincode"] == 600001
    assert body["product_details"][0]["sku_name"].endswith("x 50")
    assert order.courier["awb"] == "SF0000000001"
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "SF0000000001" in page and "/sfx_ready" not in page and "staging" in page

    client.post(f"{PAGE}/order/{order.number}/sfx_ready")              # pressed twice
    assert len(fake.created) == 1

    client.post(f"{PAGE}/order/{order.number}/sfx_check")
    assert order.courier["status"] == "Out for delivery"

    client.post(f"{PAGE}/order/{order.number}/sfx_cancel")
    assert fake.cancelled == ["SF0000000001"] and not order.courier["awb"]
    client.post(f"{PAGE}/order/{order.number}/sfx_ready")
    assert fake.created[1]["order_details"]["client_order_id"] == f"{order.number}-R2"


async def test_an_unpaid_order_has_no_button_and_a_refusal_is_kept(
        session, cfg, rec, client, dishes, kitchen, connected, monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    unpaid = await _planned(session, cfg, client)
    assert "/sfx_ready" not in client.get(f"{PAGE}?order={unpaid.number}").text
    client.post(f"{PAGE}/order/{unpaid.number}/sfx_ready")
    assert fake.created == []

    order = await _paid(session, cfg, client, kitchen)
    fake.refuse = "Invalid Pickup Pincode. Pickup pincode 600040 is not serviceable"
    client.post(f"{PAGE}/order/{order.number}/sfx_ready")
    assert "not serviceable" in order.courier["error"]
    assert "Try again: Ready for Shadowfax" in client.get(f"{PAGE}?order={order.number}").text


async def test_pushes_update_party_orders_and_the_rest_go_to_shero_us(
        session, cfg, rec, client, dishes, kitchen, connected, monkeypatch):
    FakeShadowfax(monkeypatch)
    order = await _paid(session, cfg, client, kitchen)
    client.post(f"{PAGE}/order/{order.number}/sfx_ready")

    sent = []

    def shero_us(request):
        sent.append((str(request.url), request.headers["Authorization"], request.content))
        return httpx.Response(200, json={"status": "updated"})
    real = httpx.AsyncClient
    monkeypatch.setattr(webhooks_shadowfax.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(shero_us), **kw))

    app = FastAPI()
    app.include_router(webhooks_shadowfax.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    hook = TestClient(app)
    url, auth = "/dst/webhooks/shadowfax", {"Authorization": f"Token {TOKEN}"}

    push = {"awb_number": "SF0000000001", "client_order_id": order.number,
            "status_id": "picked", "rider_name": "Ravi", "current_location": "ANNA NAGAR"}
    assert hook.post(url, json=push).status_code == 401
    assert hook.post(url, json=push, headers={"Authorization": "nope"}).status_code == 401
    assert hook.post(url, json=push, headers=auth).json() == {"status": "updated"}
    assert order.courier["status"] == "Picked up" and order.courier["rider"] == "Ravi"
    assert sent == []

    smo = {"awb_number": "SF77", "client_order_id": "DST-261203-ABCDE", "status_id": "ofd"}
    assert hook.post(url, json=smo, headers=auth).json() == {"status": "forwarded (200)"}
    assert sent[0][0] == "https://smo.example/dst/webhooks/shadowfax"
    assert sent[0][1] == f"Token {TOKEN}" and b"DST-261203-ABCDE" in sent[0][2]

    # A forwarded push that comes back is never sent on again (no loop) ...
    again = hook.post(url, json=smo, headers={**auth, "X-Shero-Forwarded": "1"}).json()
    assert again["status"].startswith("not forwarded") and len(sent) == 1
    # ... and the token never goes over plain http.
    monkeypatch.setattr(connected, "shadowfax_forward_url", "http://smo.example/dst/webhooks/shadowfax")
    assert hook.post(url, json=smo, headers=auth).json()["status"].startswith("not forwarded")
    assert len(sent) == 1

    # Shadowfax gives up on the party shipment: the order is free to book again,
    # under a new reference.
    lost = {"awb_number": "SF0000000001", "client_order_id": order.number, "status_id": "rto"}
    assert hook.post(url, json=lost, headers=auth).json() == {"status": "updated"}
    assert not order.courier["assigned"] and order.courier["awb"] is None
    assert order.courier["cancelled"][-1]["awb"] == "SF0000000001"
    assert hook.post(url, json=lost, headers=auth).json() == {"status": "no matching booking"}


async def test_a_shiprocket_rider_blocks_shadowfax_and_pushes_tell_the_customer(
        session, cfg, rec, client, dishes, kitchen, connected, monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    order = await _paid(session, cfg, client, kitchen)

    # Shiprocket has it: no Shadowfax button, and a press is refused.
    order.courier = {"provider": "shiprocket", "assigned": True, "order_id": "9001",
                     "shipment_id": "7001", "awb": "SRQ1"}
    await session.flush()
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "/sfx_ready" not in page and "A Shiprocket rider is booked" in page
    client.post(f"{PAGE}/order/{order.number}/sfx_ready")
    assert fake.created == []

    # Shiprocket cancelled but its order is still open: cancel that first.
    order.courier = {"provider": "shiprocket", "assigned": False, "order_id": "9001"}
    await session.flush()
    assert "Cancel the open Shiprocket order first" in client.get(f"{PAGE}?order={order.number}").text

    order.courier = {}
    await session.flush()
    client.post(f"{PAGE}/order/{order.number}/sfx_ready")
    assert order.courier["assigned"] and order.courier["provider"] == "shadowfax"

    from app.party import shadowfax as party_shadowfax
    push = {"awb_number": order.courier["awb"], "client_order_id": order.number}
    assert await party_shadowfax.apply_push(session, push | {"status_id": "ofd"}) == "updated"
    assert order.fulfilment == "dispatched"
    await party_shadowfax.apply_push(session, push | {"status_id": "delivered"})
    assert order.fulfilment == "delivered" and order.delivered_at is not None
    await party_shadowfax.apply_push(session, push | {"status_id": "delivered"})   # repeated: no-op
    assert order.fulfilment == "delivered"


async def test_shiprocket_follow_up_job_skips_shadowfax_bookings(
        session, cfg, rec, client, dishes, kitchen, connected, monkeypatch):
    from app.party import delivery
    FakeShadowfax(monkeypatch)
    order = await _paid(session, cfg, client, kitchen)
    client.post(f"{PAGE}/order/{order.number}/sfx_ready")
    checked = []

    async def check(session, o, cfg):
        checked.append(o.number)
        return delivery.Result(True, "")
    monkeypatch.setattr(delivery, "enabled", lambda: True)
    monkeypatch.setattr(delivery, "check", check)
    await delivery.run(session)
    assert checked == []
