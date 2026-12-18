"""A refunded order shows what went back and the bill after the refund: on
the Orders list (under the total) and in the All orders panel."""

from __future__ import annotations

import html as htmllib
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.db.models import Customer, Order, OrderStage, PaymentStatus
from tests.admin.test_dashboard_range import admin  # noqa: F401  (signed-in client)

NOW = datetime.now(timezone.utc)


@pytest.fixture
async def refunded(session, outlet):
    """Two delivered orders today: one part refunded ($12.50 of $40), one not."""
    person = Customer(whatsapp_number="12405550177", name="Ravi Kumar", created_at=NOW - timedelta(days=3))
    session.add(person)
    await session.flush()
    for number, refund, intent in (("REF-PART", "12.50", "pi_rf1"), ("REF-NONE", None, "pi_rf2")):
        session.add(Order(order_number=number, customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal("40"), total=Decimal("40"),
                          payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          stripe_session_id=f"cs_{number}", stripe_payment_intent_id=intent,
                          refund_amount=Decimal(refund) if refund else None,
                          refunded_at=NOW if refund else None, slot_starts_at=NOW,
                          delivered_at=NOW, paid_at=NOW, created_at=NOW))
    await session.flush()


def _row(page: str, number: str) -> str:
    start = page.index(number)
    return page[start:page.index("</tr>", start)]


def test_orders_list_shows_the_refund_and_the_bill_after_it(admin, refunded):
    page = admin.get("/admin/orders").text
    part = _row(page, "REF-PART")
    assert "data-order-refunded>Refunded −$12.50" in part
    assert "data-order-after-refund>After refund $27.50" in part
    none = _row(page, "REF-NONE")
    assert "data-order-refunded" not in none and "data-order-after-refund" not in none


def test_all_orders_panel_has_total_billed_refunded_and_after_refund(admin, refunded):
    page = admin.get("/admin/all-orders").text
    details = {}
    for raw in re.findall(r"data-detail='([^']*)'", page):
        d = json.loads(htmllib.unescape(raw))
        details[d["id"]] = d
    assert details["REF-PART"]["total"] == "$40.00"
    assert details["REF-PART"]["refunded"] == "−$12.50"
    assert details["REF-PART"]["kept"] == "$27.50"
    assert details["REF-NONE"]["refunded"] == "" and details["REF-NONE"]["kept"] == "$40.00"
    dialog = page[page.index("data-order-dialog"):]
    for label, key in (("Total billed", "total"), ("Refunded", "refunded"), ("Total after refund", "kept")):
        assert re.search(rf">{label}</dt><dd[^>]*data-d=\"{key}\"", dialog), label
