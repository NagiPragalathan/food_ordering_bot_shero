"""The Dashboard's "Download report": a spreadsheet whose figures are the
Dashboard's own (services/metrics.py) and whose sheets add up to them."""

from __future__ import annotations

import pytest

import io
from decimal import Decimal

from openpyxl import load_workbook

from app.db.models import Customer, Order, OrderStage, PaymentStatus
from tests.admin.test_dashboard_range import NOW, OLD, _person, admin, stat  # noqa: F401


async def _mix(session, outlet):
    """A late convert from a Meta ad, a new payer with a part refund, a new
    lead who has not paid, a test payment, and a name that looks like a formula."""
    late = await _person(session, outlet, 1, created=OLD, status=None)
    late.lead_source, late.postal_code = "Meta Ad", "21076"
    late.referral_payload = {"headline": "Missing South Indian Food?"}
    session.add(Order(order_number="REP-LATE", customer_id=late.id, outlet_id=outlet.id,
                      items=[{"name": "Dosa", "quantity": 2, "unit_price": "15"}], item_count=2,
                      dish_total=Decimal("30"), total=Decimal("30"), discount=Decimal("5"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      stripe_session_id="cs_late", stripe_payment_intent_id="pi_late",
                      paid_at=NOW, created_at=NOW))
    payer = await _person(session, outlet, 2, created=NOW, status=PaymentStatus.PAID)
    payer.name = "=HYPERLINK(\"http://x.test\",\"hi\")"
    from sqlalchemy import select
    order = await session.scalar(select(Order).where(Order.customer_id == payer.id))
    order.refund_amount, order.refunded_at, order.refund_reason = Decimal("4"), NOW, "Late"
    await _person(session, outlet, 3, created=NOW, status=None, stamps=("New Enquiry",))
    await _person(session, outlet, 4, created=NOW, status=PaymentStatus.PAID,
                  session_id="mock_cs", intent=None)                       # test payment
    await session.flush()


def _book(admin, query="range=7"):
    res = admin.get(f"/admin/report.xlsx?{query}")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert "attachment;" in res.headers["content-disposition"]
    return load_workbook(io.BytesIO(res.content))


def _summary(wb) -> dict:
    ws = wb["Summary"]
    return {row[0]: row[1] for row in ws.iter_rows(values_only=True) if row and row[0]}


def _rows(ws) -> list[dict]:
    rows = list(ws.iter_rows(values_only=True))
    head = rows[0]
    return [dict(zip(head, r)) for r in rows[1:] if r[0] and not str(r[0]).startswith("Total (")]


async def test_the_report_s_figures_are_the_dashboard_s(admin, session, outlet):
    await _mix(session, outlet)
    page = admin.get("/admin/?range=7").text
    wb = _book(admin)
    s = _summary(wb)
    assert str(s["Paid orders"]) == stat(page, "Paid orders") == "2"     # test payment left out
    assert f"${s['Revenue']:.2f}" == stat(page, "Revenue") == "$36.00"   # 30 + (10 - 4)
    assert f"${s['Refunded']:.2f}" == stat(page, "Refunded")
    assert str(s["Converted (customers who paid)"]) == stat(page, "Converted") == "2"
    assert str(s["Leads"]) == stat(page, "Leads")
    assert f"{round(s['Lead conversion'] * 100)}%" == stat(page, "Lead conversion")
    assert f"${s['Discounts given']:.2f}" == stat(page, "Discount given") == "$5.00"


async def test_each_sheet_adds_up_to_its_figure(admin, session, outlet):
    await _mix(session, outlet)
    wb = _book(admin)
    s = _summary(wb)
    orders = _rows(wb["Orders"])
    assert len(orders) == s["Paid orders"]
    assert sum(o["Kept"] for o in orders) == s["Revenue"]
    assert sum(o["Discount"] or 0 for o in orders) == s["Discounts given"]
    late = next(o for o in orders if o["Order"] == "REP-LATE")
    assert late["Came from"] == "Meta Ad" and late["State"] == "Maryland"
    assert late["Customer's order"] == "1st" and late["Came in (group)"] != "These dates"
    assert late["What they ordered"] == "2× Dosa" and late["Items"] == 2
    # The totals row is the same money again, in bold, after the orders.
    total = [r for r in wb["Orders"].iter_rows(values_only=True) if str(r[0]).startswith("Total (")]
    assert total and total[0][21] == s["Revenue"]

    leads = _rows(wb["Leads"])
    assert len(leads) == s["Leads"]
    paid = sum(1 for lead in leads if lead["Paid"] == "Yes")
    assert paid / len(leads) == s["Lead conversion"]

    refunds = _rows(wb["Refunds"])
    assert sum(r["Refunded"] for r in refunds) == s["Refunded"]

    came_in = _rows(wb["Came in"])
    assert sum(r["Buyers"] for r in came_in) == s["Converted (customers who paid)"]
    funnel = {r["Step"]: r["Customers"] for r in _rows(wb["Funnel"]) if r["Customers"] is not None}
    assert funnel["Converted"] == s["Converted (customers who paid)"]


async def test_a_shero_food_training_enquiry_is_not_an_smo_lead(admin, session, outlet):
    """SFT has its own dashboard (owner, 14 Dec 2026): an SFT enquiry on the
    shared number is in neither SMO US's Leads card nor its report."""
    from app.db.models import SftLead

    await _mix(session, outlet)
    session.add(Customer(whatsapp_number="15551110009", name="SFT asker", created_at=NOW,
                         stage_timestamps={"New Enquiry": NOW.isoformat()}))
    session.add(SftLead(whatsapp_number="15551110009", name="SFT asker", source="WhatsApp",
                        stage="new", pay_token="rep-sft-1"))
    await session.flush()
    page = admin.get("/admin/?range=7").text
    s = _summary(_book(admin))
    assert str(s["Leads"]) == stat(page, "Leads") == "3"
    assert "  Shero Food Training enquiries" not in s and "SFT who messaged" not in page
    assert "Shero Food Training: " not in page
    assert all(r["Customer"] != "SFT asker" for r in _rows(_book(admin)["Leads"]))
    assert f"{round(s['Lead conversion'] * 100)}%" == stat(page, "Lead conversion") == "33%"


async def test_a_name_that_looks_like_a_formula_stays_text(admin, session, outlet):
    await _mix(session, outlet)
    ws = _book(admin)["Leads"]
    cells = [c for row in ws.iter_rows() for c in row if isinstance(c.value, str) and "HYPERLINK" in c.value]
    assert cells and all(c.data_type == "s" for c in cells)


async def test_by_lead_date_the_report_follows(admin, session, outlet):
    await _mix(session, outlet)
    page = admin.get("/admin/?range=7&by=lead").text
    s = _summary(_book(admin, "range=7&by=lead"))
    assert str(s["Converted (customers who paid)"]) == stat(page, "Converted")
    assert "Came in" not in _book(admin, "range=7&by=lead").sheetnames


def test_the_dashboard_links_its_own_dates_to_the_report(admin):
    page = admin.get("/admin/?range=30&by=lead").text
    link = page.split("data-report-download", 1)[0].rsplit("<a ", 1)[1]
    assert "/admin/report.xlsx?range=30&amp;by=lead" in link or "/admin/report.xlsx?range=30&by=lead" in link
    assert "Download report" in page


def test_an_empty_range_is_still_a_report(admin):
    s = _summary(_book(admin, "range=custom&from=2020-01-01&to=2020-01-02"))
    assert s["Paid orders"] == 0 and s["Leads"] == 0


def test_smo_india_has_its_own_report(admin):
    res = admin.get("/dst/admin/report.xlsx?range=7")
    assert res.status_code == 200 and "SMO-India-report" in res.headers["content-disposition"]
    assert load_workbook(io.BytesIO(res.content))["Summary"]["A1"].value == "SMO India report"


@pytest.fixture(autouse=True)
def _orders_on_the_day_paid(monkeypatch):
    """These tests cover the paid basis (orders and revenue on the day paid,
    SMO India's rule). SMO US counts on delivery: see
    tests/services/test_delivery_basis.py."""
    from app.core import tenants as _tenants
    from app.core.config import settings_for as _settings_for
    monkeypatch.setattr(_settings_for(_tenants.US), "order_basis", "paid")
