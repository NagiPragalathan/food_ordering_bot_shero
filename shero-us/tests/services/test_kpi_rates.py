"""The two core KPIs on every dashboard (client review, 28 Dec 2026): new
customer conversion % and repeat rate %, against standing targets
(services/kpi_rates.py), and the Settings page's KPI targets card."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from app.core.config import settings
from app.services import kpi_rates
from app.services.kpi_rates import Rate
from tests.admin.test_india_dashboard import admin  # noqa: F401


def utc(y, mo, d, h=12):
    return datetime(y, mo, d, h, tzinfo=timezone.utc)


def test_rate_reads_as_a_percentage_against_its_target():
    assert Rate(2, 3, Decimal(5)).text == "66.7%"
    assert Rate(2, 3, Decimal(5)).tone == "good"
    assert Rate(1, 40, Decimal(5)).tone == "warn"            # 2.5% under 5%
    assert Rate(1, 20, Decimal(5)).met is True                 # exactly on target counts
    assert Rate(0, 0, Decimal(5)).text == "—" and Rate(0, 0, Decimal(5)).tone == "default"
    assert Rate(1, 2).target_text == "no target" and Rate(1, 2, Decimal("7.5")).target_text == "target 7.5%"


def test_phones_match_on_their_last_ten_digits():
    assert kpi_rates.phone10("+1 (555) 123-4567") == kpi_rates.phone10("5551234567") == "5551234567"
    assert kpi_rates.phone10("12345") == ""


def test_repeat_rate_is_phones_with_two_orders_over_phones_with_one():
    history = kpi_rates._group([
        ("+15551230001", utc(2026, 10, 1)), ("15551230001", utc(2026, 12, 1)),   # one phone, two orders
        ("+15551230002", utc(2026, 12, 2)),
        ("+15551230003", utc(2026, 12, 3)), ("+15551230004", None), ("", utc(2026, 12, 3)),
    ])
    assert kpi_rates.repeat_rate(history).text == "33.3%"
    # As it stood at the end of October: one buyer, no repeat yet.
    assert kpi_rates.repeat_rate(history, upto=utc(2026, 10, 31)) == Rate(0, 1, None)


def test_weekly_counts_first_orders_only_in_the_week_they_happened():
    history = kpi_rates._group([("5550000001", utc(2026, 12, 15)), ("5550000001", utc(2026, 12, 22)),
                                ("5550000002", utc(2026, 12, 23))])
    leads = {date(2026, 12, 15): 10, date(2026, 12, 23): 4}
    rows = kpi_rates.weekly(history, leads, zone="UTC", today=date(2026, 12, 24),
                            conversion_target=Decimal(5), repeat_target=Decimal(30), weeks=2)
    this, last = rows
    assert (this["start"], this["so_far"], this["leads"], this["new"]) == (date(2026, 12, 21), True, 4, 1)
    assert this["conversion"].text == "25.0%"                 # the 22 Dec repeat order never counts
    assert this["repeat"].text == "50.0%"
    assert (last["leads"], last["new"], last["conversion"].text, last["repeat"].text) == (10, 1, "10.0%", "0.0%")
    assert kpi_rates.weekly(history, leads, zone="UTC", today=date(2026, 12, 24), conversion_target=None,
                            repeat_target=None, weeks=1, with_repeat=False)[0]["repeat"] is None


def test_targets_default_to_the_review_and_saved_ones_win(monkeypatch):
    monkeypatch.setattr(settings, "kpi_targets", "")
    saved = kpi_rates.targets()
    assert saved["smo"] == {"conversion": Decimal(5), "repeat": Decimal(30)}      # SMO US
    assert saved["sft"]["conversion"] == Decimal(10) and saved["party"]["repeat"] == Decimal(10)
    monkeypatch.setattr(settings, "kpi_targets", '{"smo":{"conversion":"6","repeat":""}}')
    assert kpi_rates.targets()["smo"] == {"conversion": Decimal(6), "repeat": None}
    monkeypatch.setattr(settings, "kpi_targets", "not json")
    assert kpi_rates.targets()["smo"]["conversion"] == Decimal(5)


def test_read_form_keeps_good_boxes_and_names_the_bad_ones():
    chosen, bad = kpi_rates.read_form({"target_smo_conversion": "5.5%", "target_smo_repeat": "",
                                       "target_party_repeat": "abc", "target_sft_conversion": "150"})
    assert chosen["smo"] == {"conversion": "5.5"}
    assert bad == ["Party Orders repeat", "Shero Food Training conversion"]
    assert kpi_rates.read_form({"target_smo_conversion": "5.0"})[0]["smo"] == {"conversion": "5"}


def test_settings_card_saves_the_targets(admin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "kpi_targets", "")
    r = admin.post("/admin/targets/kpi", data={"target_smo_conversion": "6", "target_smo_repeat": "35",
                                               "target_party_repeat": "12", "target_sft_conversion": "11"})
    assert r.status_code in (302, 303) and r.headers["location"].endswith("#kpi-targets")
    assert kpi_rates.targets()["smo"] == {"conversion": Decimal(6), "repeat": Decimal(35)}
    bad = admin.post("/admin/targets/kpi", data={"target_smo_conversion": "lots"})
    assert bad.status_code in (302, 303)
    assert kpi_rates.targets()["smo"]["conversion"] == Decimal(6)          # nothing saved


def test_settings_card_lists_each_dashboard(monkeypatch):
    from app.admin.routes import targets as target_routes
    monkeypatch.setattr(settings, "kpi_targets", "")
    rows = target_routes.kpi_card()["rows"]
    assert [(r["key"], r["conversion"], r["repeat"], r["has_repeat"]) for r in rows] == \
        [("smo", "5", "30", True), ("party", "", "10", True), ("sft", "10", "", False)]


def test_the_us_repeat_target_changes_on_28_december():
    """Client, 28 Dec 2026: "15% from 1st Nov to 27th Dec and 30% from 28th Dec"."""
    from app.core import tenants

    now = Decimal(30)
    assert [kpi_rates.repeat_target_on(d, now) for d in (
        date(2026, 10, 31), date(2026, 11, 1), date(2026, 12, 27), date(2026, 12, 28))] == [None, 15, 15, 30]
    with tenants.use(tenants.DST):
        assert kpi_rates.repeat_target_on(date(2026, 12, 1), Decimal(10)) == 10      # SMO India: as set


def test_each_week_s_repeat_rate_is_held_against_the_target_of_then():
    history = kpi_rates._group([("5550000001", utc(2026, 12, 15)), ("5550000002", utc(2026, 12, 16)),
                                ("5550000001", utc(2026, 12, 22))])
    rows = kpi_rates.with_repeat_targets_then(kpi_rates.weekly(
        history, {}, zone="UTC", today=date(2026, 12, 29), conversion_target=Decimal(5),
        repeat_target=Decimal(30), weeks=3))
    assert [(r["repeat"].target, r["repeat"].text) for r in rows] == [(30, "50.0%"), (15, "50.0%"), (15, "0.0%")]
