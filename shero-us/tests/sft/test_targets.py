"""SFT's own monthly targets with run rate (owner, 21 Dec 2026: "build SFT
targets with run rate"): enrolments and revenue saved as SFT_TARGETS (never
SMO US's DASHBOARD_TARGETS, the same settings), shown on Overview as SMO US
and SMO India show theirs; test payments count for nothing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.core.config import settings
from app.db.models import SftLead
from app.services import targets
from app.sft import content as c
from tests.sft.test_admin import admin  # noqa: F401  (the signed-in admin client)

NOW = datetime.now(timezone.utc) - timedelta(minutes=1)
TODAY = datetime.now(ZoneInfo(settings.sft_timezone)).date()
MONTH = TODAY.strftime("%Y-%m")


@pytest.fixture
async def paid(session):
    """One real enrolment ($499) and one test payment, both this month."""
    for n, test in ((1, False), (2, True)):
        session.add(SftLead(whatsapp_number=f"1555000700{n}", name=f"Payer {n}", source="Meta Ad",
                            stage=c.ENROLLED, created_at=NOW, link_sent_at=NOW, paid_at=NOW,
                            test_payment=test, amount_paid=Decimal("499"), pay_token=f"tgt0000{n}",
                            stage_times={c.NEW: NOW.isoformat(), c.ENROLLED: NOW.isoformat()}))
    await session.flush()


@pytest.fixture
def sft_targets(monkeypatch):
    monkeypatch.setattr(settings, "sft_targets", '{"%s":{"orders":10,"revenue":"4990"}}' % MONTH)


def _card(page: str) -> str:
    return page.split("data-sft-targets", 1)[1].split("data-sft-modules", 1)[0]


def test_this_month_shows_enrolments_against_the_target_with_run_rate(admin, paid, sft_targets):  # noqa: F811
    card = _card(admin.get("/admin/sft?tab=overview&range=month").text)
    enrolments = card.split('data-target-row="orders"', 1)[1].split("</tr>", 1)[0]
    revenue = card.split('data-target-row="revenue"', 1)[1].split("</tr>", 1)[0]
    assert ">Enrolments<" in enrolments and ">10<" in enrolments and ">1<" in enrolments   # the test payment is out
    assert "$499<" in revenue and "$4,990<" in revenue and "$4,491 remaining" in revenue
    want = targets.for_range(TODAY.replace(day=1), TODAY, 1, Decimal("499"), TODAY,
                             targets.parse(settings.sft_targets)).lines[0]
    run = card.split('data-run-rate="orders"', 1)[1].split("</td>", 1)[0]
    assert f"{want.run_rate_pct}%" in run and f"{want.per_day}/day" in run
    assert "enrolments" in card and "orders" not in card.replace('data-target-row="orders"', "") \
        .replace('data-run-rate="orders"', "").replace('data-days-ahead="orders"', "")


def test_the_run_rate_kpi_card_on_any_dates(admin, paid, sft_targets):  # noqa: F811
    """Owner, 21 Dec 2026: a Run rate card in the KPI row, "filter wise":
    revenue in the dates picked / their days * days in the month."""
    months = targets.parse(settings.sft_targets)
    # This month: the 1st to today. All time: from the first day with figures
    # (the only payment is today's).
    for rng, pace in (("month", targets.month_pace(TODAY, 1, Decimal("499"), months)),
                      ("all", targets.pace(TODAY, TODAY, 1, Decimal("499"), months))):
        page = admin.get(f"/admin/sft?tab=overview&range={rng}").text
        card = page.split('data-us-card="run-rate"', 1)[1].split("</details>", 1)[0]
        # The test payment is out.
        assert f"{pace.revenue_pct}% of " in card and f"÷ {pace.days_gone} days × {pace.days_in_month}" in card, rng
    # Lead to enrolment, then Run rate, then the team's two.
    keys = page.split("data-sft-cards", 1)[1].split("data-sft-targets", 1)[0]
    import re
    assert re.findall(r'data-us-card="([a-z-]+)"', keys)[-4:] == ["conversion", "run-rate", "needs-team", "with-team"]


def test_all_time_still_shows_this_month_s_run_rate(admin, paid, sft_targets):  # noqa: F811
    card = _card(admin.get("/admin/sft?tab=overview&range=all").text)
    row = card.split('data-month-run-rate-row="orders"', 1)[1].split("</tr>", 1)[0]
    assert ">Enrolments<" in row and ">1<" in row and ">10<" in row
    # No "no target for these dates" above it: this month has one.
    assert "data-target-unset" not in card


def test_no_target_says_where_to_set_it(admin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "sft_targets", "")
    card = _card(admin.get("/admin/sft?tab=overview&range=month").text)
    assert "data-target-unset" in card and "tab=settings#targets" in card.replace("&amp;", "&")


def test_sft_targets_save_apart_from_smo_us(admin, session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "dashboard_targets", '{"2026-12":{"orders":100}}')
    page = admin.get("/admin/sft?tab=settings").text
    assert 'id="targets"' in page and "/admin/sft/targets" in page and "Enrolments" in page
    ok = admin.post("/admin/sft/targets", data={"month": [MONTH], "orders": ["12"], "revenue": ["$6,000"]})
    assert ok.status_code == 303 and ok.headers["location"].endswith("tab=settings#targets")
    assert targets.parse(settings.sft_targets) == {MONTH: {"orders": 12, "revenue": Decimal("6000.00")}}
    assert settings.dashboard_targets == '{"2026-12":{"orders":100}}'       # SMO US's untouched
    bad = admin.post("/admin/sft/targets", data={"month": [MONTH], "orders": ["twelve"], "revenue": [""]})
    assert bad.status_code == 303 and targets.parse(settings.sft_targets)[MONTH]["orders"] == 12
