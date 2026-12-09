"""Party Orders' couriers (audit phase 3): the follow-up job only takes
orders with a rider on the way. (Shadowfax is SMO India's, on india.shero.in:
its tests live there.)"""

from __future__ import annotations

from types import SimpleNamespace

from app.party import delivery


def test_orders_waiting_for_a_booking_never_fill_the_batch():
    def order(courier, fulfilment=None):
        return SimpleNamespace(courier=courier, fulfilment=fulfilment)
    waiting = order({})                                     # paid, no rider yet
    by_hand = order({"assigned": True}, "delivered")         # delivered without the courier
    on_way = order({"assigned": True, "awb": "SF1"})
    assert delivery.waiting_for_rider([waiting, by_hand, on_way]) == [on_way]
