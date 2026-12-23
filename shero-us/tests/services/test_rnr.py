"""The RNR card (22 Dec 2026): the team's worked example, and the card on the
SMO US Dashboard (SMO India's: tests/admin/test_india_rnr.py)."""

from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.core import tenants
from app.core.config import settings_for
from app.services import all_orders, rnr
from tests.services.test_all_orders import _client, everything  # noqa: F401
from tests.services.test_delivery_basis import december  # noqa: F401
from tests.services.test_website_orders import api  # noqa: F401

TODAY = date(2026, 12, 22)          # 21 finished days of 31
TARGETS = {"2026-12": {"orders": 1000, "revenue": Decimal("310000")}}


def row(day: date, orders: int, revenue: str) -> dict:
    return {"day": day, "figures": SimpleNamespace(completed=orders, revenue=Decimal(revenue))}


def _days(*rows) -> list[dict]:
    return [row(date(2026, 12, d), n, r) for d, n, r in rows]


def _cell(card: str, row: str, metric: str) -> str:
    part = card.split(f'data-rnr-row="{row}"', 1)[1].split(f'data-rnr-cell="{metric}">', 1)[1].split("</td>", 1)[0]
    return " ".join(re.sub(r"<[^>]+>", " ", part).split())


def test_the_team_s_worked_example():
    got = rnr.month(_days((1, 300, "100000"), (21, 250, "110000")), TODAY, TARGETS)
    orders, revenue = got.lines
    assert (got.days_gone, got.days_total, got.days_left) == (21, 31, 10)
    assert (orders.target, orders.actual) == (1000, 550)
    assert orders.per_day == Decimal("26.19")
    assert round(orders.projected) == 812
    assert orders.need_per_day == 45
    assert (orders.achieved_pct, orders.projected_pct) == (55, Decimal("81.19"))
    assert round(orders.shortfall) == 188
    # Revenue by the same steps: 210,000 / 21 = 10,000 a day; x 31 = the target exactly.
    assert (revenue.per_day, revenue.projected, revenue.need_per_day) == (10000, 310000, 10000)
    assert (revenue.projected_pct, revenue.shortfall) == (100, 0)


def test_only_this_month_up_to_today_counts():
    days = _days((21, 2, "20"), (22, 1, "10"), (23, 9, "90")) + \
        [row(date(2026, 11, 30), 9, "90")]
    orders, revenue = rnr.month(days, TODAY, TARGETS).lines
    assert (orders.actual, revenue.actual) == (3, 30)
    assert orders.chart["so_far"][-3:] == [0, 2, 3]


def test_no_target_still_has_a_run_rate():
    orders, _ = rnr.month(_days((1, 21, "210")), TODAY, {}).lines
    assert orders.per_day == 1 and orders.projected == 31
    assert (orders.target, orders.need_per_day, orders.projected_pct, orders.shortfall) == (None,) * 4
    assert orders.chart["target_y"] is None


def test_a_target_already_reached_needs_nothing_more():
    orders, _ = rnr.month(_days((1, 1050, "1")), TODAY, TARGETS).lines
    assert orders.need_per_day is None and orders.shortfall < 0


def test_the_first_and_last_day_of_a_month_and_an_empty_one():
    first = rnr.month([], date(2026, 12, 1), TARGETS)
    assert (first.days_gone, first.days_left) == (1, 30) and first.lines[0].projected == 0
    last = rnr.month(_days((1, 30, "30")), date(2026, 12, 31), TARGETS)
    assert last.days_left == 1 and last.lines[0].projected == 31
    assert last.lines[0].chart["end"] is None        # no days left to draw a dashed line over


def test_the_chart_ends_at_the_projection_and_draws_the_target():
    c = rnr.month(_days((1, 300, "1"), (21, 250, "1")), TODAY, TARGETS).lines[0].chart
    assert [t["text"] for t in c["ticks"]] == ["0", "250", "500", "750", ""]
    assert c["target_text"] == "1K"         # the target stands in for the axis step it falls on
    assert c["target_y"] == 0 and c["now"] == (70.97, 45.0) and c["end"] == (100.0, 18.81)
    assert rnr.scale(0) == [0, 1] and rnr.scale(3) == [0, 1, 2, 3]
    assert [rnr.short(v) for v in (0, 2500, 1_500_000)] == ["0", "2.5K", "1.5M"]


def test_the_picture_s_figures_end_above_the_target():
    """The team's layout (22 Dec 2026): 66 of 90 orders, $11,336.16 of $12,000."""
    got = rnr.month(_days((1, 30, "5000"), (21, 36, "6336.16")), TODAY,
                    {"2026-12": {"orders": 90, "revenue": Decimal(12000)}})
    orders, revenue = got.lines
    assert (round(orders.projected), orders.need_per_day) == (97, Decimal("2.40"))
    assert rnr.cash(revenue.projected, "$") == "$16,734.33"
    assert rnr.cash(-revenue.shortfall, "$") == "$4,734.33" and got.outlook == "Projected Surplus"


def test_the_last_row_is_named_by_where_the_month_ends():
    def name(orders, revenue):
        return rnr.month(_days((1, orders, revenue)), TODAY, TARGETS).outlook
    assert name(1, "1") == "Projected Shortfall" and name(2000, "900000") == "Projected Surplus"
    assert name(2000, "1") == "Projected Surplus or Shortfall"


def test_percentages_are_rounded_once():
    line = rnr.Line("revenue", Decimal(5000), *[Decimal("1822.36")] * 2, *[None] * 5)
    assert line.share(line.projected) == Decimal("36.4")      # 36.447: not 36.45, then 36.5


def test_amounts_have_separators():
    assert [rnr.cash(v, "$") for v in (0, "16734.333", 1234567)] == ["$0.00", "$16,734.33", "$1,234,567.00"]
    assert [rnr.cash(v, "\u20b9", 0) for v in (5, 5214, 123456, 12345678)] == [
        "\u20b95", "\u20b95,214", "\u20b91,23,456", "\u20b91,23,45,678"]


def test_the_chart_s_labels_never_sit_on_each_other():
    def chart(day, orders, target=1000):
        return rnr.month([row(date(2026, 12, 1), orders, "1")], date(2026, 12, day),
                         {"2026-12": {"orders": target}}).lines[0].chart
    assert chart(22, 550)["now_label"] == "left"
    assert chart(30, 550)["now_label"] is None          # the projection is right beside it
    assert chart(31, 550)["now_label"] == "left"        # nothing is projected any more
    assert chart(10, 300)["now_label"] == "right" and chart(2, 1)["now_label"] is None
    assert not chart(22, 100)["target_below"]
    assert [d["day"] for d in chart(22, 550)["dates"]] == [1, 10, 22, 31]
    assert [d["day"] for d in chart(3, 550)["dates"]] == [1, 10, 20, 31]


def test_a_total_close_to_the_target_keeps_both_labels_readable():
    """23 Dec 2026: "$11,336 (23 Dec, today)" sat on "Target: $12,000"."""
    c = rnr.month(_days((1, 1, "1500"), (12, 1, "5000"), (20, 1, "4836")), date(2026, 12, 23),
                  {"2026-12": {"revenue": Decimal("12000")}}).lines[1].chart
    # The total over the target's line, the target's label under it.
    assert c["now_label"] == "left" and c["now_label_y"] == c["target_y"] < c["now"][1] and c["target_below"]
    assert c["now_label_y"] - c["end"][1] >= rnr.LABEL_TALL        # clear of the projection's label


def test_no_two_labels_meet_whatever_the_figures():
    shown = 0
    for last in range(1, 32):
        for target in range(100, 2001, 50):
            for first_day in (100, 450, 850):                       # early jump, then flat, or steady
                steady = [(1000 - first_day) / max(last - 1, 1)] * (last - 1)
                total, so_far = 0, []
                for n in [first_day, *steady]:
                    total += n
                    so_far.append(Decimal(str(round(total, 2))))
                c = rnr.chart(so_far, so_far[-1] * 31 / max(last - 1, 1), Decimal(target), 31)
                if not c["now_label"]:
                    continue
                shown += 1
                y, line = c["now_label_y"], c["target_y"]
                now = (y - rnr.LABEL_TALL - 2, y) if c["now_label"] == "left" else (y, y + rnr.LABEL_TALL + 2)
                label = (line, line + 8) if c["target_below"] else (line - 8, line)
                assert label[1] <= now[0] or label[0] >= now[1], (last, target, first_day)
                assert not now[0] < line < now[1], (last, target, first_day)
    assert shown > 1000                                             # and it is not simply left out


def test_dates_within_the_month_use_their_own_pace():
    """1-10 Dec: 100 orders / 10 days x 31 = 310. What is needed a day is what
    the whole month still lacks: (1,000 - 550) / 10, not (1,000 - 100) / 10."""
    days = _days((1, 100, "1000"), (11, 450, "9000"))
    got = rnr.period(days, date(2026, 12, 1), date(2026, 12, 10), TODAY, TARGETS, month_by_day=days)
    orders = got.lines[0]
    assert (orders.actual, orders.per_day, orders.projected) == (100, 10, 310)
    assert (orders.need_per_day, orders.projected_pct, orders.shortfall) == (45, 31, 690)
    assert (got.days_gone, got.days_left, got.dates, got.so_far, got.final) == (10, 10, "1\u201310 Dec", False, False)
    assert orders.chart["pace_from"] == orders.chart["now"]


def test_dates_that_start_later_and_run_to_today():
    """16-22 Dec: 6 finished days, today still going; the dashed line is the
    whole month at their pace, so it starts from 0 on the 1st."""
    days = _days((1, 500, "1"), (16, 60, "600"))
    got = rnr.period(days, date(2026, 12, 16), TODAY, TODAY, TARGETS, month_by_day=days)
    orders = got.lines[0]
    assert (got.days_gone, orders.actual, orders.per_day, orders.projected) == (6, 60, 10, 310)
    assert orders.need_per_day == 44            # (1,000 - 560) / 10
    c = orders.chart
    assert (c["first"], len(c["so_far"]), c["pace_from"]) == (16, 7, (0.0, 100.0))
    assert c["now_label"] is None               # it would sit on the dashed line
    assert c["line"].startswith("48.39,100.0 ") and c["area"].endswith(" 48.39,100")


def test_one_day_is_a_whole_day():
    got = rnr.period(_days((22, 2, "20")), TODAY, TODAY, TODAY, TARGETS)
    assert (got.days_gone, got.lines[0].projected, got.dates) == (1, 62, "22 Dec")


def test_a_finished_month_is_its_result():
    """November: nothing projected, nothing needed; its own target."""
    by_day = [row(date(2026, 11, 3), 90, "900"), row(date(2026, 12, 3), 5, "50")]
    months = {**TARGETS, "2026-11": {"orders": 120}}
    got = rnr.period(by_day, date(2026, 11, 1), date(2026, 11, 30), TODAY, months)
    orders, revenue = got.lines
    assert (got.final, got.days_left, got.outlook) == (True, 0, "Shortfall")
    assert (orders.actual, orders.projected, orders.achieved_pct, orders.shortfall) == (90, 90, 75, 30)
    assert orders.need_per_day is None and orders.chart["end"] is None
    assert revenue.actual == 900 and revenue.target is None
    part = rnr.period(by_day, date(2026, 11, 1), date(2026, 11, 10), TODAY, months)
    assert (part.final, part.over, part.lines[0].projected, part.lines[0].need_per_day) == (False, True, 270, None)


def test_which_days_it_shows():
    this = (date(2026, 12, 1), TODAY)
    def shown(first, last):
        got = rnr.span(first, last, TODAY)
        return got[:2], bool(got[2])
    assert shown(date(2026, 12, 1), date(2026, 12, 31)) == (this, False)       # days to come: up to today
    assert shown(date(2026, 11, 1), date(2026, 11, 30)) == ((date(2026, 11, 1), date(2026, 11, 30)), False)
    assert shown(date(2026, 11, 29), date(2026, 12, 5)) == (this, True)        # two months
    assert shown(date(2025, 12, 1), TODAY) == (this, True)                     # the same month a year apart
    assert shown(None, None) == (this, True)                                   # All time
    assert shown(date(2026, 12, 25), date(2026, 12, 28)) == (this, True)       # not started


def test_the_days_written_under_the_chart_for_picked_dates():
    assert rnr._dates(1, 10, 31) == [1, 10, 31] and rnr._dates(16, 22, 31) == [1, 22, 31]
    assert rnr._dates(9, 20, 31) == [1, 9, 20, 31] and rnr._dates(2, 8, 31) == [1, 10, 20, 31]
    assert rnr._dates(16, 30, 30) == [1, 16, 30] and rnr._dates(1, 30, 30) == [1, 10, 20, 30]


def this_month(monkeypatch, tenant, tz) -> date:
    today = datetime.now(ZoneInfo(tz)).date()
    monkeypatch.setattr(settings_for(tenant), "dashboard_targets",
                        '{"%s":{"orders":1000,"revenue":"5000"}}' % today.strftime("%Y-%m"))
    return today


def card_of(page: str) -> str:
    return html.unescape(page.split("data-rnr>", 1)[1].split("</section>", 1)[0])


def check(page: str, today: date, currency: str):
    """Dates over two months: the card stays on this month, and says so."""
    card = card_of(page)
    assert "The dates picked are not within one month" in card
    want = rnr.month([row(today.replace(day=1), 5, "1234.5")], today,
                     {today.strftime("%Y-%m"): {"orders": 1000, "revenue": Decimal(5000)}})
    orders, revenue = want.lines
    assert _cell(card, "target", "orders") == "1,000"
    assert _cell(card, "actual", "orders") == "5 0.5% of target"
    assert _cell(card, "per-day", "orders") == f"{orders.per_day:.2f} / day"
    assert _cell(card, "actual", "revenue") == f"{currency}1,234.50 24.7% of target"
    assert _cell(card, "projected", "revenue") == rnr.cash(revenue.projected, currency)
    assert _cell(card, "projected-pct", "revenue").startswith(f"{revenue.share(revenue.projected)}% (")
    assert _cell(card, "projected-pct", "revenue").endswith(f"vs {currency}5K)")
    word = "short" if orders.shortfall > 0 else "ahead"
    assert _cell(card, "shortfall", "orders").endswith(f"orders {word}")
    assert re.findall(r'data-rnr-chart="(\w+)"', card) == ["orders", "revenue"]
    assert card.count("data-rnr-target/>") == card.count("data-rnr-target-label") == 2


def check_last_month(page: str, today: date):
    """The whole of last month: its result, no projection, its target not set."""
    card, last = card_of(page), today.replace(day=1) - timedelta(days=1)
    assert ">Run Rate</h2>" in card and f"What {last:%B} came to" in card and f"All {last.day} Days Complete" in card
    assert _cell(card, "target", "orders") == "Not set"
    assert 'data-rnr-row="projected"' not in card and 'data-rnr-row="need"' not in card
    assert "data-rnr-projection" not in card and "not within one month" not in card


async def test_smo_us_stays_on_this_month_for_dates_over_two(session, everything, monkeypatch):  # noqa: F811
    from app.admin.routes import dashboard
    today = this_month(monkeypatch, tenants.US, "America/New_York")

    async def days(session, channel, first, last):
        assert (first, last) == (today.replace(day=1), today)
        return [row(first, 5, "1234.5")], None
    monkeypatch.setattr(dashboard, "_us_month_days", days)
    past = today.replace(day=1) - timedelta(days=1)
    client = _client(session)
    check(client.get(f"/admin/?range=custom&from={past.replace(day=1) - timedelta(days=1)}&to={past}").text, today, "$")
    assert "The dates picked are not within one month" in card_of(client.get("/admin/?range=all").text)
    check_last_month(client.get(f"/admin/?range=custom&from={past.replace(day=1)}&to={past}").text, today)


async def test_smo_us_follows_dates_within_a_month(session, everything):  # noqa: F811
    """1-15 Dec of the fixture: the card's orders are the page's own."""
    from app.admin.routes import dashboard
    first, last = date(2026, 12, 1), date(2026, 12, 15)
    done = sum(d["figures"].completed for d in (await dashboard._us_month_days(session, "all", first, last))[0])
    card = card_of(_client(session).get(f"/admin/?range=custom&from={first}&to={last}").text)
    assert done and _cell(card, "actual", "orders").split()[0] == str(done)
    assert "1\u201315 Dec" in card and "not within one month" not in card


async def test_its_days_are_the_dashboard_s_own_counts(session, everything):  # noqa: F811
    """1-15 Dec of the fixture: the same orders and revenue as the KPI cards."""
    from app.admin.routes import dashboard
    first, last = date(2026, 12, 1), date(2026, 12, 15)
    with tenants.use(tenants.US):
        by_day, error = await dashboard._us_month_days(session, "all", first, last)
        assert error is None
        got = [line.actual for line in rnr.month(by_day, last, {}).lines]
        loaded = await all_orders.load(session, first, last)
        total = all_orders.combine(loaded.rows, "all", first, last, loaded.prior).total
        assert got == [total.completed, total.revenue] == [19, Decimal("1295.82")]


async def test_an_unread_website_is_said_not_hidden(session, everything, monkeypatch):  # noqa: F811
    from app.admin.routes import dashboard
    past = this_month(monkeypatch, tenants.US, "America/New_York").replace(day=1) - timedelta(days=1)

    async def days(session, channel, first, last):
        return [], "The website's Orders API could not be reached"
    monkeypatch.setattr(dashboard, "_us_month_days", days)
    page = _client(session).get(
        f"/admin/?range=custom&from={past.replace(day=1) - timedelta(days=1)}&to={past}").text
    assert "data-rnr-partial" in page
