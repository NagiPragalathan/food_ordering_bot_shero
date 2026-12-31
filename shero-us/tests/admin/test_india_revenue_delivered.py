"""SMO India's Revenue is earned on delivery (owner, 31 Dec 2026: "revenue
supposed to show based on the delivered date"): the orders delivered in the
dates, whenever they were paid. Booked Orders stay on the day paid."""

from __future__ import annotations

import io
import re
from datetime import date
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.admin.routes import dashboard
from app.core import tenants
from app.db.models import OrderStage, PaymentStatus
from app.services import business_orders, metrics, performance, report
from app.sft import periods
from tests.admin.test_india_dashboard import RANGE, _order, admin, utc  # noqa: F401


@pytest.fixture
async def orders(session, customer, outlet):
    """What was on the live page on 31 Dec 2026: a paid order that was
    cancelled and never refunded (R2J0T), and one paid in November and
    delivered in December (A9FVW), beside an ordinary one."""
    await _order(session, customer, outlet, "DST-PLAIN", paid=utc(2026, 12, 2, 6), slot=utc(2026, 12, 2, 7),
                 delivered=utc(2026, 12, 2, 8), stage=OrderStage.DELIVERED, total="100")
    await _order(session, customer, outlet, "DST-R2J0T", paid=utc(2026, 12, 3, 6), slot=utc(2026, 12, 3, 7),
                 stage=OrderStage.CANCELLED, total="766.24")
    await _order(session, customer, outlet, "DST-A9FVW", paid=utc(2026, 11, 29, 6), slot=utc(2026, 11, 29, 7),
                 delivered=utc(2026, 12, 12, 7), stage=OrderStage.DELIVERED, total="2063.10")
    # Delivered 16 Dec 01:00 India time (15 Dec 19:30 UTC): not these dates'.
    await _order(session, customer, outlet, "DST-LATE", paid=utc(2026, 12, 15, 6), slot=utc(2026, 12, 15, 7),
                 delivered=utc(2026, 12, 15, 19, 30), stage=OrderStage.DELIVERED, total="50")
    # Delivered, then the money went back in part, and in full.
    part = await _order(session, customer, outlet, "DST-PART", paid=utc(2026, 12, 5, 6),
                        delivered=utc(2026, 12, 5, 8), stage=OrderStage.DELIVERED, total="300")
    part.refund_amount = Decimal("80")
    await _order(session, customer, outlet, "DST-BACK", paid=utc(2026, 12, 6, 6), status=PaymentStatus.REFUNDED,
                 delivered=utc(2026, 12, 6, 8), stage=OrderStage.DELIVERED, total="999")
    await session.flush()


REVENUE = Decimal("2383.10")        # 100 + 2063.10 + (300 - 80)
BOOKED = Decimal("1136.24")         # 100 + 766.24 + 50 + 220


def december():
    return periods.resolve("custom", "2026-12-01", "2026-12-15", tz="Asia/Kolkata")


async def test_revenue_is_the_orders_delivered_in_the_dates(session, orders):
    with tenants.use(tenants.DST):
        booked = await business_orders.load(session, december())
        s = await metrics.summary(session, december(), periods.CONVERTED)
        days = {d["day"]: d for d in await metrics.daily(session, december())}
    f = booked.figures
    assert (f.revenue, f.revenue_orders) == (REVENUE, 3)
    assert (f.booked, f.booked_value) == (4, BOOKED)
    assert (f.earlier_orders, f.earlier_revenue) == (1, Decimal("2063.10"))
    assert f.booked_not_revenue == Decimal("816.24")                      # R2J0T and LATE
    assert f.booked_value - f.booked_not_revenue + f.earlier_revenue == f.revenue
    assert f.average == Decimal("284.06")                                  # booked, as before
    # The connector's and the spreadsheet's figures are the same.
    assert (s.stats["revenue"], s.stats["revenue_orders"], s.stats["paid_orders"]) == (REVENUE, 3, 4)
    assert s.stats["booked_revenue"] == BOOKED and s.stats["average_order"] == BOOKED / 4
    assert sum(d["revenue"] for d in days.values()) == REVENUE
    assert days[date(2026, 12, 12)]["revenue"] == Decimal("2063.10")
    assert days[date(2026, 12, 3)]["revenue"] == 0 and days[date(2026, 12, 3)]["paid_orders"] == 1


async def test_its_day_cuisine_and_run_rate_add_up_to_the_card(session, orders):
    first, last = date(2026, 12, 1), date(2026, 12, 15)
    with tenants.use(tenants.DST):
        combined = business_orders.combined(await business_orders.load(session, december()), first, last)
        rnr_days, _ = await dashboard._india_month_days(session, first, last)
    rows, totals = performance.days(combined, None, None)
    assert totals["revenue"] == REVENUE and totals["booked"] == 4
    # A day with only an earlier order's delivery is still listed.
    assert [r["revenue"] for r in rows if r["day"] == date(2026, 12, 12)] == [Decimal("2063.10")]
    cuisines = performance.cuisines(combined)
    assert sum(r["revenue"] for r in cuisines) == REVENUE and sum(r["share"] for r in cuisines) == 100
    assert sum(d["figures"].revenue for d in rnr_days) == REVENUE


async def test_the_card_its_details_and_its_link(admin, orders):  # noqa: F811
    html = admin.get(f"/dst/admin/?{RANGE}").text
    card = html.split('data-us-card="revenue"', 1)[1].split("data-us-card=", 1)[0]
    assert "₹2383.10" in card and "3 delivered in these dates" in card
    assert "₹816.24" in card and "₹2063.10" in card
    link = re.search(r'href="([^"]*/orders\?[^"]*)"', card).group(1).replace("&amp;", "&")
    page = admin.get(link).text
    listed = {n for n in ("PLAIN", "R2J0T", "A9FVW", "LATE", "PART") if f"DST-{n}" in page}
    assert listed == {"PLAIN", "A9FVW", "PART"}


async def test_the_spreadsheet_lists_the_revenue_s_orders(session, orders):
    with tenants.use(tenants.DST):
        book = load_workbook(io.BytesIO(await report.workbook(session, december(), periods.CONVERTED)))
    figures = {r[0].value: r[1].value for r in book["Summary"].iter_rows() if r[0].value}
    assert figures["Revenue"] == float(REVENUE)
    rows = list(book["Revenue"].iter_rows(values_only=True))
    kept = next(i for r in rows for i, v in enumerate(r) if v == "Kept")
    total = next(r for r in rows if str(r[0]).startswith("Total"))
    assert total[0] == "Total (3 orders)" and total[kept] == float(REVENUE)


async def test_smo_us_has_no_second_sheet(session, orders):
    with tenants.use(tenants.US):
        book = load_workbook(io.BytesIO(await report.workbook(session, december(), periods.CONVERTED)))
    assert "Revenue" not in book.sheetnames
