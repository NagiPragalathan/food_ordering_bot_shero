"""Party Orders' Shiprocket riders: booked for a paid order from its kitchen to
the customer's map pin, followed to the door (Out for delivery, Delivered,
each told to the customer), cancelled and booked again. Never the real
Shiprocket: a fake one records what would have been sent."""

from __future__ import annotations

import pytest

from app.integrations.shiprocket import client as sr
from app.party import delivery
from app.party import content as c
from tests.party.conftest import NUMBER
from tests.party.test_web import _planned

PAGE = "/dst/admin/party"
PIN = (13.09, 80.22)
BOOKED = {"awb_assign_status": 1,
          "response": {"data": {"awb_code": "SRQ123", "courier_name": "Shiprocket Quick"}}}


def _track(status: str) -> dict:
    return {"tracking_data": {
        "track_url": "https://shiprocket.co/tracking/SRQ123",
        "shipment_track": [{"current_status": status, "awb_code": "SRQ123",
                            "courier_name": "Shiprocket Quick",
                            "courier_agent_details": {"name": "Ravi", "mobile": "9800000000"}}]}}


class FakeShiprocket:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.assigned: list[tuple] = []
        self.cancelled: list[str] = []
        self.pickups: list[dict] = []
        self.assign = dict(BOOKED)
        self.rates = [{"id": None, "name": "Shiprocket Quick", "rate": 65.0}]
        self.track = _track("Pickup Scheduled")


@pytest.fixture
def connected(monkeypatch, india):
    """India's business with a Shiprocket API user (never a real one)."""
    monkeypatch.setattr(india, "shiprocket_email", "bot@shero.test")
    monkeypatch.setattr(india, "shiprocket_password", "not-a-real-password")
    monkeypatch.setattr(sr, "_tokens", {})
    return india


@pytest.fixture
def shiprocket(monkeypatch, connected):
    fake = FakeShiprocket()

    async def create_order(payload):
        fake.created.append(payload)
        n = len(fake.created)
        return {"order_id": 9000 + n, "shipment_id": 7000 + n, "status": "NEW"}

    async def hyperlocal_rates(**kw):
        return fake.rates

    async def assign_rider(shipment_id, courier_id=None):
        fake.assigned.append((shipment_id, courier_id))
        return fake.assign

    async def cancel_order(order_id):
        fake.cancelled.append(str(order_id))
        return {"message": "Order cancelled successfully."}

    async def add_pickup(payload):
        fake.pickups.append(payload)
        return {"success": True}

    async def pickup_locations():
        return [p["pickup_location"] for p in fake.pickups]

    async def track_shipment(shipment_id):
        return fake.track

    for name, fn in (("create_order", create_order), ("hyperlocal_rates", hyperlocal_rates),
                     ("assign_rider", assign_rider), ("cancel_order", cancel_order),
                     ("add_pickup", add_pickup), ("pickup_locations", pickup_locations),
                     ("track_shipment", track_shipment)):
        monkeypatch.setattr(sr, name, fn)
    return fake


async def _paid(session, cfg, client):
    """A paid party order: 50 Chicken Biryani for 600001, its pin on the map."""
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    order.latitude, order.longitude = PIN
    assert order.is_paid
    return order


async def test_a_paid_order_gets_a_rider_from_its_kitchen_to_the_pin(
        session, cfg, rec, client, dishes, kitchen, shiprocket):
    order = await _paid(session, cfg, client)
    book = f"{PAGE}/order/{order.number}/rider_book"
    assert client.post(book, data={"weight": "8"}).status_code == 303
    assert shiprocket.created == []                                  # the box was not ticked

    rec.clear()
    client.post(book, data={"weight": "8", "sure": "1"})
    [sent] = shiprocket.created
    assert sent["order_id"] == order.number and sent["shipping_method"] == "HL"
    assert sent["payment_method"] == "Prepaid" and sent["weight"] == 8.0
    # The kitchen's pickup location, made from its own record on the first booking.
    assert sent["pickup_location"] == kitchen.shiprocket_pickup == "DST CHN1"
    assert shiprocket.pickups[0]["pin_code"] == "600040"
    assert (sent["latitude"], sent["longitude"]) == PIN
    assert sent["billing_phone"] == NUMBER[-10:] and sent["billing_pincode"] == "600001"
    assert sent["order_items"][0]["units"] == 50 and sent["billing_city"] == "Chennai"
    assert shiprocket.assigned == [("7001", None)]

    assert delivery.booked(order) and order.courier["awb"] == "SRQ123"
    assert order.courier["tracking_url"] == "https://shiprocket.co/tracking/SRQ123"
    assert order.courier["booked_by"] == "Ops"
    # The rider comes for packed food: the customer is told so.
    assert order.fulfilment == "packed" and "packed and ready" in rec.last()[1]

    page = client.get(f"{PAGE}?order={order.number}").text
    assert "Shiprocket rider" in page and "SRQ123" in page
    assert "Book a Shiprocket rider" not in page and "Cancel booking" in page

    client.post(book, data={"weight": "8", "sure": "1"})              # pressed again
    assert len(shiprocket.created) == 1 and len(shiprocket.assigned) == 1


async def test_the_rider_is_followed_to_the_door(session, cfg, rec, client, dishes, kitchen,
                                                 shiprocket):
    order = await _paid(session, cfg, client)
    assert (await delivery.book(session, order, cfg, weight=8, by="Ops")).ok
    rec.clear()
    assert await delivery.run(session) == 1 and rec.to_customer() == []      # not picked up yet

    shiprocket.track = _track("PICKED UP")
    assert await delivery.run(session) == 1
    assert order.fulfilment == "dispatched" and order.courier["rider"] == "Ravi 9800000000"
    body = rec.last()[1]
    assert "on the way" in body and "https://shiprocket.co/tracking/SRQ123" in body
    rec.clear()
    await delivery.run(session)
    assert rec.to_customer() == []                                           # told once

    shiprocket.track = _track("DELIVERED")
    await delivery.run(session)
    assert order.fulfilment == "delivered" and order.stage == c.DELIVERED
    assert order.step == c.FEEDBACK and "How was your party order" in rec.last()[1]
    assert await delivery.run(session) == 0                                  # done with it


async def test_no_rider_without_payment_a_pin_or_a_weight_a_rider_carries(
        session, cfg, rec, client, dishes, kitchen, shiprocket):
    order = await _planned(session, cfg, client)
    assert "not paid" in (await delivery.book(session, order, cfg, weight=8, by="Ops")).message
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    order.latitude = order.longitude = None
    assert "map pin" in (await delivery.book(session, order, cfg, weight=8, by="Ops")).message
    order.latitude, order.longitude = PIN
    assert "20 kg" in (await delivery.book(session, order, cfg, weight=35, by="Ops")).message
    assert shiprocket.created == []


async def test_a_failed_booking_is_pressed_again_and_a_cancelled_one_booked_anew(
        session, cfg, rec, client, dishes, kitchen, shiprocket):
    order = await _paid(session, cfg, client)
    shiprocket.assign = {"awb_assign_status": 0, "message": "no riders nearby"}
    failed = await delivery.book(session, order, cfg, weight=8, by="Ops")
    assert not failed.ok and "no riders nearby" in failed.message
    assert not delivery.booked(order) and order.courier["error"] == "no riders nearby"
    assert order.fulfilment is None                                 # nobody was told anything

    shiprocket.assign = dict(BOOKED)
    assert (await delivery.book(session, order, cfg, weight=8, by="Ops")).ok
    assert len(shiprocket.created) == 1                             # the same Shiprocket order

    assert (await delivery.cancel(session, order, by="Ops")).ok
    assert shiprocket.cancelled == ["9001"] and delivery.can_book(order)
    assert order.courier["cancelled"][0]["awb"] == "SRQ123"
    assert (await delivery.book(session, order, cfg, weight=8, by="Ops")).ok
    assert shiprocket.created[-1]["order_id"] == f"{order.number}-2"


async def test_without_a_shiprocket_user_nothing_books(session, cfg, rec, client, dishes,
                                                       kitchen, monkeypatch, india):
    monkeypatch.setattr(india, "shiprocket_email", "")
    order = await _paid(session, cfg, client)
    assert not delivery.enabled()
    assert "not connected" in (await delivery.book(session, order, cfg, by="Ops")).message
    assert await delivery.run(session) == 0
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "Shiprocket is not connected on this bot" in page


@pytest.mark.parametrize("status,update", [
    ("PICKED UP", "dispatched"), ("Out For Delivery", "dispatched"), ("IN TRANSIT", "dispatched"),
    ("DELIVERED", "delivered"), ("UNDELIVERED", ""), ("RTO DELIVERED", ""),
    ("CANCELED", "cancelled"), ("Pickup Scheduled", ""), ("Out For Pickup", ""), ("", ""),
    ("REACHED PICKUP", ""), ("Reached at destination hub", "dispatched"),
    ("REACHED BACK AT SELLER CITY", "")])
def test_shiprocket_statuses_as_the_customers_updates(status, update):
    assert delivery.phase(status) == update
