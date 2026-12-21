"""SFT's Count by on Overview and Leads: Converted counts each step on the day
it happened; Lead came in counts the leads who came in during the range, and
how far they got. Overview defaults to Converted, the Leads list to Lead came in."""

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


def test_overview_has_a_revenue_card_of_its_own(admin, two_leads):  # noqa: F811
    # Owner, 17 Dec 2026: revenue was only the Enrolled card's small line.
    page = admin.get("/admin/sft?tab=overview&range=7").text
    card = page.split("data-sft-revenue", 1)[1].split("</div>\n</div>", 1)[0]
    assert ">Revenue<" in card and "499" in card and "paid by 1 enrolment(s)" in card

def test_overview_by_lead_counts_only_this_ranges_leads(admin, two_leads):  # noqa: F811
    page = admin.get("/admin/sft?tab=overview&range=7&by=lead").text
    assert re.search(r'aria-current="true"[^>]*>Lead came in</a>', page)
    steps = funnel(page)
    assert steps[c.STAGES[c.NEW]] == 1 and steps[c.STAGES[c.ENROLLED]] == 0
    assert rate(page, "Link to paid") == "-"


def test_leads_list_shows_new_unpaid_leads_by_default(admin, two_leads):  # noqa: F811
    # The Leads list is the team's work list: a date range must never hide a
    # lead who came in but has not paid (the client saw an empty list).
    default = admin.get("/admin/sft?tab=leads&range=today").text
    assert "Fresh Lead" in default and "Late Payer" not in default
    assert re.search(r'aria-current="true"[^>]*>Lead came in</a>', default)
    csv = admin.get("/admin/sft/export?what=leads&range=today").text
    assert "Fresh Lead" in csv and "Late Payer" not in csv


def test_leads_list_follows_count_by(admin, two_leads):  # noqa: F811
    converted = admin.get("/admin/sft?tab=leads&range=7&by=converted").text
    assert "Late Payer" in converted and "Fresh Lead" not in converted
    by_lead = admin.get("/admin/sft?tab=leads&range=7&by=lead").text
    assert "Fresh Lead" in by_lead and "Late Payer" not in by_lead
    # All time lists everyone, whichever way it counts.
    every = admin.get("/admin/sft?tab=leads").text
    assert "Late Payer" in every and "Fresh Lead" in every


def test_count_by_links_keep_the_range_and_only_show_where_it_applies(admin):  # noqa: F811
    page = admin.get("/admin/sft?tab=leads&range=custom&from=2026-11-01&to=2026-11-30&page=2").text
    links = re.findall(r'href="([^"]*by=converted[^"]*)"', page)
    assert links and all("range=custom" in l and "tab=leads" in l and "page=" not in l
                         for l in links)
    # A tab's own default count is not written into its forms: it could only
    # travel to a tab whose default differs.
    assert 'name="by"' not in page
    assert 'name="by"' not in admin.get("/admin/sft?tab=overview&range=7").text
    # Picked, it stays on this tab's forms.
    assert '<input type="hidden" name="by" value="converted">' in admin.get(
        "/admin/sft?tab=leads&range=7&by=converted").text
    # Customers already counts by payment date: no switch there.
    assert "data-sft-count-by" not in admin.get("/admin/sft?tab=customers&range=7").text


def sidebar_link(html: str, tab: str) -> str:
    return re.search(rf'href="([^"]*\?tab={tab}[^"]*)"', html).group(1).replace("&amp;", "&")


def test_leads_always_opens_on_all_time_and_lead_came_in(admin, two_leads):  # noqa: F811
    # The client's own path: pick dates (and the other count) on Overview, then
    # open Leads from the sidebar. Every lead is still there.
    overview = admin.get("/admin/sft?tab=overview&range=7&by=lead").text
    link = sidebar_link(overview, "leads")
    assert "range=" not in link and "by=" not in link
    leads_page = admin.get(link).text
    assert "Fresh Lead" in leads_page and "Late Payer" in leads_page
    assert re.search(r'aria-current="true"[^>]*>Lead came in</a>', leads_page)
    assert ">All time<" in leads_page
    # ...and the other way: dates picked on Leads do not follow to Overview.
    assert "range=" not in sidebar_link(admin.get("/admin/sft?tab=leads&range=today").text,
                                        "overview")


def test_a_plain_search_on_leads_stays_on_all_time(admin):  # noqa: F811
    form = admin.get("/admin/sft?tab=leads").text.split("data-sft-lead-filters", 1)[1]
    form = form.split("</form>", 1)[0]
    assert 'name="range"' not in form and 'name="by"' not in form


def test_a_funnel_stage_opens_the_leads_it_counted(admin, two_leads):  # noqa: F811
    overview = admin.get("/admin/sft?tab=overview&range=7").text
    links = dict((name, href.replace("&amp;", "&")) for href, name in re.findall(
        r'<a href="([^"]*reached=[^"]*)"[^>]*>\s*<div[^>]*><span>([^<]+)</span>', overview))
    new, enrolled = links[c.STAGES[c.NEW]], links[c.STAGES[c.ENROLLED]]
    assert "range=7" in new and "by=converted" in new
    # Counted by conversion: New = the lead who came in this week; Enrolled =
    # the one who paid this week, though they came in 60 days ago.
    page = admin.get(new).text
    assert "Fresh Lead" in page and "Late Payer" not in page and "data-sft-reached" in page
    page = admin.get(enrolled).text
    assert "Late Payer" in page and "Fresh Lead" not in page
    # Counted by lead: nobody who came in this week has enrolled.
    page = admin.get(enrolled.replace("by=converted", "by=lead")).text
    assert "Late Payer" not in page and "Fresh Lead" not in page
    # The CSV from that list has the same leads.
    csv = admin.get("/admin/sft/export?what=leads&range=7&by=converted&reached=enrolled").text
    assert "Late Payer" in csv and "Fresh Lead" not in csv


# --- a step a lead went past without stopping at counts as reached ------------------------
@pytest.fixture
async def skipped_questions(session):
    """Two leads who came in today: one asked a question and is still at
    Questions; one went from the brochure straight to paying (no question)."""
    times = {c.NEW: NOW.isoformat(), c.CONTACTED: NOW.isoformat(),
             c.INTERESTED: NOW.isoformat(), c.BROCHURE_SENT: NOW.isoformat()}
    session.add(SftLead(whatsapp_number="15550004001", name="Asker", source="Meta Ad",
                        goal="business", stage=c.QUESTIONS, created_at=NOW, pay_token="ask00001",
                        stage_times={**times, c.QUESTIONS: NOW.isoformat()}))
    session.add(SftLead(whatsapp_number="15550004002", name="Straight Payer", source="Meta Ad",
                        goal="business", stage=c.ENROLLED, created_at=NOW, pay_token="pay00001",
                        link_sent_at=NOW, paid_at=NOW, amount_paid=Decimal("499"),
                        stage_times={**times, c.PAYMENT_PENDING: NOW.isoformat(),
                                     c.ENROLLED: NOW.isoformat()}))
    await session.flush()


@pytest.mark.parametrize("by", ["converted", "lead"])
def test_the_funnel_never_goes_up(admin, skipped_questions, by):  # noqa: F811
    page = admin.get(f"/admin/sft?tab=overview&range=7&by={by}").text
    steps = [funnel(page)[c.STAGES[s]] for s in c.FUNNEL]
    # The payer went past Questions on the way to paying: both leads reached it.
    assert steps == [2, 2, 2, 2, 2, 1, 1]
    assert all(a >= b for a, b in zip(steps, steps[1:]))
    # The Questions bar opens the same 2 leads it counts.
    listed = admin.get(f"/admin/sft?tab=leads&range=7&by={by}&reached=questions").text
    assert "Asker" in listed and "Straight Payer" in listed
    listed = admin.get(f"/admin/sft?tab=leads&range=7&by={by}&reached=payment_pending").text
    assert "Straight Payer" in listed and "Asker" not in listed


def test_a_skipped_step_counts_on_the_day_they_went_past_it(admin, two_leads):  # noqa: F811
    # Late Payer came in 60 days ago and paid today without asking anything:
    # this week they went past Questions (counted), not New (that was 60 days ago).
    page = admin.get("/admin/sft?tab=overview&range=7").text
    steps = funnel(page)
    assert steps[c.STAGES[c.QUESTIONS]] == 1 and steps[c.STAGES[c.NEW]] == 1
    listed = admin.get("/admin/sft?tab=leads&range=7&by=converted&reached=questions").text
    assert "Late Payer" in listed and "Fresh Lead" not in listed


# --- rates never pass 100%, and test payments are in no figure -----------------------------
@pytest.fixture
async def old_links_paid_now(session):
    """Three leads from 60 days ago whose links went out then and who paid
    today; one link sent today, not paid. By conversion date that used to read
    "Link to paid 300%"."""
    for i in range(3):
        session.add(SftLead(whatsapp_number=f"1555000200{i}", name=f"Old {i}", source="Meta Ad",
                            stage=c.ENROLLED, created_at=OLD, link_sent_at=OLD, link_clicked_at=OLD,
                            stage_times={c.NEW: OLD.isoformat(), c.PAYMENT_PENDING: OLD.isoformat(),
                                         c.ENROLLED: NOW.isoformat()},
                            paid_at=NOW, amount_paid=Decimal("499"), pay_token=f"old0000{i}"))
    session.add(SftLead(whatsapp_number="15550002009", name="Link Today", source="Meta Ad",
                        stage=c.PAYMENT_PENDING, created_at=NOW, link_sent_at=NOW,
                        stage_times={c.NEW: NOW.isoformat(), c.PAYMENT_PENDING: NOW.isoformat()},
                        pay_token="today000"))
    await session.flush()


def test_no_rate_passes_100_percent_by_conversion_date(admin, old_links_paid_now):  # noqa: F811
    page = admin.get("/admin/sft?tab=overview&range=7").text
    assert rate(page, "Link to paid") == "0%"          # of the 1 link sent this week, 0 paid
    assert rate(page, "Payment link opened") == "0%"
    assert rate(page, "Overall conversion") == "0%"    # of the 1 lead who came in, 0 paid
    shown = [int(p) for p in re.findall(r'tabular-nums[^>]*>(\d+)%<', page)]
    assert shown and max(shown) <= 100
    # The funnel still counts each step on its day: 3 enrolled, 1 new lead - and
    # shows no "300%" beside it.
    steps = funnel(page)
    assert steps[c.STAGES[c.ENROLLED]] == 3 and steps[c.STAGES[c.NEW]] == 1
    block = page.split("data-sft-funnel", 1)[1].split("Sitting at each stage", 1)[0]
    assert "300%" not in block
    # The source's Conversion is of its own leads too.
    row = page.split(">Meta Ad</a>", 1)[1].split("</tr>", 1)[0]
    assert re.findall(r">(\d+%|-)<", row)[-1] == "0%"


@pytest.fixture
async def a_test_payment(session):
    session.add(SftLead(whatsapp_number="15550003001", name="Tester", source="WhatsApp",
                        stage=c.ENROLLED, created_at=NOW, link_sent_at=NOW, paid_at=NOW,
                        test_payment=True, amount_paid=Decimal("499"), pay_token="test0001",
                        stage_times={c.NEW: NOW.isoformat(), c.PAYMENT_PENDING: NOW.isoformat(),
                                     c.ENROLLED: NOW.isoformat()}))
    await session.flush()


@pytest.mark.parametrize("by", ["converted", "lead"])
def test_a_test_payment_is_in_no_figure(admin, a_test_payment, by):  # noqa: F811
    page = admin.get(f"/admin/sft?tab=overview&range=7&by={by}").text
    assert funnel(page)[c.STAGES[c.ENROLLED]] == 0
    assert rate(page, "Link to paid") == "0%" and rate(page, "Overall conversion") == "0%"
    assert ", 1 enrolled" not in page                  # the daily chart's bar
    listed = admin.get(f"/admin/sft?tab=leads&range=7&by={by}&reached=enrolled").text
    assert "Tester" not in listed
