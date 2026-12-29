"""Meta ads by campaign: Meta's figures next to the leads each campaign
brought, on the SMO dashboards, the SFT Overview and the Download report."""

from __future__ import annotations

import io
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.core.config import settings
from app.db.models import AdminUser, Customer, Order, OrderStage, PaymentStatus, SftLead
from app.db.session import get_session
from app.services import ad_report, ad_spend, report
from app.sft import periods
from tests.services.test_website_orders import api  # noqa: F401  (the US KPI block needs the website)

NOW = datetime.now(timezone.utc)


def spend(*campaigns) -> ad_spend.Spend:
    rows = [ad_spend.Campaign(name, Decimal(amount), chats, forms)
            for name, amount, chats, forms in campaigns]
    return ad_spend.Spend(total=sum((r.spend for r in rows), Decimal(0)),
                          campaigns=[(r.name, r.spend) for r in rows], rows=rows, as_of=NOW)


def test_every_lead_lands_in_one_row_and_the_rows_add_up():
    ads = spend(("SMO_Chennai", "100", 12, 0), ("SMO_Sweets", "50", 4, 0), ("SMO_Idle", "10", 0, 0))
    ad_map = {"a1": "SMO_Chennai", "a2": "SMO_Sweets", "k1": "IN_KOB_Locations"}
    L = ad_report.Lead
    leads = [L("a1", True, paid=True, revenue=Decimal("30")), L("a1", True), L("a1", True),
             L("a2", True, paid=True, revenue=Decimal("20")),
             L("k1", True),                 # another business's campaign
             L("zz", True),                 # an ad Meta no longer knows
             L(None, True),                 # Meta Ad without an ad id
             L(None, False), L(None, False, paid=True, revenue=Decimal("5"))]
    t = ad_report.build(ads, ad_map, leads)
    rows = {r.name: r for r in t.rows}
    assert [r.name for r in t.rows][:3] == ["SMO_Chennai", "SMO_Sweets", "SMO_Idle"]
    assert (rows["SMO_Chennai"].leads, rows["SMO_Chennai"].paid) == (3, 1)
    assert rows["SMO_Chennai"].per_lead == Decimal("100") / 3
    assert rows["SMO_Chennai"].per_paid == Decimal("100")
    assert rows["SMO_Idle"].leads == 0 and rows["SMO_Idle"].per_lead is None
    assert rows[ad_report.OTHER_CAMPAIGN].leads == 1 and rows[ad_report.OTHER_CAMPAIGN].spend is None
    assert rows[ad_report.AD_NOT_FOUND].leads == 1
    assert rows[ad_report.NO_AD_ID].leads == 1
    assert rows[ad_report.NO_AD].leads == 2 and rows[ad_report.NO_AD].paid == 1
    assert sum(r.leads for r in t.rows) == t.total.leads == len(leads)
    # The leads this business's ads brought: all rows but "not from an ad" and
    # another business's campaign (its spend is not here), so the cost per
    # lead card divides by the same number as the table's ad total.
    assert (t.ad_total.leads, t.ad_total.paid, t.ad_total.spend) == (6, 2, Decimal("160"))
    assert t.ad_total.revenue == Decimal("50")
    assert t.ad_total.conversations == 16 and t.gap == 10


def test_uploaded_lead_form_leads_have_their_own_row():
    t = ad_report.build(spend(("SFT_Forms", "40", 0, 7)), {},
                        [ad_report.Lead(None, False, uploaded=True)] * 3)
    assert t.has_forms
    assert {r.name: r.leads for r in t.rows}[ad_report.UPLOADED] == 3


# --- On the pages ------------------------------------------------------------------
def client(session, role: str | None = "admin") -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True, role=role)
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def meta(monkeypatch):
    """SMO's two campaigns and SFT's one in the account, with Meta's
    conversations; the ad-level answer maps each ad to its campaign."""
    monkeypatch.setattr(settings, "meta_ads_account_id", "act_111222333")
    monkeypatch.setattr(settings, "meta_ads_token", "test-token-000000")
    monkeypatch.setattr(settings, "meta_ads_campaign_match", "SMO")
    monkeypatch.setattr(settings, "meta_ads_sft_campaign_match", "SFT")
    calls = []

    def chats(n):
        return [{"action_type": ad_spend.CONVERSATIONS, "value": str(n)},
                {"action_type": "link_click", "value": "999"}]

    async def fake_ads(account):
        calls.append({"edge": "ads"})
        return [{"id": "111", "campaign": {"name": "US_SMO_NJ"}},
                {"id": "222", "campaign": {"name": "US_SMO_NY"}},
                {"id": "333", "campaign": {"name": "US_SFT_Leads"}}]

    async def fake_fetch(account, params):
        calls.append(params)
        return [{"campaign_name": "US_SMO_NJ", "spend": "60.00", "account_currency": "USD",
                 "actions": chats(5)},
                {"campaign_name": "US_SMO_NY", "spend": "40.00", "actions": chats(3)},
                {"campaign_name": "US_SFT_Leads", "spend": "30.00", "actions": chats(4)}]

    monkeypatch.setattr(ad_spend, "_fetch", fake_fetch)
    monkeypatch.setattr(ad_spend, "_fetch_ads", fake_ads)
    ad_spend._cache.clear()
    return calls


async def test_a_failed_ad_list_is_not_asked_again_for_a_while(monkeypatch):
    monkeypatch.setattr(settings, "meta_ads_account_id", "act_111222333")
    monkeypatch.setattr(settings, "meta_ads_token", "test-token-000000")
    asked = []

    async def slow(account):
        asked.append(1)
        raise TimeoutError()

    monkeypatch.setattr(ad_spend, "_fetch_ads", slow)
    ad_spend._cache.clear()
    assert await ad_spend.ad_campaigns() == {} and await ad_spend.ad_campaigns() == {}
    assert len(asked) == 1                          # the second page did not wait on Meta


def test_whatsapp_chats_are_not_form_leads():
    """SMO -03 WA's real answer (1 Nov - 13 Dec 2026): 680 "leads" that are the
    bot's own Lead events for WhatsApp chats, and no lead form at all."""
    row = {"actions": [{"action_type": "lead", "value": "687"},
                       {"action_type": "onsite_conversion.lead_grouped", "value": "680"},
                       {"action_type": "offsite_complete_registration_add_meta_leads", "value": "680"},
                       {"action_type": ad_spend.CONVERSATIONS, "value": "621"}]}
    assert ad_spend._action(row, *ad_spend.FORM_LEADS) == 0
    assert ad_spend._action(row, ad_spend.CONVERSATIONS) == 621
    form = {"actions": [{"action_type": "leadgen_grouped", "value": "12"}]}
    assert ad_spend._action(form, *ad_spend.FORM_LEADS) == 12


@pytest.fixture
async def smo_leads(session, outlet):
    """Three leads from ad 111 (one paid 90), one from 222, one typed in."""
    for n, (ad, paid) in enumerate((("111", True), ("111", False), ("111", False),
                                     ("222", False), (None, False))):
        person = Customer(whatsapp_number=f"1732555{n}400", name=f"Ad {n}", created_at=NOW,
                          lead_source="Meta Ad" if ad else "WhatsApp", ad_id=ad,
                          stage_timestamps={"New Enquiry": NOW.isoformat()})
        session.add(person)
        await session.flush()
        if paid:
            session.add(Order(order_number=f"ADR-{n}", customer_id=person.id, outlet_id=outlet.id,
                              items=[], item_count=1, dish_total=Decimal("90"), total=Decimal("90"),
                              payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                              paid_at=NOW, created_at=NOW))
    await session.flush()


def campaign_row(html: str, name: str) -> list[str]:
    import re
    block = html.split(name, 1)[1].split("</tr>", 1)[0]
    return [c.strip() for c in re.findall(r"tabular-nums[^>]*>\s*([^<]*?)\s*</td>", block)]


def test_dashboard_shows_meta_campaigns_next_to_our_leads(session, smo_leads, meta):
    page = client(session).get("/admin/?range=30").text
    assert "data-meta-campaigns" in page and "Meta as of" in page
    nj = campaign_row(page, "US_SMO_NJ</div>")
    # spend, conversations, new leads, paid, revenue, cost / lead, cost / paid
    assert nj[0].endswith("60.00") and nj[1:4] == ["5", "3", "1"]
    assert nj[4].endswith("90.00") and nj[5].endswith("20.00") and nj[6].endswith("60.00")
    assert campaign_row(page, "US_SMO_NY</div>")[1:4] == ["3", "1", "0"]
    assert "US_SFT_Leads" not in page                          # SFT's campaign is not SMO's
    assert campaign_row(page, ad_report.NO_AD)[2] == "1"
    assert "Meta counts <b>8</b> conversations; <b>4</b> new leads" in page


def test_an_executive_never_sees_the_campaign_table(session, smo_leads, meta):
    page = client(session, "executive").get("/admin/?range=30").text
    assert "data-meta-campaigns" not in page and meta == []


def campaign_cards(html: str) -> dict[str, list[str]]:
    """{campaign: [CPL, spend, leads matched, Meta results]} from the KPI cards."""
    import re
    out = {}
    for card in html.split("data-campaign-card>")[1:]:
        card = card.split("</article>", 1)[0]
        name = re.search(r'title="([^"]*)"', card).group(1)
        out[name] = [" ".join(re.sub(r"<[^>]+>", " ", dd).split())
                     for dd in re.findall(r"<dd[^>]*>(.*?)</dd>", card, re.S)]
    return out


def test_kpi_cards_show_each_campaigns_spend_and_cpl(session, smo_leads, meta, api):
    page = client(session).get("/admin/?range=30").text
    cards = campaign_cards(page)
    assert set(cards) == {"US_SMO_NJ", "US_SMO_NY"}            # never SFT's
    cpl, spent, leads, results = cards["US_SMO_NJ"]
    assert cpl.endswith("20.00") and spent.endswith("60.00") and leads == "3"
    assert results.startswith("5 at ") and results.endswith("12.00")
    # Under the KPI cards, above the weekly table.
    assert page.index("data-perf-kpis") < page.index("data-campaign-cards") < page.index("data-kpi-weeks")
    assert "could not be tied" not in page


def test_an_executive_never_sees_the_campaign_cards(session, smo_leads, sft_leads, meta, api):
    for url in ("/admin/?range=30", "/admin/sft?tab=overview&range=30"):
        page = client(session, "executive").get(url).text
        assert "data-kpi-weeks" in page and "data-campaign-cards" not in page


def test_sft_cards_say_how_many_leads_no_campaign_can_claim(session, sft_leads, meta):
    page = client(session).get("/admin/sft?tab=overview&range=30").text
    cards = campaign_cards(page)
    assert set(cards) == {"US_SFT_Leads"} and cards["US_SFT_Leads"][2] == "2"
    assert "1 more Meta lead could not be tied to one campaign" in page     # the uploaded form lead


def test_no_cpl_is_made_up_when_metas_ad_list_is_missing():
    from app.templating import templates
    t = ad_report.build(spend(("SMO_A", "100", 4, 1), ("SMO_Off", "0", 0, 0)), {}, [ad_report.Lead("a1", True)])
    assert t.own[0].results == 5 and t.own[0].per_result == Decimal("20")
    assert t.own[1].per_result is None and t.unmatched == 1
    t.ad_map_missing = True
    html = str(templates.env.get_template("admin/_meta_campaigns.html").module.cards(t, lambda v: f"${v:.2f}"))
    assert campaign_cards(html) == {"SMO_A": ["—", "$100.00", "—", "5 at $20.00"]}   # an unspent one has no card
    assert "could not be read" in html


async def test_ad_sets_split_each_campaigns_figures(monkeypatch):
    S = ad_spend.AdSet
    async def adsets(*a, **k):
        return [S("s1", "Nepali | WA", "C1", Decimal("90"), 1000, 800, 20, 9, 0),
                S("s2", "Indian | WA", "C1", Decimal("10"), 0, 0, 0, 0, 0),
                S("s3", "Never ran", "C1"), S("s4", "Asians", "C2", Decimal("5"), 100, 90, 5, 1, 0)]
    async def ad_adsets():
        return {"a1": "s1", "a2": "s2"}
    monkeypatch.setattr(ad_spend, "adsets", adsets)
    monkeypatch.setattr(ad_spend, "ad_adsets", ad_adsets)
    async def adset_days(*a, **k):
        return {"s1": [date(2026, 12, d) for d in (1, 2, 3, 7, 8, 9, 10)], "s2": [date(2026, 12, 6)]}
    monkeypatch.setattr(ad_spend, "adset_days", adset_days)
    L = ad_report.Lead
    t = ad_report.build(spend(("C1", "100", 9, 0), ("C2", "5", 1, 0)),
                        {"a1": "C1", "a2": "C1", "old": "C1"},
                        [L("a1", True, paid=True, revenue=Decimal("30")), L("a1", True), L("a2", True),
                         L("old", True), L(None, False)])
    assert t.adsets is None                                   # not asked for yet
    await ad_report.add_adsets(t, None, None)
    nepali, indian = t.adsets["C1"]                           # the one that never ran is left out
    assert (nepali.name, nepali.leads, nepali.paid, nepali.revenue) == ("Nepali | WA", 2, 1, Decimal("30"))
    assert (nepali.per_lead, nepali.per_result, nepali.ctr, nepali.per_click) == (45, 10, 2.0, Decimal("4.5"))
    assert (indian.leads, indian.ctr, indian.per_click, indian.per_result) == (1, None, None, None)
    from app.templating import templates
    macro = templates.env.get_template("admin/_meta_campaigns.html").module.cards
    html = str(macro(t, lambda v: f"${v:.2f}"))
    assert html.count("data-adset=") == 3 and "Never ran" not in html
    # The timeline: 10 days, one bar per unbroken run.
    assert t.span == (date(2026, 12, 1), date(2026, 12, 10))
    assert nepali.runs == [(date(2026, 12, 1), date(2026, 12, 3)), (date(2026, 12, 7), date(2026, 12, 10))]
    assert t.place(nepali.runs[1]) == (60, 40)
    assert "left: 60.00%; width: 40.00%" in html and "Ran 01 Dec to 03 Dec, 07 Dec to 10 Dec" in html
    assert html.count("data-adset-bar=") == 3 and html.count("data-adset-timeline") == 3
    # Each campaign opens and closes on its own, open to begin with.
    assert html.count("<details open") == html.count("data-adset-chart=") == 2
    assert html.count("<details") == html.count("</details>") == html.count("</summary>") == 3
    t.span = None                                             # days not read: no timeline, bars stay
    bare = str(macro(t, lambda v: f"${v:.2f}"))
    assert "data-adset-timeline" not in bare and bare.count("data-adset-bar=") == 3
    unknown = html.split("data-adset-unknown", 1)[1].split("</tr>", 1)[0]
    assert ">1</td>" in unknown                               # the lead whose ad has no ad set
    # Meta refused the ad sets: the campaigns still show, and it says so.
    async def down(*a, **k):
        return None
    monkeypatch.setattr(ad_spend, "adsets", down)
    t.adsets = None
    await ad_report.add_adsets(t, None, None)
    html = str(macro(t, lambda v: f"${v:.2f}"))
    assert "data-adsets-missing" in html and "data-campaign-card>" in html


async def test_ad_sets_are_read_from_meta_for_our_campaigns_only(monkeypatch, meta):
    asked = []
    async def fetch(account, params):
        asked.append(params)
        return [{"campaign_name": "US_SMO_NJ", "adset_id": "7", "adset_name": "Nepali", "spend": "12.5",
                 "impressions": "400", "reach": "300", "inline_link_clicks": "8",
                 "actions": [{"action_type": ad_spend.CONVERSATIONS, "value": "3"}]},
                {"campaign_name": "US_SFT_Leads", "adset_id": "8", "adset_name": "x", "spend": "99"}]
    async def ads(account):
        return [{"id": "111", "campaign": {"name": "US_SMO_NJ"}, "adset": {"id": "7"}}, {"id": "112"}]
    monkeypatch.setattr(ad_spend, "_fetch", fetch)
    monkeypatch.setattr(ad_spend, "_fetch_ads", ads)
    ad_spend._cache.clear()
    found = await ad_spend.adsets(None, None, "SMO")
    assert [(a.id, a.name, a.spend, a.impressions, a.link_clicks, a.conversations) for a in found] \
        == [("7", "Nepali", Decimal("12.5"), 400, 8, 3)]
    await ad_spend.adsets(None, None, "SMO")
    assert len(asked) == 1 and asked[0]["level"] == "adset"   # the 10-minute copy
    assert await ad_spend.ad_adsets() == {"111": "7"}
    async def broken(account, params):
        raise RuntimeError("limit")
    monkeypatch.setattr(ad_spend, "_fetch", broken)
    assert await ad_spend.adsets(None, None, "SMO", fresh=True) is None


def test_refresh_asks_meta_again(session, smo_leads, meta):
    client(session).get("/admin/?range=30")
    asked = len(meta)
    client(session).get("/admin/?range=30")
    assert len(meta) == asked                                  # the 10-minute copy
    client(session).get("/admin/?range=30&refresh=1")
    assert len(meta) > asked


async def test_download_report_has_the_campaigns_sheet(session, smo_leads, meta):
    rng = periods.resolve("30", tz=settings.report_timezone)
    wb = load_workbook(io.BytesIO(await report.workbook(session, rng, "converted", with_spend=True)))
    rows = [[c.value for c in r] for r in wb["Meta campaigns"].iter_rows(min_row=2)]
    nj = next(r for r in rows if r[0] == "US_SMO_NJ")
    assert nj[1:6] == [60.0, 5, 0, 3, 1]
    total = next(r for r in rows if r[0] == "All leads")
    assert total[4] == 5


@pytest.fixture
async def sft_leads(session):
    for n, (source, ad, paid) in enumerate((("Meta Ad", "333", True), ("Meta Ad", "333", False),
                                            ("Upload: Facebook ad", None, False),
                                            ("WhatsApp", None, False))):
        session.add(SftLead(whatsapp_number=f"1555777{n}000", source=source, ad_id=ad,
                            pay_token=f"tok{n}adreport",
                            stage="enrolled" if paid else "new", created_at=NOW,
                            stage_times={"new": NOW.isoformat()},
                            paid_at=NOW if paid else None, amount_paid=99 if paid else None))
    await session.flush()


def test_sft_overview_campaigns_and_cost_per_ad_lead(session, sft_leads, meta):
    page = client(session).get("/admin/sft?tab=overview&range=30").text
    row = campaign_row(page, "US_SFT_Leads</div>")
    assert row[0].endswith("30") and row[1:4] == ["4", "2", "1"]
    assert "US_SMO_NJ" not in page
    # The ads team, 22 Dec 2026: over the 3 an ad brought (2 clicked + 1 lead
    # form), not the one who wrote by themselves: 30 / 3.
    card = page.split('data-us-card="cpl"', 1)[1].split("</details>", 1)[0]
    assert "spend ÷ 3 Meta lead(s)" in card and ">$10<" in card.replace("\n", "").replace(" ", "")
    assert "Meta ads 2\nWhatsApp 1\nUploaded 1" in page


def test_main_dashboard_leaves_sft_to_its_own_page(session, sft_leads, smo_leads):
    page = client(session, "executive").get("/admin/?range=30").text
    assert "Shero Food Training: " not in page and "data-sft-leads-note" not in page
    india = client(session, "executive").get("/dst/admin/?range=30").text
    assert "data-sft-leads-note" not in india


async def test_customers_stage_filter_lists_who_reached_it_as_the_funnel_counts(session):
    """The bot moves a customer from Cuisine Selected to Cart Created at once:
    'Cuisine Selected' lists everyone who passed it, 'now:' only who sits there."""
    for n, (times, now) in enumerate(((["New Enquiry", "Cuisine Selected", "Cart Created"], "Cart Created"),
                                      (["New Enquiry"], "New Enquiry"))):
        session.add(Customer(whatsapp_number=f"1732555{n}777", name=f"Stage {n}", created_at=NOW,
                             lead_source="WhatsApp", lead_stage=now,
                             stage_timestamps={t: NOW.isoformat() for t in times}))
    await session.flush()
    reached = client(session).get("/admin/customers?stage=Cuisine+Selected").text
    assert "Stage 0" in reached and "Stage 1" not in reached
    assert "Cuisine Selected · 1" in reached and "data-stage-at" in reached
    assert "reached <b" in reached and "(as the Dashboard funnel counts)" in reached
    now = client(session).get("/admin/customers?stage=Cart+Created&at=now").text
    assert "Stage 0" in now and "Stage 1" not in now and "sitting at <b" in now
    empty = client(session).get("/admin/customers?stage=Cuisine+Selected&at=now").text
    assert "Stage 0" not in empty and "Cuisine Selected · 0" in empty
    old_link = client(session).get("/admin/customers?stage=now%3ACart+Created").text
    assert "Stage 0" in old_link and "Stage 1" not in old_link     # links already shared still work
