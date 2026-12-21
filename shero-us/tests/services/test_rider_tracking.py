"""Track rider (services/rider_tracking.py, admin Orders -> Track rider): the
rider live on its own page, read from Shiprocket's tracking as Shiprocket
really answers it (keyed by the shipment id), or from Shadowfax's. Asking is
read-only; the partners are never called (their API calls are replaced)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.db.models import OrderStage
from app.integrations.shadowfax import client as sfx
from app.integrations.shiprocket import client as sr
from app.services import rider_tracking, shiprocket_booking
from tests.services.test_shiprocket_ready import (  # noqa: F401 - fixtures
    FakeShiprocket, _admin, _order, connected, kitchen,
)

# Shiprocket's answer for a cancelled Shiprocket Quick shipment, as it came on
# 4 Dec 2026 (shipment id as the key; the AWB was never assigned).
CANCELLED = {"1776737163": {"tracking_data": {
    "track_status": 1, "shipment_status": 8,
    "shipment_track": [{"id": 0, "awb_code": "", "current_status": "", "current_status_id": 0,
                        "courier_agent_details": None, "courier_name": "", "edd": None}],
    "shipment_track_activities": None, "track_url": "", "error": "Ohh! This AWB has been cancelled."}}}


def on_the_way(shipment_id="7001"):
    return {shipment_id: {"tracking_data": {
        "track_status": 1, "shipment_status": 17, "etd": "2026-12-04 13:10:00",
        "track_url": "https://shiprocket.co/tracking/SRQ123",
        "shipment_track": [{"awb_code": "SRQ123", "courier_name": "Shiprocket Quick",
                            "current_status": "OUT FOR DELIVERY", "current_status_id": 17,
                            "pickup_date": "2026-12-04 12:40:00",
                            "courier_agent_details": {"name": "Ravi K", "mobile": "9840011111",
                                                      "lat": "13.0901", "long": "80.2150"}}],
        "shipment_track_activities": [
            {"date": "2026-12-04 12:20:00", "status": "RIDER ASSIGNED", "activity": "Rider assigned",
             "location": "Chennai"},
            {"date": "2026-12-04 12:40:00", "status": "PICKED UP", "activity": "Picked up from the kitchen",
             "location": "Anna Nagar"},
            {"date": "2026-12-04 12:55:00", "status": "OUT FOR DELIVERY", "activity": "On the way",
             "location": "Anna Nagar"}]}}}


def test_shiprockets_answer_is_read_under_its_shipment_id():
    track = sr.tracking(on_the_way())
    assert track["status"] == "OUT FOR DELIVERY" and track["awb"] == "SRQ123"
    assert (track["rider_name"], track["rider_phone"]) == ("Ravi K", "9840011111")
    assert (track["rider_lat"], track["rider_lng"]) == (13.0901, 80.215)
    assert track["url"] == "https://shiprocket.co/tracking/SRQ123"
    assert [e["status"] for e in track["events"]] == ["OUT FOR DELIVERY", "PICKED UP", "RIDER ASSIGNED"]
    assert track["events"][1]["detail"] == "Picked up from the kitchen" and not track["cancelled"]

    gone = sr.tracking(CANCELLED)
    assert gone["cancelled"] and gone["status"] == "Cancelled" and gone["events"] == []
    assert gone["error"] == "Ohh! This AWB has been cancelled."
    # The unwrapped shape and a list still read the same.
    assert sr.tracking(on_the_way()["7001"])["awb"] == "SRQ123"
    assert sr._one_shipment([on_the_way()["7001"]]) == on_the_way()["7001"]


async def _booked(session, customer, kitchen, monkeypatch):
    FakeShiprocket(monkeypatch)
    order = await _order(session, customer, kitchen)
    assert (await shiprocket_booking.mark_ready(session, order)).ok
    return order


async def test_a_check_keeps_the_rider_and_the_events(session, customer, kitchen, connected,
                                                     monkeypatch):
    order = await _booked(session, customer, kitchen, monkeypatch)
    asked = []

    async def track(shipment_id):
        asked.append(shipment_id)
        return on_the_way(str(shipment_id))
    monkeypatch.setattr(sr, "track_shipment", track)

    result = await rider_tracking.refresh(session, order)
    assert result.ok and asked == ["7001"]
    info = order.courier
    assert info["status"] == "OUT FOR DELIVERY" and info["rider_phone"] == "9840011111"
    assert len(info["events"]) == 3 and info["assigned"]
    assert rider_tracking.step(order) == rider_tracking.ON_THE_WAY
    # Asked a moment ago: not asked again unless Refresh now.
    assert await rider_tracking.refresh(session, order) is None
    assert (await rider_tracking.refresh(session, order, force=True)).ok and len(asked) == 2

    page = rider_tracking.view(order, kitchen, customer)
    assert page["rider_call"] == "tel:9840011111" and page["rider_on_map"]
    assert "marker=13.090100%2C80.215000" in page["map_url"]
    assert page["dashboard_url"] == "https://app.shiprocket.in/seller/orders/details/9001"
    assert page["directions_url"].startswith("https://www.google.com/maps/dir/?api=1")
    assert not page["finished"] and page["can_cancel"]


async def test_shiprocket_cancelling_it_frees_the_order_to_book_again(session, customer, kitchen,
                                                                     connected, monkeypatch):
    order = await _booked(session, customer, kitchen, monkeypatch)

    async def track(shipment_id):
        return CANCELLED
    monkeypatch.setattr(sr, "track_shipment", track)
    result = await shiprocket_booking.check_rider(session, order)
    assert result.ok and "Shiprocket cancelled this booking" in result.message
    info = order.courier
    assert not info["assigned"] and info["status"] == "Cancelled on Shiprocket"
    assert info["cancelled"][-1]["by"] == "Shiprocket" and info["cancelled"][-1]["shipment_id"] == "7001"
    assert shiprocket_booking.can_mark_ready(order)
    assert rider_tracking.finished(order) and rider_tracking.step(order) == -1


async def test_a_failed_check_is_said_and_kept(session, customer, kitchen, connected, monkeypatch):
    order = await _booked(session, customer, kitchen, monkeypatch)

    async def down(shipment_id):
        raise sr.ShiprocketError("Shiprocket answered 502")
    monkeypatch.setattr(sr, "track_shipment", down)
    result = await rider_tracking.refresh(session, order, force=True)
    assert not result.ok and order.courier["check_error"] == "Shiprocket answered 502"
    assert order.courier["assigned"]                       # nothing else changes


def test_the_steps_follow_the_partners_words():
    from app.db.models import Order

    def at(status, **extra):
        return Order(order_number="X", stage=str(OrderStage.SENT_TO_KITCHEN),
                     courier={"assigned": True, "status": status, **extra})

    assert rider_tracking.step(at("Assigning a rider")) == rider_tracking.BOOKED
    assert rider_tracking.step(at("Rider assigned", awb="1")) == rider_tracking.ASSIGNED
    assert rider_tracking.step(at("OUT FOR PICKUP")) == rider_tracking.ASSIGNED
    assert rider_tracking.step(at("PICKED UP")) == rider_tracking.PICKED_UP
    assert rider_tracking.step(at("Out for delivery")) == rider_tracking.ON_THE_WAY
    assert rider_tracking.step(at("DELIVERED")) == rider_tracking.DELIVERED
    assert rider_tracking.step(at("UNDELIVERED")) != rider_tracking.DELIVERED
    assert rider_tracking.step(Order(order_number="X", stage=str(OrderStage.SENT_TO_KITCHEN),
                                     courier={})) == -1


async def test_shadowfax_is_tracked_the_same_way(session, customer, kitchen, connected, monkeypatch):
    order = await _order(session, customer, kitchen)
    order.courier = {"provider": "shadowfax", "assigned": True, "awb": "SF123", "status": "Booked",
                     "courier_name": "Shadowfax"}
    await session.flush()

    async def track(awb):
        return {"order_details": {"status": "picked", "status_display": "Picked",
                                  "rider_name": "Mani", "rider_contact": "9840022222"},
                "tracking_details": [
                    {"status": "Assigned", "status_id": "assigned_for_seller_pickup",
                     "created": "2026-12-04T12:10:00+05:30", "location": "Anna Nagar"},
                    {"status": "Picked", "status_id": "picked", "created": "2026-12-04T12:30:00+05:30",
                     "location": "Anna Nagar", "remarks": "Collected"}]}
    monkeypatch.setattr(sfx, "track", track)
    result = await rider_tracking.refresh(session, order)
    assert result.ok
    page = rider_tracking.view(order, kitchen, customer)
    assert page["partner_name"] == "Shadowfax" and page["status"] == "Picked up"
    assert page["events"][0]["when"] == "04 Dec, 12:30 PM"          # its own zone, as given
    assert page["rider_name"] == "Mani" and page["rider_call"] == "tel:9840022222"
    assert [e["status"] for e in page["events"]] == ["Picked", "Assigned"]
    assert page["step"] == rider_tracking.PICKED_UP and page["dashboard_url"] is None


async def test_the_page_opens_from_the_orders_page_and_refreshes(session, customer, kitchen, connected,
                                                               monkeypatch):
    order = await _booked(session, customer, kitchen, monkeypatch)

    async def track(shipment_id):
        return on_the_way(str(shipment_id))
    monkeypatch.setattr(sr, "track_shipment", track)
    client = _admin(session)
    orders = client.get("/dst/admin/orders").text
    assert "Track rider" in orders and f"/dst/admin/orders/{order.order_number}/tracking?back=" in orders

    page = client.get(f"/dst/admin/orders/{order.order_number}/tracking",
                      params={"back": "http://testserver/dst/admin/deliveries"})
    assert page.status_code == 200
    html = page.text
    assert "Out for delivery" in html and "Ravi K" in html and 'href="tel:9840011111"' in html
    assert "04 Dec, 12:55 PM" in html and "04 Dec, 1:10 PM" in html   # Shiprocket's own clock
    assert "Live · checks every 30 s" in html and "Picked up from the kitchen" in html
    assert "openstreetmap.org/export/embed.html" in html and "shiprocket.co/tracking/SRQ123" in html
    assert 'href="http://testserver/dst/admin/deliveries"' in html            # Back
    assert f"/dst/admin/orders/{order.order_number}/tracking/live?back=" in html

    live = client.get(f"/dst/admin/orders/{order.order_number}/tracking/live", params={"now": 1})
    assert live.status_code == 200 and "data-rider-fragment" in live.text
    assert "<html" not in live.text.lower()

    # An older page's Check rider button opens the same page.
    old = client.post(f"/dst/admin/orders/{order.order_number}/rider",
                      data={"back": "http://testserver/dst/admin/orders"}, follow_redirects=False)
    assert old.status_code in (302, 303)
    assert f"/dst/admin/orders/{order.order_number}/tracking?back=" in old.headers["location"]

    # Never another site as Back.
    away = client.get(f"/dst/admin/orders/{order.order_number}/tracking",
                      params={"back": "https://evil.example/x"})
    assert "evil.example" not in away.text


async def test_without_a_rider_the_page_says_so(session, customer, kitchen, connected, monkeypatch):
    order = await _order(session, customer, kitchen)
    order.courier = {"provider": "shiprocket", "assigned": False, "status": "Cancelled on Shiprocket",
                     "cancelled": [{"courier_name": "Shiprocket Quick", "by": "Shiprocket",
                                    "reason": "Ohh! This AWB has been cancelled.",
                                    "at": datetime.now(timezone.utc).isoformat()}]}
    await session.flush()
    html = _admin(session).get(f"/dst/admin/orders/{order.order_number}/tracking").text
    assert "No Shiprocket rider is booked" in html and "This AWB has been cancelled" in html
    assert "Live · checks" not in html and 'data-live="0"' in html


def test_fresh_means_twenty_seconds():
    from app.db.models import Order

    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    order = Order(order_number="X", courier={"checked_at": (now - timedelta(seconds=5)).isoformat()})
    assert not rider_tracking.stale(order, now)
    order.courier = {"checked_at": (now - timedelta(seconds=25)).isoformat()}
    assert rider_tracking.stale(order, now)


def delivered(shipment_id="7001"):
    answer = on_the_way(shipment_id)
    track = answer[shipment_id]["tracking_data"]["shipment_track"][0]
    track.update(current_status="DELIVERED", current_status_id=7, delivered_date="2026-12-04 13:12:00")
    return answer


async def test_shiprocket_delivered_moves_the_order_to_delivered(session, customer, kitchen,
                                                                connected, monkeypatch):
    """The dashboard showed Shiprocket's Delivered on the Track rider page while
    the order sat at Sent to Kitchen: a delivered answer now moves it on."""
    order = await _booked(session, customer, kitchen, monkeypatch)
    sent = []

    async def told(session_, order_):
        sent.append(order_.order_number)
        return True
    monkeypatch.setattr("app.services.order_updates.notify_delivered", told)

    async def on_way(shipment_id):
        return on_the_way(str(shipment_id))
    monkeypatch.setattr(sr, "track_shipment", on_way)
    await rider_tracking.refresh(session, order, force=True)
    assert order.stage != str(OrderStage.DELIVERED)            # on the way: not yet

    async def done(shipment_id):
        return delivered(str(shipment_id))
    monkeypatch.setattr(sr, "track_shipment", done)
    await rider_tracking.refresh(session, order, force=True)
    assert order.stage == str(OrderStage.DELIVERED) and order.delivered_at is not None
    assert sent == [order.order_number]                        # the customer's message, once
    assert await rider_tracking.refresh(session, order, force=True) is None   # nothing left to watch


async def test_an_old_delivered_order_moves_without_a_late_message(session, customer, kitchen,
                                                                  connected, monkeypatch):
    """An order delivered days before this check existed moves to Delivered
    quietly: no "delivered" WhatsApp days late, but Zoho is still told."""
    order = await _booked(session, customer, kitchen, monkeypatch)
    order.ready_at = datetime.now(timezone.utc) - timedelta(days=2)
    sent, zoho = [], []

    async def told(session_, order_):
        sent.append(order_.order_number)
        return True
    monkeypatch.setattr("app.services.order_updates.notify_delivered", told)

    async def pushed(order_, stage, **_):
        zoho.append(stage)
    monkeypatch.setattr("app.services.crm_sync.push_order_stage", pushed)

    async def done(shipment_id):
        return delivered(str(shipment_id))
    monkeypatch.setattr(sr, "track_shipment", done)
    await rider_tracking.refresh(session, order, force=True)
    assert order.stage == str(OrderStage.DELIVERED) and order.delivered_at is not None
    assert sent == []
    assert zoho == [OrderStage.DELIVERED]


def test_undelivered_is_not_delivered():
    assert not shiprocket_booking.is_delivered({"status": "UNDELIVERED", "status_code": 21})
    assert shiprocket_booking.is_delivered({"status": "Delivered", "status_code": None})
    assert not shiprocket_booking.is_delivered({"status": "DELIVERED", "cancelled": True})


async def test_the_job_checks_booked_orders_without_anyone_opening_the_page(
        session, customer, kitchen, connected, monkeypatch):
    from contextlib import asynccontextmanager

    from app.workers import jobs

    order = await _booked(session, customer, kitchen, monkeypatch)

    @asynccontextmanager
    async def same_session():
        yield session
    monkeypatch.setattr(jobs, "session_scope", same_session)
    monkeypatch.setattr("app.services.order_updates.notify_delivered",
                        lambda *a, **k: _true())

    async def done(shipment_id):
        return delivered(str(shipment_id))
    monkeypatch.setattr(sr, "track_shipment", done)
    assert await jobs.track_rider_partners() == 1
    assert order.stage == str(OrderStage.DELIVERED)


async def _true():
    return True
