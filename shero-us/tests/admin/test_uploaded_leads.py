"""People added from an uploaded list are not leads (owner, 16 Dec 2026):
they stay out of Leads, conversion, the funnel and cost per lead, are
counted on their own, and have their own tab on the Customers page."""

from __future__ import annotations

import re

from app.db.models import Customer
from app.services import metrics
from app.sft import periods
from tests.admin.test_dashboard_range import NOW, admin, stat  # noqa: F401


async def _people(session):
    for n, source in enumerate(("Direct", "Meta Ad", "Upload", "Upload: blast list")):
        session.add(Customer(whatsapp_number=f"1732555{n:04d}", name=f"Person {n}", created_at=NOW,
                             lead_source=source, stage_timestamps={"New Enquiry": NOW.isoformat()}))
    await session.flush()


async def test_uploaded_people_are_not_leads(session):
    await _people(session)
    s = await metrics.summary(session, periods.resolve("7"), periods.CONVERTED)
    assert s.stats["leads"] == 2 and s.stats["meta_leads"] == 1
    assert s.stats["uploaded"] == 2
    assert s.funnel[0]["count"] == 2                      # New Enquiry: leads only
    days = await metrics.daily(session, periods.resolve("7"))
    assert sum(d["leads"] for d in days) == 2


async def test_the_dashboard_shows_them_apart(admin, session):  # noqa: F811
    await _people(session)
    page = admin.get("/admin/?range=7").text
    assert stat(page, "Leads") == "2"
    assert "2 uploaded, not counted" in page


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
    assert split == {"Direct": 1, "Meta Ad": 1}            # uploaded people are not leads
    assert sum(split.values()) == s.stats["leads"]
