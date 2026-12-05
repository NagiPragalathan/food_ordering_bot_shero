"""The Nudges page's Report tab: for each stage, what was sent in a date
range, what WhatsApp did with it, what customers answered and who ordered
afterwards; and the same table as a CSV."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.db.models import Customer, NudgeSend, Order, OrderStage, PaymentStatus
from app.services.nudges import report
from tests.admin.test_nudges_admin import admin  # noqa: F401  (signed-in client)

NOW = datetime.now(timezone.utc)


def _send(person, stage, *, kind="stage", days_ago=1, status="sent", delivery=None, reply=None):
    return NudgeSend(customer_id=person.id, kind=kind, stage=stage, attempt=1,
                     template="shero_nudge_x", status=status,
                     sent_at=NOW - timedelta(days=days_ago), delivery_status=delivery, reply=reply)


@pytest.fixture
async def sends(session, outlet):
    """Cart Created: Asha got the stage message (read, tapped Later) and a
    follow-up, then paid. Ben's was delivered. Cara's failed. An old one, 60
    days back, is outside "last 30 days"."""
    asha = Customer(whatsapp_number="17325558001", name="Asha Rao")
    ben = Customer(whatsapp_number="17325558002", name="Ben Shah")
    cara = Customer(whatsapp_number="17325558003", name="Cara Lee")
    session.add_all([asha, ben, cara])
    await session.flush()
    session.add_all([
        _send(asha, "Cart Created", days_ago=3, delivery="read", reply="Later"),
        _send(asha, "Cart Created", kind="later", days_ago=2, delivery="delivered"),
        _send(ben, "Cart Created", days_ago=2, delivery="delivered"),
        _send(cara, "Cart Created", days_ago=2, status="failed"),
        _send(ben, "New Enquiry", days_ago=60, delivery="read"),
        Order(order_number="NR-1", customer_id=asha.id, outlet_id=outlet.id, items=[],
              item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
              payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
              paid_at=NOW - timedelta(days=1), created_at=NOW - timedelta(days=1)),
        # Paid BEFORE his message: not an order the nudge brought.
        Order(order_number="NR-2", customer_id=ben.id, outlet_id=outlet.id, items=[],
              item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
              payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
              paid_at=NOW - timedelta(days=10), created_at=NOW - timedelta(days=10)),
    ])
    await session.flush()


def _row(rows, stage):
    return next(r for r in rows if r.stage == stage)


async def test_each_stage_counts_its_own_messages(session, sends):
    rows = await report.build(session, NOW - timedelta(days=30), NOW)
    cart = _row(rows, "Cart Created")
    assert (cart.stage_sent, cart.followups_sent, cart.failed) == (2, 1, 1)
    assert (cart.delivered, cart.read, cart.replied) == (3, 1, 1)
    assert cart.replies == {"Later": 1} and cart.replies_text == "Later 1"
    assert (cart.customers, cart.ordered, cart.ordered_percent) == (2, 1, 50)
    # Every stage is listed, in the journey's order, also with nothing sent.
    enquiry = _row(rows, "New Enquiry")
    assert enquiry.sent == 0 and enquiry.ordered_percent is None
    assert [r.stage for r in rows][:len(report.STAGES)] == list(report.STAGES)
    whole = report.total(rows)
    assert (whole.stage_sent, whole.followups_sent, whole.failed, whole.read) == (2, 1, 1, 1)


async def test_the_dates_decide_what_is_counted(session, sends):
    everything = await report.build(session)
    assert _row(everything, "New Enquiry").stage_sent == 1
    two_days = await report.build(session, NOW - timedelta(days=2, hours=1), NOW)
    assert _row(two_days, "Cart Created").stage_sent == 1          # Asha's was 3 days back


async def test_the_report_tab_and_its_csv(admin, session, sends):  # noqa: F811
    page = admin.get("/admin/nudges?tab=report")
    assert page.status_code == 200 and "Nudges by stage" in page.text
    assert "Last 30 days" in page.text and "Download CSV" in page.text
    row = re.search(r'data-report-stage="Cart Created".*?</tr>', page.text, re.S).group(0)
    assert [int(n) for n in re.findall(r">(\d+)<", row)][:5] == [2, 1, 1, 3, 1]
    assert "Later 1" in row and "50%" in row

    assert "report.csv?range=30" in page.text
    sheet = admin.get("/admin/nudges/report.csv?range=30")
    assert sheet.status_code == 200 and sheet.headers["content-type"].startswith("text/csv")
    lines = sheet.text.lstrip("﻿").splitlines()
    assert lines[1].startswith("Stage,Stage message sent,Follow-ups sent")
    assert "Cart Created,2,1,1,3,1,1,Later 1,2,1,50%" in lines

    # All time brings the old New Enquiry message in; a day with nothing says so.
    assert re.search(r'data-report-stage="New Enquiry".*?>1<', admin.get(
        "/admin/nudges?tab=report&range=all").text, re.S)
    quiet = admin.get("/admin/nudges?tab=report&from=2020-01-01&to=2020-01-02").text
    assert "No nudges were sent in these dates" in quiet
