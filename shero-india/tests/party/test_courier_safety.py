"""Party Orders' couriers (audit phase 3): the follow-up job only takes
orders with a rider on the way, checks a quiet Shadowfax booking itself, and
a late Shadowfax status never moves a booking back."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.party import delivery
from app.party import shadowfax as party_shadowfax
from tests.party.test_shadowfax import PAGE, FakeShadowfax, _paid, connected  # noqa: F401


def test_orders_waiting_for_a_booking_never_fill_the_batch():
    def order(courier, fulfilment=None):
        return SimpleNamespace(courier=courier, fulfilment=fulfilment)
    waiting = order({})                                     # paid, no rider yet
    by_hand = order({"assigned": True}, "delivered")         # delivered without the courier
    on_way = order({"assigned": True, "awb": "SF1"})
    assert delivery.waiting_for_rider([waiting, by_hand, on_way]) == [on_way]


async def test_a_quiet_shadowfax_booking_is_checked_by_the_job(  # noqa: F811
        session, cfg, rec, client, dishes, kitchen, connected, monkeypatch):
    FakeShadowfax(monkeypatch)
    order = await _paid(session, cfg, client, kitchen)
    client.post(f"{PAGE}/order/{order.number}/sfx_ready")
    monkeypatch.setattr(delivery, "enabled", lambda: True)
    assert await delivery.run(session) == 0                   # just booked: pushes will come
    long_ago = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    order.courier = {**order.courier, "booked_at": long_ago}
    assert await delivery.run(session) == 1
    assert order.courier["status"] == "Out for delivery" and order.courier.get("checked_at")


async def test_a_late_shadowfax_push_never_moves_a_booking_back(  # noqa: F811
        session, cfg, rec, client, dishes, kitchen, connected, monkeypatch):
    FakeShadowfax(monkeypatch)
    order = await _paid(session, cfg, client, kitchen)
    client.post(f"{PAGE}/order/{order.number}/sfx_ready")
    awb = order.courier["awb"]

    async def push(status_id):
        await party_shadowfax.apply_push(session, {"awb_number": awb,
                                                   "client_order_id": order.number,
                                                   "status_id": status_id})
    await push("ofd")
    await push("picked")                                      # arrives late
    assert order.courier["status_id"] == "ofd"
    await push("delivered")
    await push("rto")                                         # a stale return after delivery
    assert order.courier["status_id"] == "delivered" and order.courier["awb"] == awb
    assert order.fulfilment == "delivered"
