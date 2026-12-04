"""SFT's Count by on Overview and Leads: Converted (the default) counts each
step on the day it happened; Lead came in counts the leads who came in during
the range, and how far they got."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.db.models import SftLead
from app.sft import content as c
from tests.sft.test_admin import admin  # noqa: F401  (the signed-in admin client)

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=60)


@pytest.fixture
async def two_leads(session):
    """Late: came in 60 days ago, link sent and paid today. Fresh: came in today."""
    session.add(SftLead(whatsapp_number="15550001001", name="Late Payer", source="Meta Ad",
                        goal="business", stage=c.ENROLLED, created_at=OLD,
                        stage_times={c.NEW: OLD.isoformat(), c.PAYMENT_PENDING: NOW.isoformat(),
                                     c.ENROLLED: NOW.isoformat()},
                        link_sent_at=NOW, paid_at=NOW, amount_paid=Decimal("499"), pay_token="late0000"))
    session.add(SftLead(whatsapp_number="15550001002", name="Fresh Lead", source="Meta Ad",
                        stage=c.NEW, created_at=NOW, stage_times={c.NEW: NOW.isoformat()},
                        pay_token="fresh000"))
    await session.flush()


def funnel(html: str) -> dict[str, int]:
    block = html.split("data-sft-funnel", 1)[1].split("Sitting at each stage", 1)[0]
    return {name: int(n) for name, n in re.findall(
        r'<span>([^<]+)</span>\s*<span class="tabular-nums">(\d+)', block)}


def rate(html: str, label: str) -> str:
    return re.search(rf'>{label}</span>\s*<span class="text-lg[^>]*>([^<]+)</span>', html).group(1)


def test_overview_counts_a_late_payment_today_by_default(admin, two_leads):  # noqa: F811
    page = admin.get("/admin/sft?tab=overview&range=7").text
    assert re.search(r'aria-current="true"[^>]*>Converted</a>', page)
    assert "by conversion date" in page
    steps = funnel(page)
    assert steps[c.STAGES[c.ENROLLED]] == 1 and steps[c.STAGES[c.NEW]] == 1
    assert rate(page, "Link to paid") == "100%"
    assert "Each stage counted on the day it was reached" in page


def test_overview_by_lead_counts_only_this_ranges_leads(admin, two_leads):  # noqa: F811
    page = admin.get("/admin/sft?tab=overview&range=7&by=lead").text
    assert re.search(r'aria-current="true"[^>]*>Lead came in</a>', page)
    steps = funnel(page)
    assert steps[c.STAGES[c.NEW]] == 1 and steps[c.STAGES[c.ENROLLED]] == 0
    assert rate(page, "Link to paid") == "-"


def test_leads_list_follows_count_by(admin, two_leads):  # noqa: F811
    converted = admin.get("/admin/sft?tab=leads&range=7").text
    assert "Late Payer" in converted and "Fresh Lead" not in converted
    by_lead = admin.get("/admin/sft?tab=leads&range=7&by=lead").text
    assert "Fresh Lead" in by_lead and "Late Payer" not in by_lead
    # All time lists everyone, whichever way it counts.
    every = admin.get("/admin/sft?tab=leads").text
    assert "Late Payer" in every and "Fresh Lead" in every


def test_count_by_links_keep_the_range_and_only_show_where_it_applies(admin):  # noqa: F811
    page = admin.get("/admin/sft?tab=leads&range=custom&from=2026-11-01&to=2026-11-30&page=2").text
    links = re.findall(r'href="([^"]*by=lead[^"]*)"', page)
    assert links and all("range=custom" in l and "tab=leads" in l and "page=" not in l
                         for l in links)
    assert '<input type="hidden" name="by" value="converted">' in page
    # Customers already counts by payment date: no switch there.
    assert "data-sft-count-by" not in admin.get("/admin/sft?tab=customers&range=7").text
