"""Track rider for a party order (app/party/tracking.py): the rider live on its
own page, from Shiprocket's tracking as Shiprocket really sends it (keyed by
the shipment id). Never the real Shiprocket."""

from __future__ import annotations

from app.party import delivery, tracking
from tests.party.test_delivery import PAGE, _paid, connected, shiprocket  # noqa: F401 - fixtures


def _keyed(status: str, shipment_id: str = "7001") -> dict:
    """Shiprocket's answer, under the shipment id, with the rider and events."""
    return {shipment_id: {"tracking_data": {
        "track_status": 1, "etd": "2026-12-20 18:40:00",
        "track_url": "https://shiprocket.co/tracking/SRQ123",
        "shipment_track": [{"current_status": status, "awb_code": "SRQ123",
                            "courier_name": "Shiprocket Quick",
                            "courier_agent_details": {"name": "Ravi", "mobile": "9800000000",
                                                      "lat": 13.085, "long": 80.21}}],
        "shipment_track_activities": [
            {"date": "2026-12-20 18:00:00", "status": "RIDER ASSIGNED", "activity": "Rider assigned",
             "location": "Anna Nagar"},
            {"date": "2026-12-20 18:15:00", "status": status, "activity": "Collected the food",
             "location": "Anna Nagar"}]}}}


async def test_the_page_shows_the_rider_live(session, cfg, rec, client, dishes, kitchen, shiprocket):
    order = await _paid(session, cfg, client)
    assert (await delivery.book(session, order, cfg, weight=8, by="Ops")).ok
    shiprocket.track = _keyed("PICKED UP")
    detail = client.get(f"{PAGE}?order={order.number}").text
    assert f"/dst/admin/party/order/{order.number}/tracking" in detail and "Track rider" in detail

    page = client.get(f"{PAGE}/order/{order.number}/tracking")
    assert page.status_code == 200
    html = page.text
    assert "Picked up" in html and "Ravi" in html and 'href="tel:9800000000"' in html
    assert "Collected the food" in html and "20 Dec, 6:15 PM" in html     # Shiprocket's own clock
    assert "openstreetmap.org/export/embed.html" in html and "Live · checks every 30 s" in html
    assert f"/dst/admin/party/order/{order.number}/rider_cancel" in html
    assert "app.shiprocket.in/seller/orders/details/9001" in html
    # As Check now would: the customer hears it is on the way.
    assert order.fulfilment == "dispatched" and order.courier["rider_phone"] == "9800000000"
    assert len(order.courier["events"]) == 2
    assert tracking.step(order) == tracking.PICKED_UP

    live = client.get(f"{PAGE}/order/{order.number}/tracking/live", params={"now": 1})
    assert live.status_code == 200 and "data-rider-fragment" in live.text
    assert "<html" not in live.text.lower()


async def test_shiprocket_cancelling_it_shows_no_rider(session, cfg, rec, client, dishes, kitchen,
                                                      shiprocket):
    order = await _paid(session, cfg, client)
    assert (await delivery.book(session, order, cfg, weight=8, by="Ops")).ok
    shiprocket.track = {"7001": {"tracking_data": {
        "shipment_status": 8, "shipment_track": [{"awb_code": "", "current_status": ""}],
        "shipment_track_activities": None, "track_url": "",
        "error": "Ohh! This AWB has been cancelled."}}}
    html = client.get(f"{PAGE}/order/{order.number}/tracking").text
    assert not order.courier["assigned"]
    assert "No Shiprocket rider is booked" in html and 'data-live="0"' in html
    assert "Book a rider again from the party order" in html


async def test_a_delivered_order_stops_asking(session, cfg, rec, client, dishes, kitchen, shiprocket):
    order = await _paid(session, cfg, client)
    assert (await delivery.book(session, order, cfg, weight=8, by="Ops")).ok
    shiprocket.track = _keyed("DELIVERED")
    client.get(f"{PAGE}/order/{order.number}/tracking")
    assert order.fulfilment == "delivered" and tracking.finished(order)
    assert await tracking.refresh(session, order, cfg, force=True) is None
