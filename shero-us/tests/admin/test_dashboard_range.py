"""The Dashboard's date range: one control in the header, before the status
pills, that narrows the page's figures to a preset or a From-To range."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.db.models import AdminUser, Customer, Order, OrderStage, PaymentStatus
from app.db.session import get_session

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=60)


@pytest.fixture
def admin(session):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


@pytest.fixture
async def history(session, outlet):
    """One customer and paid order from today, one from 60 days ago."""
    for tag, when, total in (("NEW", NOW, "100"), ("OLD", OLD, "40")):
        person = Customer(whatsapp_number=f"1732555{'01' if tag == 'NEW' else '02'}00",
                          name=f"Range {tag}", created_at=when,
                          stage_timestamps={"New Enquiry": when.isoformat()})
        session.add(person)
        await session.flush()
        session.add(Order(order_number=f"RANGE-{tag}", customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal(total), total=Decimal(total),
                          payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          paid_at=when, created_at=when))
    await session.flush()


def stat(html: str, label: str) -> str:
    """The value under a stat card's label."""
    block = html.split(f">{label}</div>", 1)[1]
    return re.search(r'tabular-nums[^>]*>\s*([^<]+?)\s*</div>', block).group(1)


def test_the_range_control_sits_in_the_header_before_the_status_pills(admin):
    page = admin.get("/admin/").text
    header = page.split('<header class="sticky', 1)[1].split("</header>", 1)[0]
    assert "data-dashboard-range" in header
    for pill in ("data-comment-toggle", "Bot off", "Test mode", "Keywords only"):
        if pill in header:
            assert header.index("data-dashboard-range") < header.index(pill)
    # Every quick range plus a From-To; All time by default, so the page opens as before.
    for label in ("Today", "Last 7 days", "Last 30 days", "This month", "All time"):
        assert re.search(rf'data-range-preset[^>]*>{label}</button>', header)
    assert 'value="all" data-range-preset aria-pressed="true"' in header
    assert 'value="custom"' in header and 'name="from"' in header
    assert re.search(r'data-range-pill>All time<', header)
    assert "data-dashboard-showing" not in page


def test_all_time_counts_everything(admin, history):
    page = admin.get("/admin/").text
    assert stat(page, "Paid orders") == "2"
    assert "RANGE-NEW" in page and "RANGE-OLD" in page
    assert ">Last 30 days</div>" in page          # the all-time layout is unchanged


def test_a_preset_narrows_every_dated_figure(admin, history):
    page = admin.get("/admin/?range=7").text
    assert stat(page, "Paid orders") == "1"
    assert stat(page, "Revenue") == "$100.00"
    assert stat(page, "Average order") == "$100.00"
    assert stat(page, "New customers") == "1"
    assert "RANGE-NEW" in page and "RANGE-OLD" not in page
    assert "Showing <b" in page and "Last 7 days" in page
    assert 'value="7" data-range-preset aria-pressed="true"' in page
    assert re.search(r'data-range-pill>Last 7 days<', page)


def test_custom_dates_cover_both_ends(admin, history):
    day = OLD.astimezone().date()
    first, last = (day - timedelta(days=1)).isoformat(), (day + timedelta(days=1)).isoformat()
    page = admin.get(f"/admin/?range=custom&from={first}&to={last}").text
    assert stat(page, "Paid orders") == "1"
    assert "RANGE-OLD" in page and "RANGE-NEW" not in page
    # The dates come back into the inputs, and the pill names them.
    assert f'value="{first}"' in page and f'value="{last}"' in page
    assert re.search(r'data-range-pill>\d\d \w{3} – \d\d \w{3}<', page)


def test_an_empty_range_says_so(admin, history):
    page = admin.get("/admin/?range=custom&from=2020-01-01&to=2020-01-31").text
    assert stat(page, "Paid orders") == "0"
    assert "No orders in this date range." in page


def test_smo_india_dashboard_has_the_same_range(admin):
    page = admin.get("/dst/admin/?range=today").text
    assert "data-dashboard-range" in page and "Showing <b" in page
