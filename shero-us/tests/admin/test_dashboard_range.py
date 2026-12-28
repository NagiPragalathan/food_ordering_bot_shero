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
    assert stat(page, "Leads") == "1"                     # only today's lead
    steps = funnel(page)
    assert steps["New Enquiry"] == 1 and steps["Converted"] == 0


def test_all_time_is_the_same_in_both_modes(admin, late_convert):
    def numbers(by):
        page = admin.get(f"/admin/?by={by}").text
        return stat(page, "Leads"), funnel(page)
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


def test_the_welcome_banner_has_no_summary_sentence(admin, history):
    """Owner, 16 Dec 2026: "this text not needed": the cards say it."""
    for url in ("/admin/?range=7", "/admin/"):
        page = admin.get(url).text
        assert "new lead(s) in these dates." not in page
        assert "people have messaged the bot." not in page
        assert "waiting to be delivered." not in page.split("data-channel", 1)[0]


async def test_a_test_payment_is_no_order_revenue_or_conversion(admin, session, outlet):
    """Production, December 2026: the Dashboard counted 6 conversions; one
    was a test payment (the test payment page charges nobody)."""
    for n, (session_id, intent) in enumerate((("cs_live_1", "pi_1"), ("mock_cs_test", None),
                                              (None, None))):   # no Stripe session: Razorpay
        person = Customer(whatsapp_number=f"1732555060{n}", name=f"Payer {n}", created_at=OLD,
                          stage_timestamps={"New Enquiry": OLD.isoformat(),
                                            "Converted": NOW.isoformat()})
        session.add(person)
        await session.flush()
        session.add(Order(order_number=f"PAY-{n}", customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                          payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          stripe_session_id=session_id, stripe_payment_intent_id=intent,
                          paid_at=NOW, created_at=NOW))
    await session.flush()
    page = admin.get("/admin/?range=7").text
    assert stat(page, "Paid orders") == "2"            # the live one and the Razorpay one
    assert stat(page, "Revenue") == "$20.00"
    assert stat(page, "Converted") == "2"
    assert funnel(page)["Converted"] == 2


async def test_an_order_marked_test_is_no_order_revenue_or_conversion(admin, session, outlet):
    """Production, December 2026: a team member's real-card test orders on
    SMO US counted as sales. Marked test, they leave every figure."""
    for n, marked in enumerate((False, True)):
        person = Customer(whatsapp_number=f"1732555080{n}", name=f"Marked {n}", created_at=OLD,
                          stage_timestamps={"New Enquiry": OLD.isoformat()})
        session.add(person)
        await session.flush()
        session.add(Order(order_number=f"MARK-{n}", customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                          payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          stripe_session_id=f"cs_live_m{n}", stripe_payment_intent_id=f"pi_m{n}",
                          paid_at=NOW, created_at=NOW, marked_test=marked))
    await session.flush()
    page = admin.get("/admin/?range=7").text
    assert stat(page, "Paid orders") == "1"
    assert stat(page, "Revenue") == "$10.00"
    assert stat(page, "Converted") == "1"


async def _person(session, outlet, n, *, created, status, session_id="cs_live", intent="pi",
                  stamps=("New Enquiry", "Converted")):
    person = Customer(whatsapp_number=f"1732555070{n}", name=f"Rule {n}", created_at=created,
                      stage_timestamps={k: created.isoformat() for k in stamps})
    session.add(person)
    await session.flush()
    if status:
        session.add(Order(order_number=f"RULE-{n}", customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                          payment_status=status, stage=OrderStage.DELIVERED,
                          stripe_session_id=f"{session_id}_{n}", stripe_payment_intent_id=intent,
                          paid_at=created, created_at=created))
    await session.flush()
    return person


async def test_converted_means_a_real_paid_order_on_every_page(admin, session, outlet):
    """One rule everywhere. Production: the stage stamp counted a refunded
    customer and missed one marked paid by hand, so the Dashboard, its
    funnel and the Customers page could each say a different number."""
    await _person(session, outlet, 1, created=NOW, status=PaymentStatus.PAID)
    await _person(session, outlet, 2, created=NOW, status=PaymentStatus.REFUNDED)      # stamp, no paid order
    await _person(session, outlet, 3, created=NOW, status=PaymentStatus.PAID,
                  stamps=("New Enquiry",))                                           # paid, no stamp
    await _person(session, outlet, 4, created=NOW, status=PaymentStatus.PAID,
                  session_id="mock_cs", intent=None)                                 # a test payment
    await _person(session, outlet, 5, created=NOW, status=None, stamps=("New Enquiry",))
    for query in ("?range=7&by=lead", "?range=7&by=converted", ""):
        page = admin.get(f"/admin/{query}").text
        assert funnel(page)["Converted"] == 2, query
        assert stat(page, "Converted") == "2", query
    customers = admin.get("/admin/customers").text
    assert stat(customers, "Paying") == "2"
    paid_list = admin.get("/admin/customers?activity=paid").text
    assert "Rule 1" in paid_list and "Rule 3" in paid_list
    assert "Rule 2" not in paid_list and "Rule 4" not in paid_list


async def test_by_conversion_date_the_funnel_shows_counts_not_a_rate(admin, session, outlet):
    """This month's payers mostly came in earlier: 6 payers beside 123 new
    customers read as "5% converted" when none of the 123 had paid."""
    await _person(session, outlet, 6, created=OLD, status=None, stamps=("New Enquiry",))
    old = await _person(session, outlet, 7, created=OLD, status=None, stamps=("New Enquiry",))
    session.add(Order(order_number="RULE-7", customer_id=old.id, outlet_id=outlet.id, items=[],
                      item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      stripe_session_id="cs_7", stripe_payment_intent_id="pi_7",
                      paid_at=NOW, created_at=NOW))
    for n in (8, 9):
        await _person(session, outlet, n, created=NOW, status=None, stamps=("New Enquiry",))
    await session.flush()
    page = admin.get("/admin/?range=7&by=converted").text
    block = page.split(">Drop-off funnel<", 1)[1].split("</section>", 1)[0]
    assert funnel(page)["New Enquiry"] == 2 and funnel(page)["Converted"] == 1
    assert "%</span>" not in block                                   # no "50%"
    note = " ".join(block.split("data-funnel-note>", 1)[1].split("</p>", 1)[0].split())
    assert "Of the <b>2</b> new lead(s) in these dates, <b>0</b> have paid so far." in note
    # By lead it is one group of people, so the percentages are a real rate.
    lead = admin.get("/admin/?range=7&by=lead").text
    lead_block = lead.split(">Drop-off funnel<", 1)[1].split("</section>", 1)[0]
    assert "%</span>" in lead_block and "data-funnel-note" not in lead_block
    assert funnel(lead)["Converted"] == 0


async def test_new_this_week_is_the_dashboard_s_last_7_days(admin, session, outlet):
    await _person(session, outlet, 0, created=NOW, status=None, stamps=("New Enquiry",))
    await _person(session, outlet, 1, created=OLD, status=None, stamps=("New Enquiry",))
    dash = admin.get("/admin/?range=7&by=lead").text
    assert stat(admin.get("/admin/customers").text, "New this week") == stat(dash, "Leads") == "1"


async def test_the_customers_page_dates_match_the_dashboard(admin, session, outlet):
    """The client compared December on both pages: 6 on the Dashboard, 11 on
    Customers, which had no dates at all. Now the same dates give the same
    numbers, and the list shows who they are."""
    await _person(session, outlet, 1, created=OLD, status=PaymentStatus.PAID)          # came before
    paid_now = await _person(session, outlet, 2, created=OLD, status=None)
    session.add(Order(order_number="RULE-2", customer_id=paid_now.id, outlet_id=outlet.id,
                      items=[], item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      stripe_session_id="cs_2", stripe_payment_intent_id="pi_2",
                      paid_at=NOW, created_at=NOW))                                      # paid in range
    await _person(session, outlet, 3, created=NOW, status=None, stamps=("New Enquiry",))  # came in range
    await _person(session, outlet, 4, created=NOW, status=PaymentStatus.PAID,
                  session_id="mock_cs", intent=None)                                   # test payment
    await session.flush()
    dash = admin.get("/admin/?range=7&by=converted").text
    paid = admin.get("/admin/customers?range=7&date=paid").text
    assert stat(paid, "Paying") == stat(dash, "Converted") == "1"
    assert "Rule 2" in paid and "Rule 1" not in paid and "Rule 4" not in paid
    came = admin.get("/admin/customers?range=7&date=came").text
    lead = admin.get("/admin/?range=7&by=lead").text
    assert stat(came, "New customers") == stat(lead, "Leads") == "2"
    assert "Rule 3" in came and "Rule 4" in came and "Rule 2" not in came
    # The control keeps the search and filters; the filters keep the dates.
    page = admin.get("/admin/customers?range=7&date=paid&stage=Converted&q=Rule").text
    assert 'name="stage" value="Converted"' in page and 'name="q" value="Rule"' in page
    assert 'name="range" value="7"' in page and 'name="date" value="paid"' in page
    # No dates: the page as before.
    plain = admin.get("/admin/customers").text
    assert stat(plain, "Customers") is not None and stat(plain, "New this week") is not None


async def test_the_customers_csv_follows_the_dates(admin, session, outlet):
    await _person(session, outlet, 1, created=OLD, status=PaymentStatus.PAID)
    await _person(session, outlet, 3, created=NOW, status=None, stamps=("New Enquiry",))
    csv_all = admin.get("/admin/customers/export.csv").text
    csv_new = admin.get("/admin/customers/export.csv?range=7&date=came").text
    assert "Rule 1" in csv_all and "Rule 3" in csv_all
    assert "Rule 3" in csv_new and "Rule 1" not in csv_new


async def test_leads_meta_leads_conversion_rate_and_repeat_customers(admin, session, outlet):
    """The lead tiles: every lead and those a Meta ad brought, the share of
    this range's leads who paid (test payments are no payment), and the
    customers with two or more real paid orders."""
    regular = await _person(session, outlet, 1, created=NOW, status=PaymentStatus.PAID)
    regular.lead_source = "Meta Ad"
    session.add(Order(order_number="RULE-1B", customer_id=regular.id, outlet_id=outlet.id,
                      items=[], item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      stripe_session_id="cs_live_1b", stripe_payment_intent_id="pi_1b",
                      paid_at=NOW, created_at=NOW))                                      # ordered again
    browsing = await _person(session, outlet, 2, created=NOW, status=None, stamps=("New Enquiry",))
    browsing.lead_source = "Meta Ad"
    others = [await _person(session, outlet, 3, created=NOW, status=PaymentStatus.PAID),  # paid once
              await _person(session, outlet, 4, created=NOW, status=PaymentStatus.PAID,
                            session_id="mock_cs", intent=None),                   # test payment only
              await _person(session, outlet, 5, created=OLD, status=PaymentStatus.PAID)]  # came long ago
    for person in others:
        person.lead_source = "WhatsApp"
    await session.flush()

    page = admin.get("/admin/?range=7").text
    assert stat(page, "Leads") == "4" and "2 from Meta ads" in page
    assert stat(page, "Lead conversion") == "50%" and "2 of 4 lead(s) from these dates have paid so far" in page
    assert stat(page, "Repeat customers") == "1"

    everything = admin.get("/admin/").text
    assert stat(everything, "Leads") == "5" and stat(everything, "Lead conversion") == "60%"
    assert stat(everything, "Repeat customers") == "1"


async def test_refunded_counts_money_given_back_and_revenue_is_what_was_kept(admin, session, outlet):
    """Refunded: real refunds on the day they went back. Revenue loses a part
    refund; a full refund leaves the order out of revenue altogether."""
    from sqlalchemy import select

    async def refund(person, amount, when):
        order = await session.scalar(select(Order).where(Order.customer_id == person.id))
        order.refund_amount, order.refunded_at = Decimal(amount), when
        return order

    await refund(await _person(session, outlet, 1, created=NOW, status=PaymentStatus.PAID),
                 "4", NOW)                                                        # part refund
    await refund(await _person(session, outlet, 2, created=NOW, status=PaymentStatus.REFUNDED),
                 "10", NOW)                                                       # full refund
    await refund(await _person(session, outlet, 3, created=NOW, status=PaymentStatus.REFUNDED,
                               session_id="mock_cs", intent=None), "10", NOW)     # test payment
    await refund(await _person(session, outlet, 4, created=OLD, status=PaymentStatus.REFUNDED),
                 "10", OLD)                                                       # long ago
    await session.flush()

    page = admin.get("/admin/?range=7").text
    assert stat(page, "Revenue") == "$6.00"
    assert stat(page, "Refunded") == "$14.00" and "2 order(s), Last 7 days" in page
    everything = admin.get("/admin/").text
    assert stat(everything, "Refunded") == "$24.00" and stat(everything, "Revenue") == "$6.00"


async def test_this_period_s_buyers_split_by_when_they_came_in(admin, session, outlet):
    """A lead from two months ago who pays today is today's sale and that
    month's lead: the Converted card and the report's Came in sheet say so."""
    import io
    from zoneinfo import ZoneInfo

    from openpyxl import load_workbook

    from app.core.config import settings

    late = await _person(session, outlet, 1, created=OLD, status=None)
    session.add(Order(order_number="LATE-1", customer_id=late.id, outlet_id=outlet.id,
                      items=[], item_count=1, dish_total=Decimal("30"), total=Decimal("30"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      stripe_session_id="cs_late", stripe_payment_intent_id="pi_late",
                      paid_at=NOW, created_at=NOW))                                       # pays today
    await _person(session, outlet, 2, created=NOW, status=PaymentStatus.PAID)           # new, pays today
    await _person(session, outlet, 3, created=NOW, status=None, stamps=("New Enquiry",))
    await session.flush()

    page = admin.get("/admin/?range=7").text
    assert stat(page, "Converted") == "2" and "1 new + 1 earlier lead(s)" in page
    assert stat(page, "Lead conversion") == "50%"                 # 1 of the 2 new leads
    assert "by=lead" in page                                      # the cohort view, one click away
    # The table by month is off the page (22 Dec 2026) and stays in the
    # Download report's Came in sheet.
    assert "data-came-in" not in page

    def book(query):
        return load_workbook(io.BytesIO(admin.get(f"/admin/report.xlsx{query}").content))
    rows = [r[:3] for r in book("?range=7")["Came in"].iter_rows(values_only=True)][1:]
    month = OLD.astimezone(ZoneInfo(settings.report_timezone)).strftime("%b %Y")
    assert rows == [("These dates", 1, 10), (month, 1, 30)]
    assert sum(r[1] for r in rows) == 2 and sum(r[2] for r in rows) == 40
    assert "Came in" not in book("").sheetnames                   # all time: nothing to split


@pytest.fixture(autouse=True)
def _orders_on_the_day_paid(monkeypatch):
    """These tests cover the paid basis (orders and revenue on the day paid,
    SMO India's rule). SMO US counts on delivery: see
    tests/services/test_delivery_basis.py."""
    from app.core import tenants as _tenants
    from app.core.config import settings_for as _settings_for
    monkeypatch.setattr(_settings_for(_tenants.US), "order_basis", "paid")
