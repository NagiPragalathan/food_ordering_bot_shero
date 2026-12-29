"""SMO India's Dashboard in SMO US's layout (owner, 18 Dec 2026: "SMO US UI,
apply to the SMO India"): the same eight KPI cards, order status, customer
mix, cuisine contribution, targets, day-wise and the funnels, on India's own
rules: every order here is a booked (paid) order on the day paid, IST."""

from __future__ import annotations

import re

from tests.admin.test_india_dashboard import RANGE, _order, admin, december, utc  # noqa: F401

PAGE = f"/dst/admin/?{RANGE}"


def _block(html: str) -> str:
    return html.split("data-biz-cards", 1)[1].split("data-biz-details", 1)[0]


def check_funnels(block: str):
    """The three funnels by name, in this order, in one row (22 Dec 2026)."""
    row = block.split("data-funnels>", 1)[1].split("<script>", 1)[0]
    assert re.findall(r"<h2[^>]*>([^<]+)</h2>", row) == \
        ["New Enquiries Funnel", "Reorder Funnel", "Uploaded Leads Funnel"]
    assert "WhatsApp conversion funnel" not in block and "xl:grid-cols-3" in block


def check_run_rate_place(block: str):
    """Run Rate comes right after Customer mix, before Cuisine contribution
    (22 Dec 2026), titled "Run Rate"."""
    places = [block.index(k) for k in ("data-order-status", "data-customer-mix", "data-rnr>",
                                       "data-cuisine-contribution", "data-day-wise")]
    assert places == sorted(places)
    assert re.search(r"<h2[^>]*>([^<]+)</h2>", block.split("data-rnr>", 1)[1]).group(1) == "Run Rate"


def test_india_has_the_us_layout(admin, december):  # noqa: F811
    html = admin.get(PAGE).text
    block = _block(html)
    assert re.findall(r'data-us-card="([a-z-]+)"', block) == \
        ["ad-spend", "leads", "cpl", "booked", "delivered", "new-orders", "repeat-orders", "revenue", "roas", "cost-per-order",
         "conversion", "repeat-rate"]
    for module in ("data-order-status", "data-customer-mix", "data-cuisine-contribution",
                   "data-rnr>", "data-day-wise", "data-conversion-funnel", "data-reorder-funnel"):
        assert module in block, module
    # The RNR card has the targets (22 Dec 2026): Target vs achievement is SFT's only.
    assert "data-target-achievement" not in html and 'id="rnr"' in block
    # Off since 22 Dec 2026: the small Run rate card and Buyers by month.
    assert 'data-us-card="run-rate"' not in html and "data-came-in" not in html
    check_funnels(block)
    check_run_rate_place(block)
    # The rest of India's cards are below, once each; the old funnels are not repeated.
    more = html.split("data-biz-details", 1)[1]
    for key in ("lead-to-order", "unpaid", "kitchen", "to-deliver", "cancelled", "discounts", "dishes", "repeat"):
        assert html.count(f'data-us-card="{key}"') == 1 and f'data-us-card="{key}"' in more, key
    assert ">Drop-off funnel<" not in html and html.count("data-reorder-funnel") == 1


def test_india_modules_add_up_to_its_kpis(admin, december):  # noqa: F811
    block = _block(admin.get(PAGE).text)

    def legend(label):
        return re.search(rf'<dt[^>]*>{label}</dt><dd[^>]*>(\d+)', block.split("data-order-status", 1)[1]).group(1)
    # Two paid orders in 1-15 Dec: one delivered, one still at the kitchen; one never paid.
    assert [legend(k) for k in ("Delivered", "Open", "Cancelled")] == ["1", "1", "0"]
    status = block.split("data-order-status", 1)[1].split("data-customer-mix", 1)[0]
    assert "0 waiting for the kitchen · 1 at the kitchen · 0 out for delivery" in status
    assert "Not paid: 1 placed, never paid (₹183.00)" in status
    mix = block.split("data-customer-mix", 1)[1].split("data-rnr>", 1)[0]
    assert sum(int(n) for n in re.findall(r'<b class="tabular-nums">(\d+)</b>', mix)) == 2
    assert "booked order" in mix
    total = block.split("data-day-wise", 1)[1].split("data-total-row", 1)[1].split("</tr>", 1)[0]
    assert ">2<" in total and ">1<" in total and "₹502.00" in total       # booked, delivered, 240 + 262
    cuisines = block.split("data-cuisine-contribution", 1)[1].split("data-day-wise", 1)[0]
    assert "₹502.00" in cuisines


async def test_india_conversion_is_new_customers_first_orders_over_leads(admin, december, session):  # noqa: F811
    """Client review, 28 Dec 2026: new customer conversion = first orders from
    new customers ÷ new leads (repeat orders never count), against SMO India's
    3% target; repeat rate beside it, over the full history."""
    from app.db.models import Customer
    day = utc(2026, 12, 5, 6)
    for n in range(2):
        session.add(Customer(whatsapp_number=f"9198400077{n:02d}", name=f"Lead {n}", created_at=day,
                             lead_source="WhatsApp", stage_timestamps={"New Enquiry": day.isoformat()}))
    await session.flush()
    block = _block(admin.get(PAGE).text)

    def number(key):
        part = block.split(f'data-us-card="{key}"', 1)[1]
        return re.search(r'text-2xl[^>]*>\s*([^<]+?)\s*<', part).group(1)
    new, leads = int(number("new-orders")), int(number("leads"))
    assert leads > 0
    assert number("conversion") == "%.1f%%" % (100 * new / leads)
    short = re.search(r"data-kpi-short>([^<]*)<", block.split('data-us-card="conversion"', 1)[1]).group(1)
    assert short == f"{new} new orders ÷ {leads} leads · target 3%", short
    assert "of" in re.search(r"data-kpi-short>([^<]*)<",
                             block.split('data-us-card="repeat-rate"', 1)[1]).group(1)
    # Two rows: six, then six (the small Run rate card is off, 22 Dec 2026).
    second = block.split('data-kpi-row="2"', 1)[1].split("data-order-status", 1)[0]
    assert len(re.findall(r'data-us-card="([a-z-]+)"', second)) == 6
    assert "lg:grid-cols-6" in block.split('data-kpi-row="2"', 1)[0][-200:]
    assert "data-kpi-weeks" in block
    table = block.split("data-kpi-weeks", 1)[1].split("</section>", 1)[0]
    assert ["Target %" in table, "Conversion %" in table, "Actual repeat rate" in table] == [True] * 3


async def test_india_uploaded_leads_have_their_own_funnel(admin, december, session):  # noqa: F811
    """Owner, 21 Dec 2026: "separate funnel to the uploaded leads actual stage".
    Three uploaded people: one still at New Enquiry, one at Cart Created (went
    past Details and Cuisine), one Not Serviceable after Details. A messaged lead
    stays out of it, and the uploads stay out of the leads funnel."""
    from app.db.models import Customer
    day = utc(2026, 12, 5, 6)
    at = day.isoformat()
    for n, stage, stamps in (
            (0, "New Enquiry", {"New Enquiry": at}),
            (1, "Cart Created", {"New Enquiry": at, "Cart Created": at}),
            (2, "Not Serviceable", {"New Enquiry": at, "Details Captured": at, "Not Serviceable": at})):
        session.add(Customer(whatsapp_number=f"9198400088{n:02d}", name=f"Upload {n}", created_at=day,
                             lead_source="Upload: old db", lead_stage=stage, stage_timestamps=stamps))
    session.add(Customer(whatsapp_number="919840008899", name="Messaged", created_at=day,
                         lead_source="WhatsApp", lead_stage="New Enquiry", stage_timestamps={"New Enquiry": at}))
    await session.flush()
    block = _block(admin.get(PAGE).text)
    box = block.split("data-uploaded-funnel", 1)[1].split("</section>", 1)[0]

    def count(stage):
        part = box.split(f'data-uploaded-step="{stage}"', 1)[1].split("</li>", 1)[0]
        return int(re.search(r'tabular-nums text-stone-900">(\d+)', part).group(1))
    assert [count(s) for s in ("New Enquiry", "Details Captured", "Cuisine Selected", "Cart Created",
                               "Outlet Selected", "Converted")] == [3, 2, 1, 1, 0, 0]
    assert "origin=uploaded" in box and "stage=Cart+Created" in box
    leads = block.split("data-conversion-funnel", 1)[1].split("</section>", 1)[0]
    assert "Upload 0" not in leads


async def test_india_shows_this_month_s_run_rate_whatever_the_dates(admin, december, session,  # noqa: F811
                                                                    monkeypatch):
    """Owner, 21 Dec 2026: "Run Rate in SMO India?" - the Dashboard opens on
    dates that cross months (no pace of their own): this month's run rate shows,
    in the RNR card, from this month so far."""
    from datetime import date, datetime, timedelta
    from decimal import Decimal
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from app.admin.routes import dashboard
    from app.core import tenants
    from app.core.config import settings_for
    from app.services import targets
    from tests.services.test_rnr import _cell, card_of
    # This month so far, as India counts it: 1-15 Dec of the fixture = 2 booked, Rs 502.
    with tenants.use(tenants.DST):
        rows, _ = await dashboard._india_month_days(session, date(2026, 12, 1), date(2026, 12, 15))
        assert (sum(d["figures"].completed for d in rows), sum(d["figures"].revenue for d in rows)) == \
            (2, Decimal("502.00"))
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    month = today.strftime("%Y-%m")
    monkeypatch.setattr(settings_for(tenants.DST), "dashboard_targets",
                        '{"%s":{"orders":30,"revenue":"9000"}}' % month)

    async def so_far(session, first, last):
        return [{"day": first, "figures": SimpleNamespace(completed=3, revenue=Decimal("1200"))}], None
    monkeypatch.setattr(dashboard, "_india_month_days", so_far)
    # The two months before this one: dates with no pace of their own.
    last = today.replace(day=1) - timedelta(days=1)
    first = last.replace(day=1) - timedelta(days=1)
    card = card_of(admin.get(f"/dst/admin/?range=custom&from={first}&to={last}").text)
    want = targets.month_pace(today, 3, Decimal("1200"), {month: {"orders": 30, "revenue": "9000"}})
    assert _cell(card, "target", "orders") == "30" and _cell(card, "target", "revenue") == "₹9,000.00"
    assert _cell(card, "actual", "orders") == "3 10.0% of target"
    assert _cell(card, "actual", "revenue") == "₹1,200.00 13.3% of target"
    assert _cell(card, "per-day", "orders") == f"{3 / want.days_gone:.2f} / day"
    assert _cell(card, "projected", "revenue").replace(",", "") == f"₹{want.revenue_rate}"
    assert round(float(_cell(card, "projected-pct", "orders").split("%")[0])) == want.orders_pct


async def test_india_cuisine_is_the_menu_tab_of_most_of_the_order(session):
    from app.services.business_orders import cuisine_of
    tabs = {"idly": "Breakfast", "biryani": "Biryani"}
    lines = [{"retailer_id": "idly", "unit_price": "40", "quantity": 2},
             {"retailer_id": "biryani", "unit_price": "250", "quantity": 1},
             {"retailer_id": "gone", "unit_price": "10", "quantity": 1}]
    assert cuisine_of(lines, tabs) == "Biryani"
    assert cuisine_of([], tabs) == "Other"


def test_india_settings_has_its_own_targets(admin):  # noqa: F811
    page = admin.get("/dst/admin/settings").text
    assert 'id="targets"' in page and "/dst/admin/targets" in page


def test_india_customer_mix_shares_are_of_booked_orders(admin, december):  # noqa: F811
    """Seen locally 18 Dec 2026: 7 new of 11 booked read as 175% (divided by
    the 4 delivered). The two shares are of the booked orders and add up to 100%."""
    block = _block(admin.get(PAGE).text)
    mix = block.split("data-customer-mix", 1)[1].split("data-rnr>", 1)[0]
    shares = [float(x) for x in re.search(
        r'aria-label="New customers ([\d.]+)%, existing customers ([\d.]+)%"', mix).groups()]
    assert shares and abs(sum(shares) - 100) < 0.2 and all(x <= 100 for x in shares), shares


def test_india_cards_follow_its_own_saved_order(admin, december, monkeypatch):  # noqa: F811
    from app.core import tenants
    from app.core.config import settings_for
    order = ["roas", "revenue", "booked", "delivered", "cpl", "leads", "ad-spend", "new-orders", "repeat-orders"]
    monkeypatch.setattr(settings_for(tenants.DST), "dashboard_kpi_order", ",".join(order))
    block = _block(admin.get(PAGE).text)
    assert re.findall(r'data-us-card="([a-z-]+)"', block)[:9] == order


def test_smo_us_order_times_say_they_are_eastern(admin, december):  # noqa: F811
    """Owner, 18 Dec 2026: "change the delivered time of SMO US orders to EST":
    every step on an order (Delivered included) carries its zone."""
    us = admin.get("/admin/orders?q=DST-DONE-1").text
    line = us.split("data-order-timeline", 1)[1].split("</ol>", 1)[0]
    assert re.search(r"Delivered</span>\s*<span[^>]*>\s*06 Dec 01:00 EST", line), line   # 06:00 UTC
    dst = admin.get("/dst/admin/orders?q=DST-DONE-1").text
    assert "06 Dec 11:30 IST" in dst.split("data-order-timeline", 1)[1].split("</ol>", 1)[0]


async def test_india_booked_card_says_how_orders_were_paid(admin, december, session):  # noqa: F811
    """Owner, 21 Dec 2026: "how many orders paid via QR Code" - recorded on
    each order, split in the Booked Orders card's Details."""
    from sqlalchemy import select

    from app.core import tenants
    from app.db.models import Order
    with tenants.use(tenants.DST):
        done = await session.scalar(select(Order).where(Order.order_number == "DST-DONE-1"))
        done.payment_method = "upi:qr"            # paid 6 Dec, in the dates
        await session.flush()
    card = _block(admin.get(PAGE).text).split('data-us-card="booked"', 1)[1].split("</details>", 1)[0]
    rows = dict(re.findall(r'<td class="[^"]*">([^<]+)</td><td class="[^"]*">([^<]*)</td>', card))
    assert "Paid by" in rows and rows["UPI QR"] == "1" and rows["Not recorded"] == "1"
