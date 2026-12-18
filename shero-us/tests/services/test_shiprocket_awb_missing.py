"""A Shiprocket booking that comes back without an AWB (services/shiprocket_booking.py).

Without an AWB Shiprocket never looks for a rider, and it cancels the shipment
30 minutes later ("This AWB has been cancelled"): DST-261211-BY88M,
DST-261215-W7PM7 and DST-261218-WZR09 all went that way. Now Shiprocket's
reply is kept, the AWB is asked for again, and the team is alerted in time.
Shiprocket's API is never called (the calls are replaced)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from structlog.testing import capture_logs

from app.core import alerts
from app.integrations.shiprocket import client as sr
from app.services import shiprocket_booking as sb
from tests.services.test_rider_tracking import CANCELLED
from tests.services.test_shiprocket_ready import (  # noqa: F401 - fixtures
    FakeShiprocket, _order, connected, kitchen,
)

PROCESSING = {"success": True, "message": "We are processing your request"}
GIVEN = {"awb_assign_status": 1, "response": {"data": {"awb_code": "SRQ777", "courier_name": "TEV-ONDC"}}}
# Tracking for a shipment with no AWB yet: no courier, no status words.
NO_AWB_YET = {"7001": {"tracking_data": {
    "track_status": 0, "shipment_status": 1,
    "shipment_track": [{"id": 0, "awb_code": "", "current_status": "", "current_status_id": 0,
                        "courier_agent_details": None, "courier_name": ""}],
    "shipment_track_activities": None, "track_url": ""}}}


async def _booked_without_awb(session, customer, kitchen, monkeypatch):
    fake = FakeShiprocket(monkeypatch, assign=PROCESSING)

    async def track(shipment_id):
        return NO_AWB_YET
    monkeypatch.setattr(sr, "track_shipment", track)
    order = await _order(session, customer, kitchen)
    result = await sb.mark_ready(session, order)
    return fake, order, result


def _back_in_time(order, minutes):
    """As if the booking and the last ask were `minutes` ago."""
    then = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    sb._save(order, booked_at=then, assign_asked_at=then)


async def test_a_booking_without_an_awb_says_so_and_keeps_shiprockets_reply(
        session, customer, kitchen, connected, monkeypatch):
    fake, order, result = await _booked_without_awb(session, customer, kitchen, monkeypatch)
    assert result.ok and "gave no AWB" in result.message and "no rider is being searched" in result.message
    c = order.courier
    assert c["assigned"] and c["awb_pending"] and not c["awb"] and c["awb_tries"] == 1
    assert c["status"] == sb.NO_AWB_STATUS
    assert '"We are processing your request"' in c["assign_answer"]
    assert len(fake.assigned) == 1 and not sb.can_mark_ready(order)      # never booked twice


async def test_with_an_awb_nothing_is_pending(session, customer, kitchen, connected, monkeypatch):
    FakeShiprocket(monkeypatch)
    order = await _order(session, customer, kitchen)
    assert (await sb.mark_ready(session, order)).ok
    c = order.courier
    assert c["awb"] == "SRQ123" and not c["awb_pending"] and c["status"] == "Rider assigned"
    assert "SRQ123" in c["assign_answer"]


async def test_the_awb_is_asked_for_again_and_a_late_one_is_kept(
        session, customer, kitchen, connected, monkeypatch):
    fake, order, _ = await _booked_without_awb(session, customer, kitchen, monkeypatch)
    # Checked straight away: not asked again within the minute.
    await sb.check_rider(session, order)
    assert len(fake.assigned) == 1 and order.courier["awb_pending"]

    _back_in_time(order, 2)
    fake.assign = GIVEN
    await sb.check_rider(session, order)
    c = order.courier
    assert len(fake.assigned) == 2 and fake.assigned[-1] == ("7001", None)
    assert c["awb"] == "SRQ777" and not c["awb_pending"] and c["status"] == "Rider assigned"
    assert c["tracking_url"] == "https://shiprocket.co/tracking/SRQ777" and c["awb_tries"] == 2


async def test_still_no_awb_after_ten_minutes_alerts_the_team_once(
        session, customer, kitchen, connected, monkeypatch):
    fake, order, _ = await _booked_without_awb(session, customer, kitchen, monkeypatch)
    _back_in_time(order, 4)
    with capture_logs() as early:
        await sb.check_rider(session, order)
    assert len(fake.assigned) == 2                                        # asked again
    assert not [e for e in early if e["event"] == "shiprocket_awb_missing"]  # too soon to alert

    _back_in_time(order, 11)
    with capture_logs() as logs:
        await sb.check_rider(session, order)
        await sb.check_rider(session, order)
    missing = [e for e in logs if e["event"] == "shiprocket_awb_missing"]
    assert len(missing) == 1 and missing[0]["log_level"] == "error"
    assert missing[0]["order_number"] == order.order_number and missing[0]["shipment_id"] == "7001"
    assert "processing your request" in missing[0]["answer"]
    assert order.courier["awb_alerted"] and len(fake.assigned) == 3      # once a minute at most
    # The team's bell shows it as a delivery problem, not a system error.
    assert alerts.CATALOGUE["shiprocket_awb_missing"][0] == alerts.DELIVERY


async def test_it_asks_at_most_five_times(session, customer, kitchen, connected, monkeypatch):
    fake, order, _ = await _booked_without_awb(session, customer, kitchen, monkeypatch)
    for _ in range(8):
        _back_in_time(order, 2)
        await sb.check_rider(session, order)
    assert len(fake.assigned) == sb.AWB_TRIES and order.courier["awb_tries"] == sb.AWB_TRIES


async def test_a_tracking_failure_still_asks_for_the_awb(session, customer, kitchen, connected,
                                                         monkeypatch):
    fake, order, _ = await _booked_without_awb(session, customer, kitchen, monkeypatch)

    async def refused(shipment_id):
        raise sr.ShiprocketError("Shiprocket answered 404: AWB not assigned")
    monkeypatch.setattr(sr, "track_shipment", refused)
    _back_in_time(order, 2)
    fake.assign = GIVEN
    result = await sb.check_rider(session, order)
    assert not result.ok and len(fake.assigned) == 2 and order.courier["awb"] == "SRQ777"


async def test_cancelled_without_an_awb_says_no_rider_was_searched(
        session, customer, kitchen, connected, monkeypatch):
    _, order, _ = await _booked_without_awb(session, customer, kitchen, monkeypatch)

    async def track(shipment_id):
        return CANCELLED
    monkeypatch.setattr(sr, "track_shipment", track)
    result = await sb.check_rider(session, order)
    assert "without ever giving an AWB" in result.message
    last = order.courier["cancelled"][-1]
    assert "no rider was searched" in last["reason"] and last["shipment_id"] == "7001"
    assert sb.can_mark_ready(order)


def test_the_orders_page_shows_the_missing_awb(kitchen):
    from app.templating import templates

    src = templates.env.loader.get_source(templates.env, "admin/_rider.html")[0]
    assert "data-awb-missing" in src and "c.awb_pending and not c.awb" in src
