"""SMO US counts orders and revenue on DELIVERY, as the shero.us website's
Order Management does: a real paid order that was delivered, on its delivery
slot's day in US Eastern time. The fixtures are SMO US's real orders of
1-15 Dec 2026 (totals, slots, payment times), and the expected figures are
the website's own for its smo channel: 11 completed orders, $556.86.
Owner, 16 Dec 2026."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models import Customer, Order, OrderStage, PaymentStatus
from app.services import metrics
from app.sft import periods


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


D, PAID = OrderStage.DELIVERED, PaymentStatus.PAID
# number, customer, total, stage, payment, paid/placed at, slot start (UTC), extra
ORDERS = [
    ("SHO-261130-S8D5M", "asra", "66.58", D, PAID, "2026-11-30T21:37:23", "2026-12-01T22:00:00", {}),
    ("SHO-261130-QDHXB", "pranay", "18.53", D, PAID, "2026-11-30T20:28:16", "2026-12-01T23:00:00", {}),
    ("SHO-261130-X5QM2", "nidhi", "33.86", D, PAID, "2026-11-30T21:44:59", "2026-12-01T23:00:00", {}),
    # 8 pm Eastern on 1 Dec is 2 Dec in UTC: still the website's 1 Dec.
    ("SHO-261201-KF28H", "bhaskar", "43.01", D, PAID, "2026-12-01T00:46:34", "2026-12-02T01:00:00", {}),
    # Paid in November, delivered 2 Dec.
    ("SHO-261128-6ZZDA", "samyukta", "81.01", D, PAID, "2026-11-28T19:21:32", "2026-12-03T00:00:00", {}),
    ("SHO-261203-HEAMG", "bhaskar", "54.71", D, PAID, "2026-12-03T05:05:00", "2026-12-05T00:00:00", {}),
    ("SHO-261205-ZAFR9", "rahul", "74.33", D, PAID, "2026-12-05T02:13:42", "2026-12-06T15:00:00", {}),
    ("SHO-261204-Q8REA", "iffa", "30.57", D, PAID, "2026-12-04T16:44:20", "2026-12-07T17:00:00", {}),
    ("SHO-261207-XBC48", "cheryl", "66.17", D, PAID, "2026-12-07T13:35:30", "2026-12-08T14:00:00", {}),
    # Delivered on 9 Dec, marked Delivered on 15 Dec: counts on 9 Dec.
    ("SHO-261208-69Z2G", "ramesh", "36.80", D, PAID, "2026-12-08T21:12:56", "2026-12-09T22:00:00",
     {"delivered_at": utc("2026-12-15T12:10:00")}),
    ("SHO-261208-HY1WN", "sruthi", "51.29", D, PAID, "2026-12-08T19:28:51", "2026-12-09T22:00:00",
     {"delivered_at": utc("2026-12-15T12:10:00")}),
    # The team's test orders: never counted.
    ("SHO-261202-SAJZH", "team1", "10.16", D, PAID, "2026-12-02T12:20:00", "2026-12-04T14:00:00",
     {"marked_test": True}),
    ("SHO-261205-PPDZ4", "team2", "4.43", D, PAID, "2026-12-05T09:00:00", "2026-12-07T18:00:00",
     {"marked_test": True}),
    # Paid, out for delivery on 15 Dec at 7 pm Eastern: awaiting, not completed.
    ("SHO-261214-K1TWV", "sumedha", "38.67", OrderStage.OUT_FOR_DELIVERY, PAID,
     "2026-12-14T14:29:35", "2026-12-16T00:00:00", {}),
    # Never paid.
    ("SHO-261213-2N2TW", "shanthan", "73.96", OrderStage.PENDING_PAYMENT, PaymentStatus.EXPIRED,
     None, None, {"created_at": utc("2026-12-13T16:20:50")}),
    ("SHO-261204-7V1SC", "sathi", "50.37", OrderStage.PENDING_PAYMENT, PaymentStatus.EXPIRED,
     None, None, {"created_at": utc("2026-12-04T16:10:29")}),
    # Never paid and cancelled: in neither.
    ("SHO-261211-ZWT32", "rani", "31.85", OrderStage.CANCELLED, PaymentStatus.EXPIRED,
     None, None, {"created_at": utc("2026-12-11T02:56:39")}),
    # Refunded before delivery (the team's own test, as on the live data):
    # never a completed order.
    ("SHO-261204-VJNX6", "team1", "29.48", OrderStage.REFUNDED, PaymentStatus.REFUNDED,
     "2026-12-04T08:00:00", "2026-12-05T14:00:00",
     {"refund_amount": Decimal("29.48"), "marked_test": True}),
    # Delivered in November: outside the range.
    ("SHO-261128-BG7RE", "old", "48.29", D, PAID, "2026-11-28T12:20:00", "2026-11-29T18:00:00", {}),
]

WEBSITE_BY_DAY = {  # the website's smo channel, 1-15 Dec (US Eastern)
    "2026-12-01": (4, "161.98"), "2026-12-02": (1, "81.01"), "2026-12-04": (1, "54.71"),
    "2026-12-06": (1, "74.33"), "2026-12-07": (1, "30.57"), "2026-12-08": (1, "66.17"),
    "2026-12-09": (2, "88.09"),
}
# Ours (owner, 21 Dec 2026: "date function should be based on the delivered
# date"): the website's days, but the two orders of a 9 Dec slot delivered on
# 15 Dec count on 15 Dec.
OURS_BY_DAY = {**{d: v for d, v in WEBSITE_BY_DAY.items() if d != "2026-12-09"},
               "2026-12-15": (2, "88.09")}


@pytest.fixture
async def december(session, outlet):
    people: dict[str, Customer] = {}
    for i, (number, who, total, stage, payment, paid, slot, extra) in enumerate(ORDERS):
        if who not in people:
            person = Customer(whatsapp_number=f"1301555{len(people):04d}", name=who.title(),
                              created_at=utc("2026-11-20T12:00:00"))
            session.add(person)
            await session.flush()
            people[who] = person
        paid_at = utc(paid) if paid else None
        fields = {"created_at": paid_at or utc("2026-12-01T12:00:00"), **extra}
        session.add(Order(order_number=number, customer_id=people[who].id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal(total), total=Decimal(total),
                          payment_status=payment, stage=stage, paid_at=paid_at,
                          slot_starts_at=utc(slot) if slot else None, **fields))
    await session.flush()


def dec_1_to_15() -> periods.Range:
    return periods.resolve("custom", "2026-12-01", "2026-12-15", tz=settings.report_timezone)


async def test_smo_us_counts_completed_orders_on_delivery_day_as_the_website(session, december):
    assert settings.order_basis == "delivered" and settings.order_timezone == "America/New_York"
    s = await metrics.summary(session, dec_1_to_15(), periods.CONVERTED)
    assert s.stats["paid_orders"] == 11
    assert s.stats["revenue"] == Decimal("556.86")
    # Bhaskar has two delivered orders, both in the range.
    assert s.stats["repeat"] == 1
    # Paid, not delivered yet: K1TWV. Never paid: 2N2TW and 7V1SC (not ZWT32, cancelled).
    assert (s.stats["awaiting_orders"], s.stats["awaiting_total"]) == (1, Decimal("38.67"))
    assert (s.stats["unpaid_orders"], s.stats["unpaid_total"]) == (2, Decimal("124.33"))


async def test_the_day_by_day_list_matches_the_website_day_for_day(session, december):
    days = await metrics.daily(session, dec_1_to_15())
    got = {d["day"].isoformat(): (d["completed_orders"], str(d["revenue"])) for d in days
           if d["completed_orders"]}
    assert got == OURS_BY_DAY
    # The day paid stays in the list too (Pacific), for readers who count bookings.
    assert sum(d["paid_orders"] for d in days) == 7
    assert sum(d["paid_revenue"] for d in days) == Decimal("352.54")


async def test_converted_stays_on_payment(session, december):
    """Converted measures the bot's selling, so it is the customers who paid
    in the range, whatever was delivered: K1TWV's customer is one."""
    s = await metrics.summary(session, dec_1_to_15(), periods.CONVERTED)
    paid_in = {"bhaskar", "rahul", "iffa", "cheryl", "ramesh", "sruthi", "sumedha"}
    assert s.stats["converted"] == len(paid_in)


async def test_smo_india_and_the_paid_basis_are_unchanged(session, december, monkeypatch):
    """The paid basis (SMO India's) still counts real paid orders on the day
    paid: these orders read as the old SMO US Dashboard did, 7 and $352.54."""
    monkeypatch.setattr(settings, "order_basis", "paid")
    s = await metrics.summary(session, dec_1_to_15(), periods.CONVERTED)
    assert s.stats["paid_orders"] == 7
    assert s.stats["revenue"] == Decimal("352.54")
    assert s.stats["awaiting_orders"] is None and s.stats["unpaid_orders"] is None


QUERY = "range=custom&from=2026-12-01&to=2026-12-15"


async def test_the_dashboard_report_and_api_say_the_same(session, december, monkeypatch):
    """The Dashboard's cards, the Download report and the connector's
    daily_report (/api/v1/report) give the same completed orders and revenue."""
    import io

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openpyxl import load_workbook

    from app.admin import router as admin_router
    from app.admin.deps import require_admin
    from app.api.routes import integration
    from app.core import tenants
    from app.db.models import AdminUser
    from app.db.session import get_session
    from tests.admin.test_dashboard_range import stat

    app = FastAPI()
    app.include_router(admin_router)
    app.include_router(integration.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    for guard in (integration.require_api_key, integration.require_connector):
        app.dependency_overrides[guard] = lambda: None
    client = TestClient(app, follow_redirects=False)

    page = client.get(f"/admin/?{QUERY}").text
    assert stat(page, "Completed orders") == "11"
    assert stat(page, "Revenue") == "$556.86"
    assert stat(page, "Paid, awaiting delivery") == "1"
    assert stat(page, "Open / unpaid") == "2"
    assert "Counted on delivery day (ET)" in page and ">Paid orders</div>" not in page

    wb = load_workbook(io.BytesIO(client.get(f"/admin/report.xlsx?{QUERY}").content))
    summary = {r[0]: r[1] for r in wb["Summary"].iter_rows(values_only=True) if r and r[0]}
    assert summary["Completed orders"] == 11 and f"{summary['Revenue']:.2f}" == "556.86"
    assert summary["Paid, awaiting delivery"] == 1 and summary["Open / unpaid"] == 2
    rows = [r for r in wb["Orders"].iter_rows(values_only=True)][1:]
    numbers = {r[0] for r in rows if r[0] and not str(r[0]).startswith("Total (")}
    assert len(numbers) == 11 and "SHO-261214-K1TWV" not in numbers

    body = client.get("/api/v1/report", params={"range": "custom", "from": "2026-12-01",
                                                "to": "2026-12-15"})
    assert body.status_code == 200, body.text
    data = body.json()["data"]
    assert data["completed_orders"] == 11 and data["revenue"] == "556.86"
    assert data["order_basis"] == "delivered"
    # paid_orders keeps its meaning: on the day paid.
    assert (data["paid_orders"], data["paid_revenue"]) == (7, "352.54")
    assert data["awaiting_delivery"] == {"orders": 1, "total": "38.67"}
    assert data["unpaid"] == {"orders": 2, "total": "124.33"}
    assert {d["day"]: (d["completed_orders"], d["revenue"]) for d in data["daily"]
            if d["completed_orders"]} == OURS_BY_DAY
    assert sum(d["paid_orders"] for d in data["daily"]) == 7


def test_smo_india_keeps_the_paid_basis():
    from app.core import tenants
    from app.core.config import settings_for
    india = settings_for(tenants.DST)
    assert india.order_basis == "paid" and india.order_timezone == india.report_timezone


async def test_an_order_marked_delivered_weeks_late_counts_on_that_day(session, outlet):
    """Owner, 21 Dec 2026 ("date function should be based on the delivered
    date"): SHO-261119-3N46A was due 20 Nov and marked delivered 5 Dec; it
    counts on 5 Dec on the Dashboard, its list and the report alike, and is
    never lost because it was placed long before the dates picked."""
    from datetime import date

    from app.services import all_orders
    person = Customer(whatsapp_number="13015559999", name="Late", created_at=utc("2026-11-01T12:00:00"))
    session.add(person)
    await session.flush()
    session.add(Order(order_number="SHO-261119-LATE1", customer_id=person.id, outlet_id=outlet.id,
                      items=[], item_count=1, dish_total=Decimal("62.44"), total=Decimal("62.44"),
                      payment_status=PAID, stage=D, paid_at=utc("2026-11-19T21:52:00"),
                      created_at=utc("2026-11-19T21:52:00"), slot_starts_at=utc("2026-11-20T22:00:00"),
                      delivered_at=utc("2026-12-05T13:18:00")))
    await session.flush()
    rows = await all_orders.our_rows(session, date(2026, 12, 5), date(2026, 12, 5))
    late = [r for r in rows if r.id == "SHO-261119-LATE1"]
    assert late and late[0].bucket == "completed" and late[0].counted_on == date(2026, 12, 5)
    assert not [r for r in await all_orders.our_rows(session, date(2026, 11, 20), date(2026, 11, 20))
                if r.id == "SHO-261119-LATE1"]
    dec_5 = periods.resolve("custom", "2026-12-05", "2026-12-05", tz=settings.report_timezone)
    assert (await metrics.summary(session, dec_5, periods.CONVERTED)).stats["paid_orders"] == 1
