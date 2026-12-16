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
    header = page.split('<header data-page-header', 1)[1].split("</header>", 1)[0]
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


@pytest.fixture
async def late_convert(session, outlet):
    """A lead from 60 days ago who converted (paid an order) today, and a lead
    from today who has not converted."""
    late = Customer(whatsapp_number="17325550300", name="Late", created_at=OLD,
                    is_converted=True,
                    stage_timestamps={"New Enquiry": OLD.isoformat(),
                                      "Payment Link Sent": NOW.isoformat(),
                                      "Converted": NOW.isoformat()})
    session.add(late)
    await session.flush()
    session.add(Order(order_number="LATE-1", customer_id=late.id, outlet_id=outlet.id, items=[],
                      item_count=1, dish_total=Decimal("25"), total=Decimal("25"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      paid_at=NOW, created_at=NOW))
    session.add(Customer(whatsapp_number="17325550400", name="Fresh", created_at=NOW,
                         stage_timestamps={"New Enquiry": NOW.isoformat()}))
    await session.flush()


def funnel(html: str) -> dict[str, int]:
    block = html.split(">Drop-off funnel<", 1)[1].split("</section>", 1)[0]
    return {stage: int(n) for stage, n in re.findall(
        r'font-medium text-stone-700">([^<]+)</span>\s*<span class="tabular-nums text-stone-500">\s*(\d+)', block)}


def test_converted_is_the_default_and_counts_a_conversion_on_its_day(admin, late_convert):
    page = admin.get("/admin/?range=7").text
    # Converted is the default count-by.
    assert re.search(r'aria-current="true"[^>]*>Converted</a>', page)
    assert "by conversion date" in page
    assert stat(page, "Converted") == "1"                 # the late lead, converted today
    steps = funnel(page)
    assert steps["New Enquiry"] == 1 and steps["Converted"] == 1
    assert steps["Payment Link Sent"] == 1
    # The range form keeps the count-by.
    assert '<input type="hidden" name="by" value="converted">' in page


def test_lead_came_in_counts_only_this_ranges_leads(admin, late_convert):
    page = admin.get("/admin/?range=7&by=lead").text
    assert re.search(r'aria-current="true"[^>]*>Lead came in</a>', page)
    assert "by the date leads came in" in page and "· Lead date" in page
    assert stat(page, "New customers") == "1"             # only today's lead
    steps = funnel(page)
    assert steps["New Enquiry"] == 1 and steps["Converted"] == 0


def test_all_time_is_the_same_in_both_modes(admin, late_convert):
    def numbers(by):
        page = admin.get(f"/admin/?by={by}").text
        return stat(page, "Customers"), funnel(page)
    assert numbers("converted") == numbers("lead")


def test_switching_count_by_keeps_the_range(admin):
    page = admin.get("/admin/?range=custom&from=2026-11-01&to=2026-11-30").text
    links = re.findall(r'href="([^"]*by=lead[^"]*)"', page)
    assert links and all("range=custom" in l and "from=2026-11-01" in l for l in links)


def test_smo_india_dashboard_has_the_same_range(admin):
    page = admin.get("/dst/admin/?range=today").text
    assert "data-dashboard-range" in page and "Showing <b" in page


# --- the funnel and Converted, counted by conversion date ----------------------------------
@pytest.fixture
async def only_an_old_lead_paid(session, outlet):
    """Nobody new this week; a lead from 60 days ago paid three days ago and
    came back today (which rewrites the stage stamps)."""
    paid = NOW - timedelta(days=3)
    person = Customer(whatsapp_number="17325550500", name="Returning", created_at=OLD,
                      is_converted=True,
                      stage_timestamps={"New Enquiry": OLD.isoformat(),
                                        "Converted": (NOW + timedelta(days=30)).isoformat()})
    session.add(person)
    await session.flush()
    session.add(Order(order_number="RETURN-1", customer_id=person.id, outlet_id=outlet.id, items=[],
                      item_count=1, dish_total=Decimal("30"), total=Decimal("30"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      paid_at=paid, created_at=paid))
    await session.flush()


def test_the_funnel_shows_when_nobody_new_messaged(admin, only_an_old_lead_paid):
    page = admin.get("/admin/?range=7").text
    assert "The funnel fills as people message the bot" not in page
    steps = funnel(page)
    assert steps["New Enquiry"] == 0 and steps["Converted"] == 1
    # No percentage of a first step of 0.
    block = page.split(">Drop-off funnel<", 1)[1].split("</section>", 1)[0]
    assert "%</span>" not in block


def test_converted_is_counted_from_paid_orders_so_it_does_not_move(admin, only_an_old_lead_paid):
    # The stage stamp was rewritten to another day; the paid order was three days ago.
    page = admin.get("/admin/?range=7").text
    assert stat(page, "Converted") == "1"
    assert stat(admin.get("/admin/?range=today").text, "Converted") == "0"


def test_a_ranged_dashboard_says_new_customers_in_these_dates(admin, history):
    assert "1 new customer(s) in these dates." in admin.get("/admin/?range=7").text
    assert "customer(s) have messaged the bot." in admin.get("/admin/").text
