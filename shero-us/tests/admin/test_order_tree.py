"""Owner, 17 Dec 2026: a returning customer's orders as a tree, first order to
last, each in full: items, bill, steps, delivery, with how long they took to
come back. Unpaid tries and test orders sit in place, unnumbered."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.db.models import Order, OrderStage, PaymentStatus
from tests.admin.test_order_edit import admin, sender  # noqa: F401

pytestmark = pytest.mark.asyncio


def at(day: int, hour: int = 18) -> datetime:
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc)


async def test_a_returning_customer_s_orders_read_as_a_tree(admin, session, customer, outlet):
    first = Order(order_number="SHO-261101-TREE1", customer_id=customer.id, outlet_id=outlet.id,
                  items=[{"name": "Drumstick Sambar", "quantity": 2, "unit_price": "12.50",
                          "line_total": "25.00"}],
                  dish_total=Decimal("25.00"), delivery_fee=Decimal("5.00"),
                  discount=Decimal("3.00"), promo_code="SHERO30", total=Decimal("27.00"),
                  payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                  created_at=at(1, 17), paid_at=at(1), delivered_at=at(2),
                  delivery_address="12 Maple Street", slot_label="Mon 2 Nov, 6 PM",
                  feedback_rating="Great", feedback_received_at=at(2, 20))
    unpaid = Order(order_number="SHO-261105-TREE2", customer_id=customer.id, outlet_id=outlet.id,
                   items=[], total=Decimal("15.00"), payment_status=PaymentStatus.EXPIRED,
                   stage=OrderStage.PENDING_PAYMENT, created_at=at(5))
    second = Order(order_number="SHO-261120-TREE3", customer_id=customer.id, outlet_id=outlet.id,
                   items=[{"name": "Tomato Rasam", "quantity": 1, "unit_price": "9.50",
                           "line_total": "9.50"}],
                   dish_total=Decimal("9.50"), delivery_fee=Decimal("5.00"), total=Decimal("14.50"),
                   refund_amount=Decimal("4.50"),
                   payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                   created_at=at(20, 17), paid_at=at(20), delivered_at=at(21))
    session.add_all([first, unpaid, second])
    await session.flush()

    html = admin.get(f"/admin/customers/{customer.id}/details").text
    tree = html.split("data-order-tree", 1)[1].split("</ol>\n      {% else", 1)[0]
    # First to last, the unpaid try in its place without a number.
    nodes = [tree.index(n) for n in ("SHO-261101-TREE1", "SHO-261105-TREE2", "SHO-261120-TREE3")]
    assert nodes == sorted(nodes)
    assert "1st order" in tree and "2nd order" in tree and "Not paid" in tree
    assert "came back after 19 days" in tree                  # paid 1 Nov -> paid 20 Nov
    # Each in full: dishes, the bill with the coupon, refund and kept, steps, feedback.
    for text in ("2 × Drumstick Sambar", "Coupon SHERO30", "Delivery fee", "Total charged",
                 "Refunded", "Total after refund", "Delivered", "Great", "12 Maple Street",
                 "Mon 2 Nov, 6 PM", "/admin/orders/SHO-261120-TREE3/edit"):
        assert text in tree, text
    assert 'data-order-node="SHO-261101-TREE1" open' in tree
    assert 'data-order-node="SHO-261105-TREE2">' in tree      # the unpaid try starts closed
