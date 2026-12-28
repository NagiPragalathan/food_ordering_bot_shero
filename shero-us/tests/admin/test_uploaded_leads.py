"""People added from an uploaded list (owner, 16 Dec 2026): they stay out of
conversion, the funnel and cost per lead, are counted on their own, and have
their own tab on the Customers page. SMO US counts them in Total leads
(client, 28 Dec 2026); SMO India does not."""

from __future__ import annotations

import re

from app.core import tenants
from app.db.models import Customer
from app.services import metrics
from app.sft import periods
from tests.admin.test_dashboard_range import NOW, admin, stat  # noqa: F401


async def _people(session):
    for n, source in enumerate(("Direct", "Meta Ad", "Upload", "Upload: blast list")):
        session.add(Customer(whatsapp_number=f"1732555{n:04d}", name=f"Person {n}", created_at=NOW,
                             lead_source=source, stage_timestamps={"New Enquiry": NOW.isoformat()}))
    await session.flush()


async def test_uploaded_people_count_in_total_leads_only(session):
    await _people(session)
    s = await metrics.summary(session, periods.resolve("7"), periods.CONVERTED)
    assert s.stats["leads"] == 2 and s.stats["meta_leads"] == 1
    assert s.stats["uploaded"] == 2
    assert s.funnel[0]["count"] == 2                      # New Enquiry: leads only
    days = await metrics.daily(session, periods.resolve("7"))
    assert sum(d["leads"] for d in days) == 2
    assert s.stats["total_leads"] == sum(d["total_leads"] for d in days) == 4
    with tenants.use(tenants.DST):                        # SMO India: apart, as before
        s = await metrics.summary(session, periods.resolve("7"), periods.CONVERTED)
        days = await metrics.daily(session, periods.resolve("7"))
    assert s.stats["total_leads"] == sum(d["total_leads"] for d in days) == s.stats["leads"] == 2


async def test_the_dashboard_counts_them_and_says_how_many(admin, session):  # noqa: F811
    await _people(session)
    page = admin.get("/admin/?range=7").text
    assert stat(page, "Leads") == "4"
    assert "2 uploaded" in page and "not counted" not in page


async def test_the_customers_page_has_a_tab_for_each(admin, session):  # noqa: F811
    await _people(session)
    page = admin.get("/admin/customers?range=7&date=came").text
    tabs = dict(re.findall(r'data-customer-tab="(\w+)"[^>]*>\s*[^<]+<span[^>]*>(\d+)</span>', page))
    assert tabs == {"everyone": "4", "messaged": "2", "uploaded": "2"}
    uploaded = admin.get("/admin/customers?range=7&date=came&origin=uploaded").text
    assert "Person 2" in uploaded and "Person 3" in uploaded and "Person 0" not in uploaded
    leads = admin.get("/admin/customers?range=7&date=came&origin=messaged").text
    assert "Person 0" in leads and "Person 1" in leads and "Person 2" not in leads
    csv = admin.get("/admin/customers/export.csv?range=7&date=came&origin=uploaded").text
    assert "Person 2" in csv and "Person 0" not in csv


async def test_leads_are_split_by_source_and_the_split_adds_up(session):
    """Owner, 16 Dec 2026: "need to show the split up of leads and their sources"."""
    await _people(session)
    s = await metrics.summary(session, periods.resolve("7"), periods.CONVERTED)
    split = {r["source"]: r["leads"] for r in s.stats["lead_sources"]}
    assert split == {"Direct": 1, "Meta Ad": 1}            # who messaged only
    assert sum(split.values()) == s.stats["leads"]


async def test_the_report_and_the_connector_say_the_same(session, monkeypatch):
    """The Download report and the connector's daily_report carry the card's
    total and its CPL: 60 over the one Meta ad lead, not over all four."""
    import io
    from decimal import Decimal

    from openpyxl import load_workbook

    from app.api.routes import integration
    from app.services import ad_spend, report

    async def spend(*args, **kwargs):
        return ad_spend.Spend(total=Decimal("60"), rows=[ad_spend.Campaign("US_SMO", Decimal("60"))])

    async def ad_campaigns(**kwargs):
        return {}

    monkeypatch.setattr(ad_spend, "spend", spend)
    monkeypatch.setattr(ad_spend, "ad_campaigns", ad_campaigns)
    await _people(session)
    wb = load_workbook(io.BytesIO(await report.workbook(session, periods.resolve("7"), "converted", with_spend=True)))
    rows = {r[0].value: r[1].value for r in wb["Summary"].iter_rows() if r[0].value}
    assert (rows["Total leads"], rows["Leads"], rows["Uploaded"]) == (4, 2, 2)
    assert rows["Cost per lead (CPL)"] == rows["Cost per Meta lead"] == 60
    got = (await integration.report(date_range="7", start=None, end=None, by="converted", session=session))["data"]
    assert (got["total_leads"], got["leads"], got["uploaded"]) == (4, 2, 2)
    assert sum(d["total_leads"] for d in got["daily"]) == 4
    assert float(got["marketing"]["cost_per_lead"]) == 60
