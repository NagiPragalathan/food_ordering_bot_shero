"""Money safety (audit phase 2): an order is confirmed once however many
payment notices arrive, a payment that does not match is reported, a refund
is kept even when the message after it fails, and the Ops API cancels in a
safe order and will not deliver an unpaid or cancelled order."""

from __future__ import annotations

from decimal import Decimal

from app.db.models import OrderStage, PaymentStatus
from app.services import dispatch, payments
from tests.test_ops_api import _order, api, gateway, sender  # noqa: F401 - fixtures


async def _unpaid(session, customer, outlet, **extra):
    order = await _order(session, customer, outlet, stage=OrderStage.PENDING_PAYMENT, **extra)
    order.payment_status, order.paid_at = PaymentStatus.LINK_SENT, None
    order.stripe_payment_intent_id = None
    await session.flush()
    return order


async def _plain_order(session, customer, outlet, **extra):
    from datetime import datetime, timezone
    from app.db.models import Order
    order = Order(order_number="SHO-261207-MS001", customer_id=customer.id,
                  outlet_id=outlet.id, total=Decimal("40.00"), dish_total=Decimal("40.00"),
                  currency="USD", items=[], item_count=1,
                  payment_status=PaymentStatus.LINK_SENT, stage=OrderStage.PENDING_PAYMENT,
                  stripe_session_id="cs_ms1", created_at=datetime.now(timezone.utc), **extra)
    session.add(order)
    await session.flush()
    return order


async def test_a_payment_is_confirmed_once(session, customer, outlet, sender, monkeypatch):  # noqa: F811
    order = await _plain_order(session, customer, outlet)
    assert await payments.handle_payment_success(session, order, customer, "pi_1")
    sent = len(sender.sent)
    # The webhook's retry, the expiry job, the success page: all too late.
    assert not await payments.handle_payment_success(session, order, customer, "pi_1")
    assert len(sender.sent) == sent and order.payment_status == PaymentStatus.PAID


async def test_another_caller_got_there_first(session, customer, outlet, sender):  # noqa: F811
    order = await _plain_order(session, customer, outlet)
    # Another request marked it paid in the database; this copy has not seen it.
    from sqlalchemy import update
    from app.db.models import Order
    await session.execute(update(Order).where(Order.id == order.id)
                          .values(payment_status=PaymentStatus.PAID)
                          .execution_options(synchronize_session=False))
    assert order.payment_status == PaymentStatus.LINK_SENT
    assert not await payments.handle_payment_success(session, order, customer, "pi_2")
    assert sender.sent == []


async def test_a_refunded_order_is_not_confirmed_again(session, customer, outlet, sender):  # noqa: F811
    order = await _plain_order(session, customer, outlet)
    order.payment_status = PaymentStatus.REFUNDED
    assert not await payments.handle_payment_success(session, order, customer, "pi_3")


def test_a_payment_that_does_not_match_the_order_is_named():
    from app.db.models import Order
    order = Order(order_number="X", total=Decimal("40.00"), currency="USD")
    assert payments.payment_problem(order, Decimal("40.00"), "usd") == ""
    assert payments.payment_problem(order, Decimal("39.95"), "usd") == ""   # rounding
    assert payments.payment_problem(order, None, None) == ""
    assert "30.00" in payments.payment_problem(order, Decimal("30.00"), "usd")
    assert "INR" in payments.payment_problem(order, Decimal("40.00"), "inr")


async def test_a_refund_is_kept_when_the_message_fails(api, session, customer, outlet,  # noqa: F811
                                                         sender, gateway, monkeypatch):
    order = await _order(session, customer, outlet)

    async def broken(*_a, **_kw):
        raise RuntimeError("WhatsApp is down")
    monkeypatch.setattr(sender, "send_template", broken)
    answer = api.post(f"/ops/orders/{order.order_number}/cancel", json={"reason": "x"})
    assert answer.status_code == 200, answer.text
    assert order.payment_status == PaymentStatus.REFUNDED and order.refunds
    assert len(gateway) == 1 and gateway.keys[0] == f"refund:{order.id}:0"


async def test_a_failed_refund_leaves_the_order_paid(session, customer, outlet, sender,  # noqa: F811
                                                     monkeypatch):
    order = await _order(session, customer, outlet)

    class Broken:
        @staticmethod
        async def create_refund(*_a, **_kw):
            raise payments.PaymentError("card network down")
    monkeypatch.setattr(payments.payment_gateway, "current", lambda: Broken)
    try:
        await payments.refund_order(session, order, customer)
    except payments.PaymentError:
        pass
    await session.refresh(order)
    assert order.payment_status == PaymentStatus.PAID and not order.refunds


async def test_cancel_says_when_the_courier_was_not_released(api, session, customer,  # noqa: F811
                                                              outlet, gateway, monkeypatch):
    async def refused(order):
        return False
    monkeypatch.setattr(dispatch, "cancel", refused)
    order = await _order(session, customer, outlet, uber_delivery_id="del_9",
                         uber_delivery_status="pending")
    body = api.post(f"/ops/orders/{order.order_number}/cancel").json()
    assert body["courier"] == "cancel_failed" and body["refunded"]


async def test_cancelling_an_unpaid_order_closes_its_link(api, session, customer, outlet,  # noqa: F811
                                                          monkeypatch):
    closed = []

    class Gateway:
        @staticmethod
        async def expire_session(session_id):
            closed.append(session_id)
    monkeypatch.setattr(payments.payment_gateway, "current", lambda: Gateway)
    order = await _unpaid(session, customer, outlet)
    body = api.post(f"/ops/orders/{order.order_number}/cancel").json()
    assert body["payment_link"] == "closed" and body["refunded"] is False
    assert closed == ["cs_123"] and order.payment_status == PaymentStatus.EXPIRED


async def test_an_unpaid_or_cancelled_order_is_not_sent_out_or_delivered(  # noqa: F811
        api, session, customer, outlet):
    unpaid = await _unpaid(session, customer, outlet)
    for step in ("out-for-delivery", "delivered"):
        answer = api.post(f"/ops/orders/{unpaid.order_number}/{step}")
        assert answer.status_code == 409 and "not paid" in answer.json()["detail"]
    cancelled = await _order(session, customer, outlet, number="SHO-261207-OPS02",
                             stage=OrderStage.CANCELLED)
    answer = api.post(f"/ops/orders/{cancelled.order_number}/delivered")
    assert answer.status_code == 409 and "Cancelled" in answer.json()["detail"]
    fine = await _order(session, customer, outlet, number="SHO-261207-OPS03")
    assert api.post(f"/ops/orders/{fine.order_number}/out-for-delivery").json()["changed"]
    assert api.post(f"/ops/orders/{fine.order_number}/delivered").json()["changed"]


async def test_the_live_site_never_hands_out_the_demo_checkout(session, customer, outlet,  # noqa: F811
                                                                monkeypatch):
    import pytest
    from app.core.config import settings
    monkeypatch.setattr(payments.payment_gateway, "mock_mode", lambda: True)
    monkeypatch.setattr(settings, "app_env", "production")
    order = await _plain_order(session, customer, outlet)
    with pytest.raises(payments.PaymentError, match="not connected"):
        await payments._gateway_link(order, customer)
