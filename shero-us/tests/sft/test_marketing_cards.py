"""SFT Overview's marketing cards: Meta ad spend on SFT's own campaigns, and
what a lead and an enrolment cost (admins only; executives never see spend).
SFT's campaigns sit in SMO US's ad account, so they are picked by SFT's own
words (META_ADS_SFT_CAMPAIGN_MATCH), never SMO US's."""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.core.config import settings
from app.db.models import AdminUser, AppSetting
from app.db.session import get_session
from app.services import ad_spend
from app.sft import leads, payments
from tests.sft.conftest import say

HIDDEN = ("data-marketing-cards", "data-ad-spend", ">Ad spend<", ">Cost per lead<",
          ">Cost per enrolment<")


def client(session, role: str | None) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True, role=role)
    return TestClient(app, follow_redirects=False)


def stat(html: str, label: str) -> str:
    block = html.split(f">{label}</div>", 1)[1]
    return re.search(r'tabular-nums[^>]*>\s*([^<]+?)\s*</div>', block).group(1)


@pytest.fixture
async def enrolments(session, cfg, rec):
    """Three leads came in; two paid for real, one paid in test mode (in no figure)."""
    for n, test in enumerate((False, False, True)):
        number = f"1555123100{n}"
        await say(session, cfg, "SFT", number=number)
        await say(session, cfg, f"Lead {n}", number=number)
        lead = await leads.get(session, number)
        await payments.mark_paid(session, lead, cfg, amount=Decimal("99"), currency="usd",
                                 payment_intent=f"pi_mk_{n}", test=test)
    await session.flush()


@pytest.fixture
def meta(monkeypatch):
    """Meta ad spend set up in SMO US's account, with Meta's answer faked:
    25 + 35 on SFT's campaigns, 1000 on SMO US's own."""
    monkeypatch.setattr(settings, "meta_ads_account_id", "act_111222333")
    monkeypatch.setattr(settings, "meta_ads_token", "test-token-000000")
    monkeypatch.setattr(settings, "meta_ads_campaign_match", "SMO")
    monkeypatch.setattr(settings, "meta_ads_sft_campaign_match", "SFT, Training")
    calls = []

    async def fake_fetch(account, params):
        calls.append((account, params))
        return [{"campaign_name": "US_SFT_Leads", "spend": "25.00", "account_currency": "USD"},
                {"campaign_name": "Food Training | WA", "spend": "35.00"},
                {"campaign_name": "US_SMO_NJ_Orders", "spend": "1000.00"}]

    monkeypatch.setattr(ad_spend, "_fetch", fake_fetch)
    ad_spend._cache.clear()
    return calls


def test_admin_sees_spend_and_costs(session, enrolments, meta):
    page = client(session, "admin").get("/admin/sft?tab=overview").text
    assert stat(page, "Enrolled") == "2"                      # the test payment is not counted
    assert stat(page, "Ad spend") == "$60"                    # SMO US's 1000 is not SFT's
    # Over every lead, as SMO's dashboards count it (owner, 17 Dec 2026):
    # 60 / the three who came in. None came from an ad, so no per-ad-lead cost.
    assert stat(page, "Cost per lead") == "$20" and "spend ÷ 3 lead(s)" in page
    assert "per Meta-ad lead" not in page
    assert stat(page, "Cost per enrolment") == "$30"          # 60 / 2 real enrolments
    assert "still settling" in page                           # the range reaches today
    account, params = meta[0]
    assert account == "111222333" and "time_range" in params
    assert "test-token-000000" not in str(params)             # the token is never in the URL


def test_an_unsaved_login_counts_as_admin(session, enrolments, meta):
    page = client(session, None).get("/admin/sft?tab=overview").text
    assert "data-ad-spend" in page


def test_an_executive_never_sees_spend(session, enrolments, meta):
    page = client(session, "executive").get("/admin/sft?tab=overview").text
    assert ">Enrolled<" in page
    for hidden in HIDDEN:
        assert hidden not in page
    assert meta == []                                         # Meta is not even asked


def test_a_meta_error_shows_on_the_card_and_the_page_still_loads(session, enrolments, meta,
                                                                 monkeypatch):
    async def broken(account, params):
        raise RuntimeError("Meta: (#200) Ad account owner has NOT grant ads_read")

    monkeypatch.setattr(ad_spend, "_fetch", broken)
    res = client(session, "admin").get("/admin/sft?tab=overview")
    assert res.status_code == 200
    assert "data-ad-spend-error" in res.text and "NOT grant ads_read" in res.text
    assert ">Cost per lead<" not in res.text


def test_without_sfts_own_words_no_spend_is_shown(session, enrolments, meta, monkeypatch):
    """SMO US's words, or none (every campaign), would count SMO US's ads as SFT's."""
    monkeypatch.setattr(settings, "meta_ads_sft_campaign_match", "")
    page = client(session, "admin").get("/admin/sft?tab=overview").text
    assert "data-ad-spend-unset" in page and ">Ad spend<" not in page
    assert meta == []


def test_no_cards_until_meta_is_set_up(session, enrolments, monkeypatch):
    monkeypatch.setattr(settings, "meta_ads_account_id", "")
    monkeypatch.setattr(settings, "meta_ads_token", "")
    page = client(session, "admin").get("/admin/sft?tab=overview").text
    assert "data-marketing-cards" not in page and ">Enrolled<" in page


def test_no_leads_or_enrolments_shows_a_dash(session, cfg, meta):
    page = client(session, "admin").get("/admin/sft?tab=overview").text
    assert stat(page, "Ad spend") == "$60"
    assert stat(page, "Cost per lead") == "—" and stat(page, "Cost per enrolment") == "—"


async def test_rules_pick_the_campaigns_and_smo_is_unchanged(meta):
    sft = await ad_spend.spend(None, None, rules="SFT, Training")
    smo = await ad_spend.spend(None, None)
    assert sft.total == Decimal("60") and sft.other == Decimal("1000")
    assert smo.total == Decimal("1000") and smo.other == Decimal("60")


async def test_sfts_campaign_words_are_saved_on_its_settings_page(session, cfg):
    admin = client(session, "admin")
    assert 'name="ads_campaign_match"' in admin.get("/admin/sft?tab=settings").text
    res = admin.post("/admin/sft/settings", data={"ads_campaign_match": "SFT, Training"})
    assert res.status_code in (302, 303)
    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == "META_ADS_SFT_CAMPAIGN_MATCH"))).scalar_one()
    assert row.value == "SFT, Training" and not row.is_secret


async def test_an_uploaded_blast_list_is_not_leads_nor_ad_leads(session, enrolments, meta):
    """17 Dec 2026: an 837-number blast list ("Upload") counted as leads, and as
    ad leads because "Upload" has the letters "ad". A lead-form upload
    ("Upload: Facebook ad") is still a lead from an ad."""
    from app.sft import analytics
    from app.db.models import SftLead
    assert analytics.from_ad(SftLead(source="Upload")) is False
    assert analytics.from_ad(SftLead(source="Upload: Facebook ad")) is True
    assert analytics.uploaded_list(SftLead(source="Upload")) is True
    assert analytics.uploaded_list(SftLead(source="Upload: Instagram ad")) is False
    for n in range(4):
        await leads.create(session, f"1555199900{n}", source="Upload", source_detail="blast.csv")
    await leads.create(session, "15551999100", source="Upload: Facebook ad")
    await session.flush()
    page = client(session, "admin").get("/admin/sft?tab=overview").text
    assert stat(page, "Leads") == "4"                         # 3 who wrote + 1 lead form
    assert "4 uploaded, not counted" in page
    assert stat(page, "Cost per lead") == "$15"               # 60 / 4
    assert "$60 per Meta-ad lead" in page                      # the one lead-form lead


async def test_the_team_cards_follow_the_dates(session, enrolments, meta):
    """Owner, 17 Dec 2026: the big number is the leads of these dates; how many
    are open now, whatever the dates, is underneath."""
    from datetime import datetime, timedelta, timezone
    old = await leads.create(session, "15551888000")
    old.created_at = datetime.now(timezone.utc) - timedelta(days=60)
    old.needs_attention = True
    await session.flush()
    from sqlalchemy import func
    from app.db.models import SftLead
    open_now = await session.scalar(select(func.count()).select_from(SftLead).where(
        SftLead.needs_attention.is_(True)))
    page = client(session, "admin").get("/admin/sft?tab=overview&range=7").text
    # The 60-day-old one is open now but not of these dates.
    assert stat(page, "Needs the team") == str(open_now - 1)
    assert f"{open_now} open now, all dates" in page


def test_the_overview_is_laid_out_as_smo_us(session, enrolments, meta):
    """Owner, 18 Dec 2026: every dashboard arranged like SMO US's: two rows of
    five cards for an admin (spend, leads, costs, enrolled, revenue, ROAS, the
    team), three and three for an executive, who never sees spend."""
    def rows(page):
        return [re.findall(r'data-us-card="([a-z-]+)"', part.split('data-kpi-row="2"', 1)[0])
                for part in page.split('data-kpi-row="')[1:]]

    admin = client(session, "admin").get("/admin/sft?tab=overview").text
    assert rows(admin) == [["ad-spend", "leads", "cpl", "enrolled", "revenue"],
                           ["cost-per-enrolment", "roas", "conversion", "run-rate", "needs-team", "with-team"]]
    assert stat(admin, "ROAS") == "3.30×"                     # $198 of 2 real enrolments ÷ $60
    assert stat(admin, "Lead to enrolment") == "66.7%"           # 2 of the 3 leads paid for real
    for module in ("data-sft-funnel", "data-sft-daily", "data-sft-details"):
        assert module in admin
    assert admin.index("data-sft-funnel") < admin.index("data-sft-daily") < admin.index("data-sft-details")
    executive = client(session, "executive").get("/admin/sft?tab=overview").text
    assert rows(executive) == [["leads", "enrolled", "revenue"], ["conversion", "run-rate", "needs-team", "with-team"]]
    assert ">ROAS<" not in executive
