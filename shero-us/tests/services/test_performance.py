"""The SMO US Dashboard's performance overview (owner, 18 Dec 2026): KPI row,
order status, customer mix, cuisine contribution, target vs achievement,
day-wise performance and the two funnels, over the whole US business of
1-15 Dec 2026 (tests/services/test_all_orders.py)."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from app.core.config import settings
from app.services import all_orders, performance, rnr, targets
from tests.services.test_all_orders import FIRST, LAST, _client, everything, legend, mix  # noqa: F401
from tests.services.test_delivery_basis import QUERY, december  # noqa: F401
from tests.services.test_rnr import _cell, card_of
from tests.services.test_website_orders import api  # noqa: F401
from tests.admin.test_dashboard_range import stat


def _page(session, query=QUERY) -> str:
    page = _client(session).get(f"/admin/?{query}").text
    return page.split("data-us-channels", 1)[1].split("data-us-details", 1)[0]


async def test_the_kpi_row_is_the_owner_s_seven_cards(session, everything):
    block = _page(session)
    assert re.findall(r'data-us-card="([a-z-]+)"', block) == \
        ["ad-spend", "leads", "cpl", "booked", "delivered", "new-orders", "repeat-orders", "revenue", "roas", "cost-per-order",
         "conversion", "repeat-rate"]
    assert (stat(block, "Booked Orders"), stat(block, "Delivered Orders"), stat(block, "Revenue")) == ("26", "19", "$1295.82")
    # No Meta in tests: spend, CPL and ROAS say so rather than a made-up 0.
    assert stat(block, "Ad spend") == "—" and stat(block, "ROAS") == "—"
    assert stat(block, "New customer conversion") == "—"      # no leads: no rate, never a made-up 0
    leads = block.split('data-us-card="leads"', 1)[1].split("data-kpi-details", 1)[0]
    assert "SMO 0 · Website —" in leads


async def test_order_status_adds_up_to_booked(session, everything):
    block = _page(session)
    assert [legend(block, k) for k in ("Delivered", "Open", "Cancelled")] == ["19", "5", "2"]
    status = block.split("data-order-status", 1)[1].split("data-customer-mix", 1)[0]
    assert "73.1%" in status and "19.2%" in status and "7.7%" in status
    assert "3 paid · 2 unpaid" in status
    assert "order value $156.33" in status and "1 never paid" in status
    # Each note opens its orders.
    assert "bucket=open" in status and "bucket=cancelled" in status


async def test_customer_mix_splits_delivered_orders_and_revenue(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    t = all_orders.combine(loaded.rows, "all", FIRST, LAST, loaded.prior).total
    assert t.new_customers + t.existing_customers == t.completed
    assert t.new_revenue + t.existing_revenue == t.revenue
    block = _page(session)
    assert int(mix(block, "new")) + int(mix(block, "existing")) == 19


async def test_cuisine_contribution_is_largest_first_and_adds_up(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    c = all_orders.combine(loaded.rows, "all", FIRST, LAST, loaded.prior)
    rows = performance.cuisines(c)
    assert [r["revenue"] for r in rows] == sorted((r["revenue"] for r in rows), reverse=True)
    assert sum(r["revenue"] for r in rows) == c.total.revenue and rows[0]["bar"] == 100.0
    block = _page(session)
    shown = re.findall(r'data-cuisine-row="([^"]+)"', block)
    assert shown == [r["cuisine"] for r in rows]


async def test_from_the_1st_the_target_is_the_whole_month(session, everything, monkeypatch):
    # Owner, 19 Dec 2026: "That Target should be constant because we show overall
    # month". December: 31 orders and $3,100.00; 1-15 Dec is measured against them,
    # on the RNR card (22 Dec 2026).
    monkeypatch.setattr(settings, "dashboard_targets", '{"2026-12":{"orders":31,"revenue":"3100"}}')
    block = _page(session)
    assert "data-target-achievement" not in block        # SFT's only now
    card = card_of(block)
    assert _cell(card, "target", "orders") == "31" and _cell(card, "target", "revenue") == "$3,100.00"
    assert _cell(card, "actual", "orders") == "19 61.3% of target"
    assert _cell(card, "actual", "revenue") == "$1,295.82 41.8% of target"
    # The calculation behind SFT's card: what is left, and the 15 days' share.
    lines = targets.for_range(FIRST, LAST, 19, Decimal("1295.82"), date(2026, 12, 21)).lines
    assert [(line.achieved, line.gap, line.to_date) for line in lines] == \
        [(61, 12, 15), (42, Decimal("1804.18"), Decimal("1500.00"))]


async def test_no_target_says_where_to_set_one(session, everything, monkeypatch):
    monkeypatch.setattr(settings, "dashboard_targets", "")
    block = _page(session)
    card = card_of(block)
    assert _cell(card, "target", "orders") == _cell(card, "target", "revenue") == "Not set"
    assert "Set monthly targets in Settings" in card and "#targets" in card


def test_a_month_running_to_today_gets_a_forecast():
    months = {"2026-12": {"orders": 100, "revenue": Decimal("5000")}}
    r = targets.for_range(date(2026, 12, 1), date(2026, 12, 31), 40, Decimal("2000"),
                          today=date(2026, 12, 10), months=months)
    orders, revenue = r.lines
    # Finished days only (owner, 21 Dec 2026: "(1526/20)*31" on 21 Dec): 9 on 10 Dec.
    assert r.whole_months and r.forecast_days == (9, 31)
    assert (orders.target, orders.actual, orders.achieved, orders.forecast) == (100, 40, 40, 138)
    assert (revenue.target, revenue.gap, revenue.forecast) == (Decimal("5000.00"), Decimal("3000.00"), Decimal("6888.89"))
    # Two months: each its own share; no forecast across months.
    months["2027-01"] = {"orders": 62}
    r = targets.for_range(date(2026, 12, 17), date(2027, 1, 2), 0, Decimal(0), today=date(2026, 12, 20), months=months)
    assert r.lines[0].target == round(Decimal(100) * 15 / 31 + Decimal(62) * 2 / 31) and r.forecast_days is None
    assert targets.for_range(date(2026, 11, 1), date(2026, 11, 30), 1, Decimal(1), date(2026, 12, 1), months) is None


def test_this_month_shows_the_month_target_and_forecasts_to_its_end():
    """The owner's case, 19 Dec 2026: "This month" (1-19 Dec), December's target
    $5,000 and 100 orders, $1,358.32 and 21 orders so far."""
    months = {"2026-12": {"orders": 100, "revenue": Decimal("5000")}}
    r = targets.for_range(date(2026, 12, 1), date(2026, 12, 19), 21, Decimal("1358.32"),
                          today=date(2026, 12, 19), months=months)
    orders, revenue = r.lines
    # The whole month's target, constant; the 19 days' share beside it.
    assert r.month_view and (revenue.target, revenue.to_date) == (Decimal("5000.00"), Decimal("3064.52"))
    assert (orders.target, orders.to_date, orders.achieved, orders.gap) == (100, 61, 21, 79)
    # The pace runs to 31 Dec, not to today (it only repeated the actual figures).
    assert r.forecast_days == (18, 31) and r.forecast_to == date(2026, 12, 31) and r.month_days == 31
    assert (orders.forecast, revenue.forecast) == (36, Decimal("2339.33"))
    # Dates not from the 1st: the forecast stays on the dates; two months: no month target.
    mid = targets.for_range(date(2026, 12, 10), date(2026, 12, 20), 5, Decimal(100),
                            today=date(2026, 12, 15), months=months)
    # Day-wise dates (not from the 1st): the share of their days.
    assert mid.forecast_to == date(2026, 12, 20) and not mid.month_view
    assert mid.lines[0].target == round(Decimal(100) * 11 / 31)
    months["2027-01"] = {"orders": 62}
    across = targets.for_range(date(2026, 12, 20), date(2027, 1, 5), 0, Decimal(0),
                               today=date(2026, 12, 25), months=months)
    assert across.month is None and all(line.month_target is None for line in across.lines)


def test_run_rate_holds_the_pace_against_the_month_target():
    """Owner, 21 Dec 2026: "run rate, as per the target how are we performing".
    The 19 Dec case: 21 orders and $1,358.32 in 19 days against 100 and $5,000."""
    months = {"2026-12": {"orders": 100, "revenue": Decimal("5000")}}
    orders, revenue = targets.for_range(date(2026, 12, 1), date(2026, 12, 19), 21, Decimal("1358.32"),
                                        today=date(2026, 12, 19), months=months).lines
    # 18 finished days: the pace ends at 36 orders = 36% of 100; 1.2 a day now,
    # 79 more over the 13 days left (today included) = 6.1.
    assert (orders.goal, orders.run_rate_pct, orders.per_day, orders.need_per_day) == \
        (100, 36, Decimal("1.2"), Decimal("6.1"))
    assert (revenue.goal, revenue.run_rate_pct, revenue.per_day, revenue.need_per_day) == \
        (Decimal("5000.00"), 47, Decimal("75.46"), Decimal("280.13"))
    # Made already: nothing more needed; no forecast (dates before today): no run rate.
    done = targets.for_range(date(2026, 12, 1), date(2026, 12, 31), 120, Decimal("6000"),
                             today=date(2026, 12, 19), months=months).lines[0]
    assert done.run_rate_pct == 207 and done.need_per_day is None      # 120 / 18 * 31
    past = targets.for_range(date(2026, 12, 1), date(2026, 12, 15), 5, Decimal(5),
                             today=date(2026, 12, 21), months=months).lines[0]
    assert past.run_rate_pct is None and past.per_day is None


async def test_the_card_shows_the_run_rate_for_this_month(session, everything, monkeypatch):
    monkeypatch.setattr(settings, "dashboard_targets", '{"2026-12":{"orders":31,"revenue":"3100"}}')
    real = rnr.period
    monkeypatch.setattr(rnr, "period", lambda rows, first, last, today, **k: real(
        rows, first, last, date(2026, 12, 15), **k))
    card = card_of(_page(session))
    # 19 delivered in 14 finished days -> 42 by 31 Dec = 135.8% of 31; 12 more
    # over 17 days left = 0.71.
    assert _cell(card, "per-day", "orders") == "1.36 / day" and _cell(card, "projected", "orders") == "42"
    assert _cell(card, "need", "orders") == "0.71 / day" and "135.8%" in _cell(card, "projected-pct", "orders")
    # $1295.82 in 14 days -> $2869.32 = 93% of $3100; need ($3100 - $1295.82) / 17.
    assert _cell(card, "per-day", "revenue") == "$92.56 / day" and _cell(card, "projected", "revenue") == "$2,869.32"
    assert _cell(card, "need", "revenue") == "$106.13 / day" and "92.6%" in _cell(card, "projected-pct", "revenue")
    assert ">Run Rate</h2>" in card and "December 2026" in card and "14 of 31 Days Complete" in card


def test_run_rate_is_revenue_over_the_days_so_far_times_the_month():
    """Owner, 21 Dec 2026: "(Revenue / No of days) * no of days in a month,
    like (1526/20)*31"."""
    pace = targets.month_pace(date(2026, 12, 21), 4, Decimal("1526"), {})     # 20 finished days
    assert pace.revenue_rate == Decimal("2365.30") and pace.days_gone == 20 and pace.days_in_month == 31
    assert pace.orders_rate == Decimal("6.2") and pace.revenue_pct is None
    with_target = targets.month_pace(date(2026, 12, 21), 4, Decimal("1526"), {"2026-12": {"revenue": "3000"}})
    assert with_target.revenue_pct == 79      # 2365.30 / 3000


async def test_the_small_run_rate_card_is_gone_and_its_figures_hold(session, everything):
    """The small Run rate card is off SMO US (22 Dec 2026: the RNR card shows
    it). Its formula stays, for SFT and Party Orders, and follows the dates
    picked (owner, 21 Dec 2026: "filter wise"): revenue in them / their days *
    days in the month."""
    block = _page(session)
    assert 'data-us-card="run-rate"' not in block and 'href="#rnr"' not in block and 'id="rnr"' in block

    async def pace(first, last, months):
        loaded = await all_orders.load(session, first, last)
        t = all_orders.combine(loaded.rows, "all", first, last, loaded.prior).total
        return targets.pace(first, last, t.completed, t.revenue, months, today=date(2026, 12, 31))
    whole = await pace(FIRST, LAST, {})              # 1-15 Dec: $1295.82 in 15 days
    assert (whole.revenue, whole.days_gone, whole.days_in_month) == (Decimal("1295.82"), 15, 31)
    assert whole.revenue_rate == Decimal("2678.03")  # 1295.82 / 15 * 31
    assert (await pace(FIRST, LAST, {"2026-12": {"revenue": "3000"}})).revenue_pct == 89
    # Other dates, other figures: 1-5 Dec has its own revenue and 5 days.
    five = await pace(date(2026, 12, 1), date(2026, 12, 5), {})
    assert five.days_gone == 5 and five.revenue != whole.revenue


def test_the_targets_setting_reads_and_writes_safely():
    months, bad = targets.read_form(["2026-12", "2027-01", "2027-02", "bad"],
                                    ["100", "", "1.5", "4"], ["$5,000", "", "", "1"])
    assert months == {"2026-12": {"orders": 100, "revenue": Decimal("5000.00")}} and bad == ["2027-02"]
    assert targets.parse(targets.dump(months)) == months
    assert targets.parse("not json") == {} and targets.parse('{"2026-13": {"orders": 1}}') == {}
    assert targets.dump({}) == ""


async def test_the_settings_card_saves_targets(session, everything, monkeypatch):
    from app.services import settings_store

    saved = {}

    async def fake_save(session, values, **kw):
        saved.update(values)
    monkeypatch.setattr("app.admin.routes.targets.save_many", fake_save)
    client = _client(session)
    page = client.get("/admin/settings").text
    assert 'id="targets"' in page and 'data-target-month="' in page
    ok = client.post("/admin/targets", data={"month": ["2026-12", "2027-01"], "orders": ["90", ""],
                                             "revenue": ["4500", ""]})
    assert ok.status_code in (302, 303) and targets.parse(saved[targets.KEY]) == \
        {"2026-12": {"orders": 90, "revenue": Decimal("4500.00")}}
    saved.clear()
    bad = client.post("/admin/targets", data={"month": ["2026-12"], "orders": ["ninety"], "revenue": [""]})
    assert bad.status_code in (302, 303) and not saved
    assert "DASHBOARD_TARGETS" in settings_store.EDITABLE_KEYS


async def test_day_wise_totals_match_the_kpi_row(session, everything):
    block = _page(session)
    days = block.split("data-day-wise", 1)[1]
    total = days.split("data-total-row", 1)[1].split("</tr>", 1)[0]
    assert ">26<" in total and ">19<" in total and "$1295.82" in total
    # Days with nothing in them are left out; the chart starts hidden behind Table.
    assert 'data-day-row="2026-12-03"' not in days or ">—<" in days
    assert re.search(r'class="hidden p-5" data-day-panel="chart"', days)


def test_cost_per_order_is_the_bot_s_spend_over_the_bot_s_delivered_orders():
    total = all_orders.Figures(orders=9, completed=8, revenue=Decimal("400"))
    c = all_orders.Combined(channel="all", total=total, by_cuisine=[], repeat_customers=[], orders=9, by_day=[],
                            by_channel={"smo": all_orders.Figures(orders=5, completed=4),
                                        "website": all_orders.Figures(orders=4, completed=4)})
    k = performance.kpis(c, bot=True, leads=10, spend=Decimal("100"), cpl_leads=8)
    assert k.cost_per_order == Decimal("25.00")       # 100 ÷ 4 bot orders, never ÷ 8
    assert performance.kpis(c, bot=True, leads=10, spend=None, cpl_leads=8).cost_per_order is None
    assert performance.kpis(c, bot=False, leads=10, spend=Decimal("100"), cpl_leads=8).cost_per_order is None
    c.by_channel["smo"] = all_orders.Figures()
    assert performance.kpis(c, bot=True, leads=10, spend=Decimal("100"), cpl_leads=8).cost_per_order is None


def test_day_wise_cpl_and_roas_come_from_that_day_s_spend():
    f = all_orders.Figures(orders=3, completed=2, revenue=Decimal("120"))
    c = all_orders.Combined(channel="all", total=f, by_channel={}, by_cuisine=[], repeat_customers=[], orders=3,
                            by_day=[{"day": date(2026, 12, 2), "figures": f, "channels": {}, "orders": 2,
                                     "revenue": Decimal("120"), "cancelled": 0, "cancelled_total": Decimal(0)}])
    rows, totals = performance.days(c, {date(2026, 12, 1): 4, date(2026, 12, 2): 6},
                                    {date(2026, 12, 1): Decimal("20"), date(2026, 12, 2): Decimal("30")})
    assert [r["day"].day for r in rows] == [1, 2]
    assert (rows[1]["cpl"], rows[1]["roas"]) == (Decimal("5.00"), Decimal("4.00"))
    assert rows[0]["roas"] == Decimal("0.00") and rows[0]["delivered"] == 0
    assert (totals["spend"], totals["leads"], totals["cpl"], totals["roas"]) == \
        (Decimal("50"), 10, Decimal("5.00"), Decimal("2.40"))
    # SMO US (client, 28 Dec 2026): over the Meta ad leads alone, a day with
    # spend and none has no CPL, and an unreadable ad list leaves it unknown.
    rows, totals = performance.days(c, {date(2026, 12, 1): 4, date(2026, 12, 2): 6},
                                    {date(2026, 12, 1): Decimal("20"), date(2026, 12, 2): Decimal("30")},
                                    None, {date(2026, 12, 2): 5})
    assert [r["cpl"] for r in rows] == [None, Decimal("6.00")]
    assert (totals["leads"], totals["cpl"]) == (10, Decimal("10.00"))
    assert performance.days(c, {date(2026, 12, 2): 6}, {date(2026, 12, 2): Decimal("30")}, None, {})[1]["cpl"] is None
    # Off the bot's channels: no spend or leads at all, not zeros.
    rows, totals = performance.days(c, None, None)
    assert rows[0]["spend"] is None and rows[0]["leads"] is None and totals["roas"] is None


def test_the_largest_drop_names_its_two_steps():
    f = performance.funnel([{"stage": "New", "count": 887}, {"stage": "Details", "count": 568},
                            {"stage": "Cuisine", "count": 188}, {"stage": "Paid", "count": 34}])
    assert f["drop"] == {"lost": 380, "from": "Details", "to": "Cuisine"}
    assert [s["share"] for s in f["steps"]] == [Decimal("100.0"), Decimal("64.0"), Decimal("21.2"), Decimal("3.8")]
    assert performance.funnel([])["drop"] is None


async def test_the_website_channel_has_no_bot_figures(session, everything):
    block = _page(session, f"{QUERY}&channel=website")
    assert stat(block, "Delivered Orders") == "8" and stat(block, "Total leads") == "—"
    assert "data-conversion-funnel" not in block and "data-reorder-funnel" not in block


async def test_the_three_funnels_share_a_row(session, everything):
    from tests.admin.test_india_overview import check_funnels
    check_funnels(_page(session))


async def test_run_rate_comes_before_cuisine_contribution(session, everything):
    from tests.admin.test_india_overview import check_run_rate_place
    check_run_rate_place(_page(session))


async def test_every_conversion_step_opens_its_leads(session, everything):
    """Owner, 18 Dec 2026: a funnel stage opens the leads behind it."""
    import html as htmllib
    block = _page(session).split("data-conversion-funnel", 1)[1].split("data-reorder-funnel", 1)[0]
    links = [htmllib.unescape(h) for h in re.findall(r'<a href="([^"]+)"[^>]*data-funnel-link', block)]
    stages = re.findall(r'data-conversion-step="([^"]+)"', block)
    assert len(links) == len(stages) == 8
    assert all("date=step" in h or ("date=paid" in h and "stage=Converted" in h) for h in links)
    # By lead date: the leads who came in in the dates and reached the step.
    from app.admin.routes.dashboard import funnel_link
    from app.sft import periods
    rng = periods.resolve("custom", "2026-12-01", "2026-12-15", tz=settings.report_timezone)
    assert funnel_link(rng, False)("Cart Created") == \
        "range=custom&from=2026-12-01&to=2026-12-15&date=came&at=reached&stage=Cart+Created"


async def test_a_reorder_step_opens_its_customers(session, everything, monkeypatch):
    """Owner, 18 Dec 2026: "make these also clickable" (the Reorder funnel)."""
    from sqlalchemy import select

    from app.db.models import Customer
    from app.services import reorder_funnel

    people = (await session.execute(select(Customer).order_by(Customer.name).limit(3))).scalars().all()
    rows = [{"stage": name, "step": i, "count": n, "meaning": "", "last": i == 2, "stopped_here": 0,
             "percent": None, "bar": 0,
             "people": [{"id": str(c.id), "name": c.name, "phone": "0000", "stopped": 2} for c in people[:n]]}
            for i, (name, n) in enumerate((("Came back to order again", 3), ("Built a new cart", 2),
                                            ("Paid again (reordered)", 1)))]

    async def fake(session, rng):
        return rows
    monkeypatch.setattr(reorder_funnel, "counts", fake)
    client = _client(session)
    page = client.get(f"/admin/?{QUERY}").text
    block = page.split("data-reorder-funnel", 1)[1]
    links = re.findall(r'<a href="[^"]*\?([^"]+)"[^>]*data-funnel-link="reorder"', block)
    assert len(links) == 3 and all("reorder=" in h for h in links)
    listing = client.get(f"/admin/customers?{QUERY}&reorder=1").text
    assert re.search(r'data-showing>\s*Showing <b[^>]*>2</b>', listing)
    assert "Built a new cart" in listing.split("data-showing", 1)[1].split("</p>", 1)[0]
    assert people[0].name in listing and people[2].name not in listing.split("data-showing", 1)[1]


async def test_day_wise_steps_follow_count_by_and_add_up_to_the_funnel(session, everything):
    """Owner, 18 Dec 2026: the two timelines (Lead came in / the stage's own
    day) chosen in the header's Count by; Day-wise's step columns add up to
    the funnel's steps either way."""
    from datetime import datetime, timezone

    from app.db.models import Customer, LeadStage as S

    def at(day, hour=15):
        return datetime(2026, 12, day, hour, tzinfo=timezone.utc).isoformat()
    # Came in 3 Dec, cart on 5 Dec; came in 4 Dec, details on 4 Dec; came in
    # November, payment link on 6 Dec (counted only by conversion date).
    for n, (came, stamps) in enumerate([
            (datetime(2026, 12, 3, 15, tzinfo=timezone.utc), {S.NEW_ENQUIRY: at(3), S.CART_CREATED: at(5)}),
            (datetime(2026, 12, 4, 15, tzinfo=timezone.utc), {S.NEW_ENQUIRY: at(4), S.DETAILS_CAPTURED: at(4)}),
            (datetime(2026, 11, 2, 15, tzinfo=timezone.utc), {S.NEW_ENQUIRY: "2026-11-02T15:00:00+00:00",
                                                             S.PAYMENT_LINK_SENT: at(6)})]):
        session.add(Customer(whatsapp_number=f"1302777000{n}", name=f"Step Lead {n}", lead_source="Meta Ad",
                             created_at=came, stage_timestamps={str(k): v for k, v in stamps.items()}))
    await session.flush()
    for query in (QUERY, f"{QUERY}&by=lead"):
        block = _page(session, query)
        funnel = dict(re.findall(r'data-conversion-step="([^"]+)">.*?tabular-nums text-stone-900">(\d+)',
                                 block.split("data-conversion-funnel", 1)[1], re.S))
        totals = dict(re.findall(r'data-step-total="([^"]+)">(\d+)<', block))
        assert set(totals) == {"Details Captured", "Cart Created", "Payment Link Sent", "Converted"}, query
        for stage, n in totals.items():
            assert funnel[stage] == n, (query, stage, funnel[stage], n)
    converted = _page(session)
    assert re.search(r'data-step-total="Payment Link Sent">([1-9]\d*)<', converted)   # the November lead, by its day
    by_lead = _page(session, f"{QUERY}&by=lead")
    # By lead date the Cart lands on the day the lead came in (3 Dec), not 5 Dec.
    row = by_lead.split('data-day-row="2026-12-03"', 1)[1].split("</tr>", 1)[0]
    assert "Count by: Lead came in" in by_lead and "Count by: Converted" in converted
    assert re.findall(r">(\d+|—)</td>", row)[2] == "1", row          # Leads, Details, Cart


def test_the_day_wise_card_folds():
    from pathlib import Path
    page = (Path(__file__).resolve().parents[2] / "app" / "templates" / "admin" / "_us_overview.html").read_text(encoding="utf-8")
    assert 'data-day-fold aria-expanded="true" aria-controls="day-wise-body"' in page
    assert 'id="day-wise-body" data-day-body' in page and "shero.dayOpen" in page


async def test_repeat_orders_card_is_the_existing_customers_orders(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    t = all_orders.combine(loaded.rows, "all", FIRST, LAST, loaded.prior).total
    block = _page(session)
    assert stat(block, "Repeat Orders") == str(t.existing_customers) == mix(block, "existing")
    card = block.split('data-us-card="repeat-orders"', 1)[1].split("data-kpi-details", 1)[0]
    assert "customer=existing" in card


async def test_new_orders_card_and_two_rows(session, everything):
    """Owner, 18 Dec 2026: "New Orders also KPI, Keep 2 rows"."""
    block = _page(session)
    rows = re.findall(r'<div class="grid[^"]*" data-kpi-row="(\d)">', block)
    assert rows == ["1", "2"]
    first = block.split('data-kpi-row="1"', 1)[1].split('data-kpi-row="2"', 1)[0]
    second = block.split('data-kpi-row="2"', 1)[1].split("data-order-status", 1)[0]
    # Six and five: the small Run rate card is off (22 Dec 2026), the five fill the row.
    assert "lg:grid-cols-6" in re.search(r'<div class="([^"]*)" data-kpi-row="2"', block).group(1)   # with Repeat rate
    assert re.findall(r'data-us-card="([a-z-]+)"', first) == ["ad-spend", "leads", "cpl", "booked", "delivered", "new-orders"]
    assert re.findall(r'data-us-card="([a-z-]+)"', second) == ["repeat-orders", "revenue", "roas", "cost-per-order",
                                                                "conversion", "repeat-rate"]
    assert int(stat(block, "New Orders")) + int(stat(block, "Repeat Orders")) == int(stat(block, "Delivered Orders"))
    assert stat(block, "New Orders") == mix(block, "new")


async def test_conversion_is_new_customers_first_orders_over_leads(session, everything):
    """Client review, 28 Dec 2026 (was delivered orders ÷ leads, 21 Dec): new
    customer conversion = first orders from new customers ÷ new leads, repeat
    orders never counted; the website alone has no leads, so no rate."""
    from datetime import datetime, timezone
    from app.db.models import Customer
    for n in range(4):
        session.add(Customer(whatsapp_number=f"1301555200{n}", name=f"Lead {n}", lead_source="WhatsApp",
                             created_at=datetime(2026, 12, 5, 15, tzinfo=timezone.utc)))
    await session.flush()
    block = _page(session)
    leads = int(stat(block, "Total leads"))
    assert leads > 0
    card = block.split('data-us-card="conversion"', 1)[1].split("</details>", 1)[0]
    new = int(re.search(r"(\d+) new customers ÷ (\d+) leads excluding uploads · target 5%", card).group(1))
    assert stat(block, "New customer conversion") == "%.1f%%" % (100 * new / leads)
    assert "target 5%" in card
    web = _page(session, QUERY + "&channel=website")
    assert stat(web, "New customer conversion") == "—"


def test_the_kpi_order_keeps_known_cards_once_and_adds_new_ones_last():
    assert performance.kpi_order("") == performance.KPI_KEYS
    assert performance.kpi_order("roas, revenue,roas,unknown")[:2] == ["roas", "revenue"]
    assert sorted(performance.kpi_order("roas,revenue")) == sorted(performance.KPI_KEYS)
    # An order saved while the small Run rate card was there still works (22 Dec 2026).
    assert performance.kpi_order("run-rate,roas")[0] == "roas" and "run-rate" not in performance.kpi_order("run-rate,roas")


async def test_the_team_arranges_the_cards(session, everything, monkeypatch):
    """Owner, 18 Dec 2026: "let team arrange the KPI cards order drag and move";
    one order for the whole team of this business."""
    saved = {}

    async def fake_save(session, values, **kw):
        saved.update(values)
    monkeypatch.setattr("app.services.settings_store.save_many", fake_save)
    client = _client(session)
    order = ["revenue", "roas", "booked", "delivered", "new-orders", "repeat-orders", "ad-spend", "leads", "cpl",
             "cost-per-order"]
    ok = client.post("/admin/kpi-order", json={"order": order})
    assert ok.status_code == 200 and ok.json()["ok"] and saved["DASHBOARD_KPI_ORDER"] == ",".join(order)
    # The page lays the cards out in that order: six, then the rest.
    monkeypatch.setattr(settings, "dashboard_kpi_order", saved["DASHBOARD_KPI_ORDER"])
    block = _page(session)
    first = block.split('data-kpi-row="1"', 1)[1].split('data-kpi-row="2"', 1)[0]
    second = block.split('data-kpi-row="2"', 1)[1].split("data-order-status", 1)[0]
    assert re.findall(r'data-us-card="([a-z-]+)"', first) == order[:6]
    assert re.findall(r'data-us-card="([a-z-]+)"', second) == order[6:] + ["conversion", "repeat-rate"]
    assert "data-kpi-arrange" in block and "/admin/kpi-order" in block
    # Only this dashboard's cards, each once; reset brings the default back.
    bad = client.post("/admin/kpi-order", json={"order": order[:-1] + ["revenue"]})
    assert bad.status_code == 400 and not bad.json()["ok"]
    foreign = client.post("/admin/kpi-order", json={"order": order + ["executive"]})
    assert foreign.status_code == 400 and not foreign.json()["ok"]
    # An order saved before the Conversion card came (21 Dec 2026) still saves;
    # the new card goes last.
    assert "conversion" not in order and saved["DASHBOARD_KPI_ORDER"] == ",".join(order)
    reset = client.post("/admin/kpi-order", json={"reset": True})
    assert reset.json()["order"] == performance.KPI_KEYS and saved["DASHBOARD_KPI_ORDER"] == ""


async def test_an_executive_cannot_arrange_the_cards(session, everything):
    from app.db.models import AdminUser
    from app.admin.deps import require_admin
    client = _client(session)
    client.app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="exec@shero.test", name="Exec", password_hash="x", is_active=True, role="executive")
    res = client.post("/admin/kpi-order", json={"reset": True})
    assert res.status_code == 403
    assert "data-kpi-arrange" not in _client_page(client)


def _client_page(client) -> str:
    return client.get(f"/admin/?{QUERY}").text


async def test_the_targets_card_cannot_be_mistaken_for_order_alerts(session, everything):
    """Live, 18 Dec 2026: November and December typed into Monthly targets were
    never saved - the owner pressed the Order alerts card's "Save" just above.
    Seven months, Save targets at the top and bottom, a distinct Order alerts
    button, and an unsaved-changes warning."""
    page = _client(session).get("/admin/settings").text
    card = page.split('id="targets"', 1)[1].split("</form>", 1)[0]
    assert len(re.findall(r"data-target-month=", card)) == 7
    assert card.count("data-targets-save") == 2 and "data-targets-unsaved" in card
    alerts = page.split('id="order-alerts"', 1)[1].split("</form>", 1)[0]
    assert ">Save order alerts</button>" in alerts and ">Save</button>" not in alerts


async def test_day_wise_pages_on_its_own_with_rows_per_page(session, everything):
    """Owner, 18 Dec 2026: "proper paginations" on the SMO US dashboard."""
    client = _client(session)
    page = client.get(f"/admin/?{QUERY}&perf_per=25").text
    days = page.split("data-day-wise", 1)[1].split("data-conversion-funnel", 1)[0]
    rows = re.findall(r'data-day-row="([\d-]+)"', days)
    assert 0 < len(rows) <= 25 and "Rows per page" not in days or len(rows) <= 25
    # Another list's page number leaves this one alone, and its links come back here.
    moved = client.get(f"/admin/?{QUERY}&dish_page=2").text
    assert re.findall(r'data-day-row="([\d-]+)"', moved.split("data-day-wise", 1)[1].split("data-conversion-funnel", 1)[0]) == rows


def test_own_pager_keeps_each_list_apart():
    from starlette.requests import Request
    from app.admin.routes.dashboard import own_pager
    scope = {"type": "http", "method": "GET", "path": "/admin/", "query_string": b"range=30&perf_page=2&dish_page=3",
             "headers": [], "server": ("t", 80), "scheme": "http", "root_path": ""}
    request = Request(scope)
    page, url = own_pager(request, "dish", 10, 45, anchor="dishes")
    assert (page.number, page.size, page.pages) == (3, 10, 5)
    nxt = url(page=4)
    assert "dish_page=4" in nxt and "perf_page=2" in nxt and nxt.endswith("#dishes")
    bigger = url(per=25)
    assert "dish_per=25" in bigger and "dish_page" not in bigger and "perf_page=2" in bigger


async def test_most_ordered_dishes_page_through_every_dish_and_pick_a_cuisine(session, everything, monkeypatch):
    from app.services import menu_overview
    dishes = [menu_overview.Dish(f"Dish {i:02d}", 30 - i, 1, cuisine="Kerala", slug="kerala") for i in range(23)]
    kerala = menu_overview.CuisineRow("Kerala", "kerala", 23, portions=sum(d.portions for d in dishes), ranked=dishes[:23])
    other = menu_overview.CuisineRow("Andhra", "andhra", 1, portions=1,
                                     ranked=[menu_overview.Dish("Pulihora", 1, 1, cuisine="Andhra", slug="andhra")])

    async def fake(session, rng, *a, **k):
        return menu_overview.Overview(live=24, cuisines=2, categories=2, rows=[], ordered=[kerala, other],
                                      top_all=dishes[:10], ranked_all=dishes + other.ranked)
    monkeypatch.setattr(menu_overview, "load", fake)
    client = _client(session)
    first = client.get(f"/admin/?{QUERY}").text.split('id="dishes"', 1)[1]
    assert len(re.findall(r"data-dish-row=", first)) == 10 and "Page 1 of 3" in first
    third = client.get(f"/admin/?{QUERY}&dish_page=3").text.split('id="dishes"', 1)[1]
    assert re.findall(r'data-dish-row="([^"]+)"', third) == ["Dish 20", "Dish 21", "Dish 22", "Pulihora"]
    assert ">21</span>" in third                                     # ranks carry on across pages
    andhra = client.get(f"/admin/?{QUERY}&dish_cuisine=andhra").text.split('id="dishes"', 1)[1]
    assert re.findall(r'data-dish-row="([^"]+)"', andhra) == ["Pulihora"] and 'aria-current="true"' in andhra


def test_a_metric_without_a_target_keeps_its_row():
    """Owner, 21 Dec 2026: SMO India had a revenue target only and its orders
    delivered were nowhere on the card. The row shows actual and run rate."""
    got = targets.for_range(date(2026, 12, 1), date(2026, 12, 21), 3, Decimal("1913.64"), date(2026, 12, 21),
                            {"2026-12": {"revenue": "375000"}})
    orders = next(line for line in got.lines if line.metric == "orders")
    assert orders.target is None and orders.gap is None and orders.achieved is None
    assert orders.forecast == Decimal("5") and orders.run_rate_pct is None     # 3 / 20 * 31
    revenue = next(line for line in got.lines if line.metric == "revenue")
    assert revenue.parts == [(date(2026, 12, 1), Decimal("375000"), 21, 31)] and revenue.days_left == 11
    # The owners' sheet logic: 1913.64 / (375000 / 31) = 0.2 days of target, in
    # 20 finished days: 19.8 behind.
    assert revenue.days_ahead == Decimal("-19.8") and orders.days_ahead is None
    us = targets.for_range(date(2026, 12, 1), date(2026, 12, 21), 24, Decimal("1591.66"), date(2026, 12, 21),
                           {"2026-12": {"orders": 100, "revenue": "5000"}})
    # SMO US: $1591.66 / $161.29 = 9.9 days of target in 20: 10.1 behind (as the sheet).
    assert [line.days_ahead for line in us.lines] == [Decimal("-12.6"), Decimal("-10.1")]


def test_the_card_explains_its_numbers_on_hover():
    """Owner, 21 Dec 2026: "hover on numbers to get indepth detail why that
    number shows": Target vs achievement, which SFT shows (SMO US and SMO India
    have the RNR card), on SMO US's 1-15 Dec."""
    import html

    from app.templating import templates
    goal = targets.for_range(FIRST, LAST, 19, Decimal("1295.82"), date(2026, 12, 15),
                             {"2026-12": {"revenue": "3100"}})
    macros = templates.env.get_template("admin/_us_overview.html").module
    card = html.unescape(str(macros.target_card(goal, lambda v: f"${v:.2f}", None, None, "")))
    assert "data-target-not-set" in card                                  # orders: no target, still a row
    assert 'title="December\'s whole-month target, as entered in Settings."' in card
    assert 'title="$1295.82 ÷ $3100.00 = 42%"' in card
    assert 'title="$1295.82 so far ÷ 14 days × 31 days = $2869.32"' in card
    assert 'title="19 so far ÷ 14 days × 31 days = 42"' in card           # orders run rate, no target
    assert "($3100.00 target − $1295.82 so far) ÷ 17 days left = $106.13 a day" in card
    # $1295.82 / $100 a day = 13.0 days of target in 14 finished days: 1.0 behind.
    assert "1.0 days behind" in card and 'data-days-ahead="revenue"' in card


def _panel(block: str, card: str) -> str:
    return block.split(f'data-us-card="{card}"', 1)[1].split("data-kpi-panel", 1)[1].split("</details>", 1)[0]


def _rows(html: str) -> list[tuple[str, str]]:
    return re.findall(r"<tr[^>]*><td[^>]*>([^<]*)</td><td[^>]*>([^<]*)</td>", html)


async def test_the_leads_details_say_their_dates_and_add_up(session, everything):
    """Client, 28 Dec 2026: "these details are not matching": a panel opened on
    other dates was compared with the card, and it listed the total, its parts
    and people who are not leads alike. The panel now names its dates, its
    sources add up to its total, and who is not counted stands apart. Uploaded
    people are one of the sources (client, 28 Dec 2026)."""
    from datetime import datetime, timezone
    from app.db.models import Customer

    for n, source in enumerate(["Meta Ad", "Meta Ad", "Meta Ad", "WhatsApp", "Upload"]):
        session.add(Customer(whatsapp_number=f"1301555200{n}", name=f"Lead {n}", lead_source=source,
                             created_at=datetime(2026, 12, 5, 15, tzinfo=timezone.utc)))
    await session.flush()
    panel = _panel(_page(session), "leads")
    assert re.search(r"data-kpi-panel-value>5<", panel)
    assert re.search(r"data-kpi-dates>[^<]*Dec 2026", panel)
    counted, aside = panel.split("data-kpi-asides", 1)
    rows = _rows(counted)
    assert [a for _, a in rows] == ["3 · 60%", "3", "0", "1 · 20%", "1 · 20%", "5"]
    assert rows[-1] == ("= Total leads", "5")
    assert counted.count('data-kpi-line="sub"') == 2
    assert [n for n, _ in _rows(aside)] == ["Website leads (not sent to the dashboard)"]


async def test_everyone_counts_and_the_cpl_is_over_our_meta_ad_leads(session, everything, monkeypatch):
    """Client, 28 Dec 2026: "show all the leads in counts but when calculating
    the CPL you should calculate with Meta ads alone". The card, the day table
    and its total agree; conversion stays on who messaged."""
    from datetime import datetime, timezone
    from app.db.models import Customer
    from app.services import ad_spend

    async def spend(*args, **kwargs):
        return ad_spend.Spend(total=Decimal("60"), rows=[ad_spend.Campaign("US_SMO", Decimal("60"))])

    async def daily(*args, **kwargs):
        return {date(2026, 12, 5): Decimal("40"), date(2026, 12, 6): Decimal("20")}

    async def ad_campaigns(**kwargs):
        return {"11": "US_SMO", "22": "Another business"}

    monkeypatch.setattr(ad_spend, "spend", spend)
    monkeypatch.setattr(ad_spend, "daily", daily)
    monkeypatch.setattr(ad_spend, "ad_campaigns", ad_campaigns)
    people = [("Meta Ad", "11", 5), ("Meta Ad", "11", 5), ("Meta Ad", "11", 6), ("Meta Ad", "22", 5),
              ("WhatsApp", None, 5), ("Upload", None, 5), ("Upload: list", None, 6)]
    for n, (source, ad, day) in enumerate(people):
        session.add(Customer(whatsapp_number=f"1240777200{n}", name=f"Lead {n}", lead_source=source, ad_id=ad,
                             created_at=datetime(2026, 12, day, 20, tzinfo=timezone.utc)))
    await session.flush()
    page = _client(session).get(f"/admin/?{QUERY}").text
    block = page.split("data-us-channels", 1)[1]
    assert stat(block, "Total leads") == "7" and stat(block, "CPL") == "$20.00"      # 60 ÷ 3, not ÷ 7 or ÷ 4
    assert "ad spend ÷ 3 Meta ad leads" in block
    assert "Meta Ad 4\nWhatsApp 1\nUploaded 2" in block     # a line each: a narrow card never cuts one off
    leads = _rows(_panel(block, "leads").split("data-kpi-asides", 1)[0])
    assert [a for _, a in leads] == ["4 · 57%", "3", "1", "1 · 14%", "2 · 29%", "7"]
    days = {}
    for key, row in re.findall(r'<tr data-day-row="([^"]+)">(.*?)</tr>', block, re.S):
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td.*?</td>", row, re.S)]
        days[key] = (cells[1], cells[2], cells[7])
    assert days["2026-12-05"] == ("$40.00", "5", "$20.00") and days["2026-12-06"] == ("$20.00", "2", "$20.00")
    total = block.split("data-total-row", 1)[1].split("</tr>", 1)[0]
    cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td.*?</td>", total, re.S)]
    assert (cells[1], cells[2], cells[7]) == ("$60.00", "7", "$20.00")
    # Conversion: over the 5 who messaged (client, 28 Dec 2026: "New customers /
    # Leads excluding the uploads - Target 5%").
    assert "÷ 5 leads excluding uploads · target 5%" in block


async def test_each_details_total_is_the_card_s_number(session, everything):
    block = _page(session)
    for card, name in (("booked", "= Booked orders"), ("delivered", "= Delivered orders"), ("revenue", "= Revenue")):
        panel = _panel(block, card)
        assert dict(_rows(panel))[name] == re.search(r"data-kpi-panel-value>([^<]*)<", panel).group(1), card
    rows = _rows(_panel(block, "delivered"))
    assert sum(int(a) for _, a in rows[:-1]) == int(rows[-1][1])


async def test_the_repeat_rate_details_do_not_claim_the_picked_dates(session, everything):
    assert "data-kpi-dates>Full order history<" in _panel(_page(session), "repeat-rate")


async def test_the_weekly_table_has_the_client_s_columns(session, everything):
    """Client, 28 Dec 2026: no existing or uploaded leads, conversion % against 5%."""
    table = _page(session).split("data-kpi-weeks", 1)[1].split("</section>", 1)[0]
    heads = [h.strip() for h in re.findall(r"<th[^>]*>([^<]*)</th>", table)]
    assert heads == ["Week", "Total leads", "New leads", "Target %", "Conversion %",
                     "Target repeat rate", "Actual repeat rate"]
    for row in table.split("data-week=")[1:]:
        cells = [c.strip() for c in re.findall(r"<td[^>]*>([^<]*)", row.split("</tr>", 1)[0])]
        assert cells[1] == cells[2] and cells[3] == "5%" and (cells[4] == "—" or cells[4].endswith("%"))
