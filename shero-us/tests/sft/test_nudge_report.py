"""The SFT Nudges report (app/sft/nudge_report.py): per stage and per
message, what was sent, what failed, and who replied or paid afterwards."""

from __future__ import annotations

import csv
import io
from datetime import timedelta
from decimal import Decimal

from app.sft import config, leads, nudge_report, nudges, payments
from app.sft import content as c
from tests.sft.conftest import say
from tests.sft.test_admin import admin  # noqa: F401 - the fixture

PRIYA, MEENA, TESTER = "15551230011", "15551230012", "15551230013"


async def _nudged(session, rec):
    cfg = await config.save(session, {"mode": "live", "send_from_hour": 0,
                                      "send_until_hour": 24}, "t")       # any hour
    people = {}
    for number, name in ((PRIYA, "Priya"), (MEENA, "Meena"), (TESTER, "Tester")):
        await say(session, cfg, "SFT", number=number)
        await say(session, cfg, name, number=number)
        people[name] = await leads.get(session, number)
    people["Tester"].source = "Test chat"
    stage = people["Priya"].stage
    for lead in people.values():
        assert await nudges.one(session, lead, cfg, leads.now() + timedelta(hours=25))
    # One that could not go out.
    await leads.event(session, people["Meena"], "followup", "Follow-up 2 of 3: could not be sent",
                      data={"n": 2, "template": "sft_followup_2", "how": ""})
    # Priya writes back, then pays.
    await say(session, cfg, "Is it online?", number=PRIYA)
    await payments.mark_paid(session, people["Priya"], cfg, amount=Decimal("99"),
                             currency="usd", payment_intent="pi_r1")
    await session.flush()
    return cfg, people, stage


async def test_the_report_counts_sends_failures_replies_and_payments(session, rec):
    _, _, stage = await _nudged(session, rec)
    report = await nudge_report.build(session, [])
    row = next(r for r in report.stages if r.name == c.STAGES[stage])
    assert (row.sent, row.failed, row.leads) == (2, 1, 2)       # the test chat lead is left out
    assert (len(row.replied), len(row.paid)) == (1, 1)
    assert (row.replied_percent, row.paid_percent) == (50, 50)
    assert (report.total.sent, report.total.failed, report.total.leads) == (2, 1, 2)
    first = next(r for r in report.messages if r.name == "sft_followup_1")
    assert (first.sent, first.leads, len(first.paid)) == (2, 2, 1)
    assert next(r for r in report.messages if r.name == "sft_followup_2").failed == 1


async def test_a_reply_or_payment_before_the_nudge_does_not_count(session, rec):
    cfg = await config.save(session, {"mode": "live", "send_from_hour": 0,
                                      "send_until_hour": 24}, "t")
    await say(session, cfg, "SFT", number=PRIYA)
    await say(session, cfg, "Priya", number=PRIYA)
    lead = await leads.get(session, PRIYA)
    assert await nudges.one(session, lead, cfg, leads.now() + timedelta(hours=25))
    await session.flush()
    row = (await nudge_report.build(session, [])).total
    assert (row.sent, len(row.replied), len(row.paid)) == (1, 0, 0)    # their messages came first


async def test_the_report_page_and_its_csv(admin, session, rec):  # noqa: F811
    _, _, stage = await _nudged(session, rec)
    page = admin.get("/admin/sft?tab=nudges&section=report").text
    assert "data-sft-nudge-report" in page and f'data-report-row="{c.STAGES[stage]}"' in page
    assert "data-report-total" in page and "By message" in page and "sft_followup_1" in page
    assert "Priya" not in page and PRIYA not in page                 # counts only
    got = admin.get("/admin/sft/export?what=nudges&range=all")
    assert got.status_code == 200 and "sft-nudges-report-" in got.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(got.text.lstrip(chr(0xFEFF)))))
    assert rows[0] == ["Stage", *nudge_report.COLUMNS]
    assert [c.STAGES[stage], "2", "1", "0", "2", "1", "50%", "1", "50%"] in rows
    assert ["Message", *nudge_report.COLUMNS] in rows


async def test_no_nudges_says_so(admin, session):  # noqa: F811
    page = admin.get("/admin/sft?tab=nudges&section=report").text
    assert "No nudges in these dates." in page
