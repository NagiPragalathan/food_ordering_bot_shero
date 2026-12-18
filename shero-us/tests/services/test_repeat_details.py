"""Repeat customers in full (owner, 16 Dec 2026: "people unable to see the
reorder dates and details"): one rule (services/repeat.py) behind the
connector's customer tools, the Customers CSV and the report's sheet."""

from __future__ import annotations

import pytest

import csv
import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from openpyxl import load_workbook

from app.db.models import Customer, Order, OrderStage, PaymentStatus
from app.services import customer_export, repeat
from tests.admin.test_dashboard_range import admin  # noqa: F401
from tests.test_integration_crm_api import api  # noqa: F401

DAY1 = datetime.now(timezone.utc) - timedelta(days=20)


async def _customer(session, n: int, created=None) -> Customer:
    c = Customer(whatsapp_number=f"1732555{n:04d}", name=f"Repeat {n}",
                 created_at=created or DAY1 - timedelta(days=30))
    session.add(c)
    await session.flush()
    return c


async def _paid(session, c, outlet, number, when, *, total="20.00", refund=None,
                test_page=False, marked_test=False, paid=True):
    session.add(Order(
        order_number=number, customer_id=c.id, outlet_id=outlet.id, items=[], item_count=1,
        dish_total=Decimal(total), total=Decimal(total),
        refund_amount=Decimal(refund) if refund else None,
        payment_status=PaymentStatus.PAID if paid else PaymentStatus.LINK_SENT,
        stage=OrderStage.DELIVERED if paid else OrderStage.PENDING_PAYMENT,
        stripe_session_id="mock_cs" if test_page else f"cs_{number}",
        stripe_payment_intent_id=None if test_page else f"pi_{number}",
        marked_test=marked_test, paid_at=when if paid else None, created_at=when))
    await session.flush()


async def _three_orders(session, outlet) -> Customer:
    """Three real paid orders 4 and 10 days apart (one part-refunded), plus a
    test-page order, a marked-test order and an unpaid one, none of which count."""
    c = await _customer(session, 1)
    await _paid(session, c, outlet, "SHO-R1", DAY1)
    await _paid(session, c, outlet, "SHO-R2", DAY1 + timedelta(days=4), total="30.00", refund="5.00")
    await _paid(session, c, outlet, "SHO-R3", DAY1 + timedelta(days=14))
    await _paid(session, c, outlet, "SHO-T1", DAY1 + timedelta(days=2), test_page=True)
    await _paid(session, c, outlet, "SHO-T2", DAY1 + timedelta(days=3), marked_test=True)
    await _paid(session, c, outlet, "SHO-U1", DAY1 + timedelta(days=5), paid=False)
    return c


async def test_the_history_counts_only_real_paid_orders(session, outlet):
    c = await _three_orders(session, outlet)
    h = (await repeat.histories(session, [c.id]))[c.id]
    assert [o.number for o in h.orders] == ["SHO-R1", "SHO-R2", "SHO-R3"]
    assert (h.paid_orders, h.reorders, h.repeat) == (3, 2, True)
    assert h.days_between == [4, 10] and h.average_days_between == 7.0
    assert h.total_kept == Decimal("65.00") and h.average_order == Decimal("21.67")
    assert h.reorder_dates == [o.paid_at for o in h.orders[1:]]


async def test_one_paid_order_is_not_a_repeat(session, outlet):
    c = await _customer(session, 2)
    await _paid(session, c, outlet, "SHO-O1", DAY1)
    h = (await repeat.histories(session, [c.id]))[c.id]
    assert (h.reorders, h.repeat, h.days_between, h.average_days_between) == (0, False, [], None)


async def test_the_connector_gives_reorder_dates_and_a_repeat_filter(api, session, outlet):
    c = await _three_orders(session, outlet)
    once = await _customer(session, 2)
    await _paid(session, once, outlet, "SHO-O1", DAY1)
    only_test = await _customer(session, 3)
    await _paid(session, only_test, outlet, "SHO-T9", DAY1, test_page=True)

    rows = api.get("/dst/api/v1/customers?repeat=true").json()["data"]
    assert [r["id"] for r in rows] == [str(c.id)]
    row = rows[0]
    assert (row["paid_orders_count"], row["reorders"], row["repeat_customer"]) == (3, 2, True)
    assert len(row["reorder_dates"]) == 2 and row["days_between_orders"] == [4, 10]
    assert row["average_days_between_orders"] == 7.0 and row["total_paid"] == "65.00"

    paid = {r["id"] for r in api.get("/dst/api/v1/customers?has_paid=true").json()["data"]}
    assert str(c.id) in paid and str(once.id) in paid
    assert str(only_test.id) not in paid        # a test payment is nobody's purchase
    not_repeat = {r["id"] for r in api.get("/dst/api/v1/customers?repeat=false").json()["data"]}
    assert str(once.id) in not_repeat and str(c.id) not in not_repeat

    one = api.get(f"/dst/api/v1/customers/{c.id}").json()["data"]
    assert [o["number"] for o in one["paid_orders"]] == ["SHO-R1", "SHO-R2", "SHO-R3"]
    assert [o["amount"] for o in one["paid_orders"]] == ["20.00", "25.00", "20.00"]
    assert one["lifetime_paid_amount"] == "65.00"   # test orders were in this total before


async def test_the_customers_csv_lists_every_reorder(session, outlet):
    c = await _three_orders(session, outlet)
    text, _ = await customer_export.csv_text(session, timezone="America/New_York")
    rows = list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))
    row = next(r for r in rows if r["Customer id"] == str(c.id))
    assert row["Paid orders"] == "3" and row["Repeat orders"] == "2" and row["Repeat customer"] == "Yes"
    assert row["Paid order numbers"] == "SHO-R1; SHO-R2; SHO-R3"
    assert len(row["Reorder dates"].split("; ")) == 2
    assert row["Days between orders"] == "4; 10" and row["Average days between orders"] == "7.0"
    assert row["Average order"] == "21.67"
    # The new columns are at the end, so sheets built on the old ones keep working.
    assert customer_export.COLUMNS[:26][-1] == "New order step"


async def test_the_report_names_each_repeat_customer_with_their_orders(admin, session, outlet):
    c = await _three_orders(session, outlet)       # came in 50 days ago, reordered 6 days ago
    once = await _customer(session, 2)
    await _paid(session, once, outlet, "SHO-O1", DAY1 + timedelta(days=14))
    res = admin.get("/admin/report.xlsx?range=7")
    wb = load_workbook(io.BytesIO(res.content))
    rows = list(wb["Repeat customers"].iter_rows(values_only=True))
    head, data = rows[0], [dict(zip(rows[0], r)) for r in rows[1:]]
    assert [r["WhatsApp"] for r in data] == [f"+{c.whatsapp_number}"]
    r = data[0]
    assert (r["Paid orders (all)"], r["Reorders"], r["Paid in these dates"]) == (3, 2, 1)
    assert r["Days between orders"] == "4, 10" and r["Average days between"] == 7.0
    assert r["Paid order numbers"] == "SHO-R1, SHO-R2, SHO-R3"
    summary = {row[0]: row[1] for row in wb["Summary"].iter_rows(values_only=True) if row and row[0]}
    assert summary["Repeat customers"] == len(data)   # the sheet is the tile's people


async def test_days_between_are_calendar_days_in_the_business_s_timezone(session, outlet):
    """Venkat, live 16 Dec 2026: paid 20 Nov 15:29 UTC and 24 Nov 15:27 UTC,
    3 days 23 hours apart, which read as "3". By the calendar it is 4."""
    from app.core import tenants
    c = await _customer(session, 7)
    await _paid(session, c, outlet, "SHO-V1", datetime(2026, 11, 20, 15, 29, tzinfo=timezone.utc))
    await _paid(session, c, outlet, "SHO-V2", datetime(2026, 11, 24, 15, 27, tzinfo=timezone.utc))
    # Late evening and early morning US Eastern: 1 calendar day apart, 2 hours.
    d = await _customer(session, 8)
    await _paid(session, d, outlet, "SHO-W1", datetime(2026, 12, 2, 4, 30, tzinfo=timezone.utc))  # 1 Dec 23:30 ET
    await _paid(session, d, outlet, "SHO-W2", datetime(2026, 12, 2, 6, 30, tzinfo=timezone.utc))  # 2 Dec 01:30 ET
    with tenants.use(tenants.US):                   # SMO US counts its days in US Eastern (18 Dec 2026)
        found = await repeat.histories(session, [c.id, d.id])
    assert found[c.id].days_between == [4]
    assert found[d.id].days_between == [1]


@pytest.fixture(autouse=True)
def _orders_on_the_day_paid(monkeypatch):
    """These tests cover the paid basis (orders and revenue on the day paid,
    SMO India's rule). SMO US counts on delivery: see
    tests/services/test_delivery_basis.py."""
    from app.core import tenants as _tenants
    from app.core.config import settings_for as _settings_for
    monkeypatch.setattr(_settings_for(_tenants.US), "order_basis", "paid")
