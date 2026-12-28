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
    return page.split("data-sft-run-rate", 1)[1].split("data-sft-modules", 1)[0]


def _row(card: str, key: str) -> str:
    return card.split(f'data-rnr-row="{key}"', 1)[1].split("</tr>", 1)[0]


def test_this_month_shows_enrolments_against_the_target_with_run_rate(admin, paid, sft_targets):  # noqa: F811
    """The Run Rate card in place of Target vs achievement and the small Run
    rate card, as on SMO US (22 Dec 2026)."""
    page = admin.get("/admin/sft?tab=overview&range=month").text
    card = _card(page)
    assert ">Run Rate</h2>" in card and ">Enrolments</th>" in card and TODAY.strftime("%B %Y") in card
    assert ">10</td>" in _row(card, "target")
    assert "$4,990.00" in _row(card, "target")
    # One real enrolment: the test payment is out.
    assert ">1</b>" in _row(card, "actual") and "$499.00" in _row(card, "actual") and "10.0% of target" in _row(card, "actual")
    pace = targets.month_pace(TODAY, 1, Decimal("499"), targets.parse(settings.sft_targets))
    assert f"${pace.revenue_rate:,.2f}" in _row(card, "projected")
    left = pace.days_in_month - max(TODAY.day - 1, 1)
    assert f"{Decimal(9) / left:.2f} / day" in _row(card, "need") and f"${Decimal(4491) / left:,.2f} / day" in _row(card, "need")
    # It says enrolments, never orders.
    import re
    assert "orders" not in re.sub(r"<[^>]*>|<script>.*?</script>", "", card.split("<script>", 1)[0]).lower()
    # The cards it took the place of are off, and the KPI row closes up.
    assert "data-sft-targets" not in page and 'data-us-card="run-rate"' not in page
    keys = re.findall(r'data-us-card="([a-z-]+)"', page.split("data-sft-cards", 1)[1].split("data-sft-run-rate", 1)[0])
    assert keys == ["leads", "enrolled", "revenue", "conversion"]   # no ad spend set up here; KPI card, 28 Dec


def test_all_time_still_shows_this_month_s_run_rate(admin, paid, sft_targets):  # noqa: F811
    card = _card(admin.get("/admin/sft?tab=overview&range=all").text)
    assert "not within one month" in card and TODAY.strftime("%B %Y") in card
    assert ">1</b>" in _row(card, "actual") and "$4,990.00" in _row(card, "target")


async def test_a_finished_month_shows_its_own_enrolments_by_pacific_day(admin, session, paid, sft_targets):  # noqa: F811
    """Paid at 11.30pm Pacific on the last day of last month: last month's,
    though it is already this month in UTC."""
    pacific = ZoneInfo(settings.sft_timezone)
    last = TODAY.replace(day=1) - timedelta(days=1)
    at = datetime(last.year, last.month, last.day, 23, 30, tzinfo=pacific).astimezone(timezone.utc)
    session.add(SftLead(whatsapp_number="15550007009", name="Payer 9", source="WhatsApp", stage=c.ENROLLED,
                        created_at=at, paid_at=at, amount_paid=Decimal("99"), pay_token="tgt00009",
                        stage_times={c.NEW: at.isoformat(), c.ENROLLED: at.isoformat()}))
    await session.flush()
    card = _card(admin.get("/admin/sft?tab=overview&range=last_month").text)
    assert last.strftime("%B %Y") in card and ">1</b>" in _row(card, "actual") and "$99.00" in _row(card, "actual")
    assert "$499.00" in _row(_card(admin.get("/admin/sft?tab=overview&range=month").text), "actual")


def test_no_target_says_where_to_set_it(admin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "sft_targets", "")
    card = _card(admin.get("/admin/sft?tab=overview&range=month").text)
    assert "Not set" in _row(card, "target") and "tab=settings#targets" in card.replace("&amp;", "&")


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
