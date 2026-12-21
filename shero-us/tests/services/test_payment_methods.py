"""How a customer paid, recorded on the order (owner, 21 Dec 2026: "Need to
know how many orders paid via QR Code", then "can we record")."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from app.db.models import Order, OrderStage, PaymentStatus
from app.services import payment_methods as pm
from tests.services.test_dst_payments import (NUMBER, _order, _paid_event, _post_webhook, dst,  # noqa: F401
                                              quiet, razorpay)


def test_razorpay_and_stripe_methods_read_as_the_team_says_them():
    assert pm.from_razorpay({"method": "upi", "upi": {"flow": "qr"}}) == "upi:qr"
    assert pm.from_razorpay({"method": "upi", "upi": {"flow": "intent"}}) == "upi:intent"
    assert pm.from_razorpay({"method": "upi"}) == "upi"
    assert pm.from_razorpay({"method": "card"}) == "card" and pm.from_razorpay({}) is None
    assert pm.from_stripe({"payment_method": {"type": "card", "card": {"wallet": {"type": "apple_pay"}}}}) == "apple_pay"
    assert pm.from_stripe({"payment_method": {"type": "card", "card": {}}}) == "card"
    assert pm.from_stripe({"payment_method": "pm_123"}) is None            # not expanded: unknown
    assert [pm.label(c) for c in ("upi:qr", "upi:intent", "upi:collect", "card", "apple_pay", None)] == \
        ["UPI QR", "UPI app", "UPI ID", "Card", "Apple Pay", ""]
    assert pm.split(["upi:intent", "card", None, "upi:intent", "upi:qr"]) == \
        [("UPI app", 2), ("Card", 1), ("UPI QR", 1), ("Not recorded", 1)]


async def test_a_lookup_that_fails_never_stops_a_payment(monkeypatch):
    order = Order(order_number="X-1", stripe_payment_intent_id="pay_1")

    async def down(_pid):
        raise TimeoutError("Razorpay is slow")
    monkeypatch.setattr(pm, "_lookup", down)
    assert await pm.record(order) is None and order.payment_method is None

    async def found(_pid):
        return "upi:qr"
    monkeypatch.setattr(pm, "_lookup", found)
    assert await pm.record(order) == "upi:qr" and order.payment_method == "upi:qr"


async def test_the_paid_webhook_saves_how_it_was_paid(session, customer, outlet, dst, quiet):  # noqa: F811
    order = await _order(session, customer, outlet)
    event = _paid_event()
    event["payload"]["payment"]["entity"].update({"method": "upi", "upi": {"flow": "qr"}})
    assert (await _post_webhook(session, event)).json()["paid"] is True
    assert order.payment_status == PaymentStatus.PAID and order.payment_method == "upi:qr"


async def test_the_return_page_asks_razorpay(session, customer, outlet, dst, quiet, razorpay):  # noqa: F811
    from tests.services.test_dst_payments import _get, _return_query
    recorded, answers = razorpay
    answers[("GET", "/payments/pay_9")] = {"id": "pay_9", "method": "card"}
    order = await _order(session, customer, outlet)
    await _get(session, f"/dst/pay/success/{NUMBER}", _return_query())
    assert order.payment_method == "card" and ("GET", "/payments/pay_9", None) in recorded


async def test_backfill_fills_only_what_is_missing(session, customer, outlet, monkeypatch):
    now = datetime.now(timezone.utc)
    for n, (pid, method) in enumerate((("pay_a", None), ("pay_b", "card"), (None, None))):
        session.add(Order(order_number=f"BF-{n}", customer_id=customer.id, outlet_id=outlet.id, items=[],
                          total=Decimal("10"), payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          paid_at=now, stripe_payment_intent_id=pid, payment_method=method))
    await session.flush()
    asked = []

    async def lookup(pid):
        asked.append(pid)
        return "upi:intent"
    monkeypatch.setattr(pm, "_lookup", lookup)
    assert await pm.backfill(session) == {"BF-0": "upi:intent"} and asked == ["pay_a"]
