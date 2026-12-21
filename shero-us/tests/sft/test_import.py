"""Leads uploaded from a CSV on the Leads tab (app/sft/imports.py, app/admin/uploads.py):
added once, then the first follow-up template and the nudges, as any lead."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.admin import uploads
from app.sft import config, leads, nudges
from app.sft import content as c
from tests.sft.test_admin import admin  # noqa: F401 - fixture
from tests.sft.test_nudges import NOON, clock  # noqa: F401 - fixture

URL = "/admin/sft/import"
CSV = ("Name,WhatsApp,Email,Goal,Source\n"
       "Priya Raman,+1 (732) 555-0101,priya@example.com,Start a food business,Facebook\n"
       "Arun,7325550102,,Improve my skills,\n"
       "No number,,x@example.com,,\n"
       "Again,17325550102,,,\n"
       "\n")


def _upload(admin, text: str, **form):
    return admin.post(URL, files={"file": ("missing-leads.csv", text.encode(), "text/csv")},
                      data={"country_code": "1", **form})


async def test_uploaded_leads_are_added_once_and_reported(admin, session, cfg, rec, clock):
    done = _upload(admin, "﻿" + CSV)                # Excel's BOM
    assert done.status_code == 303
    priya = await leads.get(session, "17325550101")
    arun = await leads.get(session, "17325550102")       # 10 digits: country code added
    assert priya.name == "Priya Raman" and priya.email == "priya@example.com"
    assert priya.goal == "business" and priya.source == "Upload: Facebook"
    assert arun.goal == "skills" and arun.source == "Upload" and arun.stage == c.NEW
    assert "missing-leads.csv" in arun.source_detail

    # Uploaded again: nobody is added twice or changed.
    priya.name = "Priya R."
    _upload(admin, CSV)
    assert (await leads.get(session, "17325550101")).name == "Priya R."


# The blast report's own columns (15 Dec: its names went in empty).
BLAST = ("Name in sheet,Greeted as,WhatsApp number,Country,Gallabox,Error,Replied,Reply\n"
         "Meena Krishnan,Meena,+17325550111,US/Canada (+1),Accepted,,,\n"
         ",Ravi,+17325550112,US/Canada (+1),Accepted,,,\n")


async def test_a_blast_report_keeps_its_names(admin, session, cfg, rec, clock):
    _upload(admin, BLAST)
    assert (await leads.get(session, "17325550111")).name == "Meena Krishnan"
    # No full name: the first name it was greeted by.
    assert (await leads.get(session, "17325550112")).name == "Ravi"


async def test_first_and_last_name_are_joined(admin, session, cfg, rec, clock):
    _upload(admin, "First name,Last name,Phone\nAnita,Desai,+17325550113\n")
    assert (await leads.get(session, "17325550113")).name == "Anita Desai"


async def test_a_file_without_names_says_so_and_a_later_one_fills_them_in(
        admin, session, cfg, rec, clock):
    page = admin.get(_upload(admin, "WhatsApp number\n+17325550111\n+17325550112\n")
                     .headers["location"]).text
    assert "2 leads added" in page and "no name found" in page
    assert (await leads.get(session, "17325550111")).name is None
    named = await leads.get(session, "17325550112")
    named.name = "Ravi K."                          # named by the team meanwhile
    await session.commit()

    page = admin.get(_upload(admin, BLAST).headers["location"]).text
    assert "1 of them had no name: name filled in" in page
    assert (await leads.get(session, "17325550111")).name == "Meena Krishnan"
    assert (await leads.get(session, "17325550112")).name == "Ravi K."     # kept


async def test_the_report_names_the_skipped_lines(admin, cfg, rec, clock):
    flash = _upload(admin, CSV).headers["location"]
    assert flash.startswith("http://testserver/admin/sft?tab=leads")
    page = admin.get(flash).text
    assert "2 leads added" in page and "line 4" in page and "line 5" in page
    assert "the same number as line 3" in page


async def test_the_first_follow_up_goes_with_the_next_run_then_the_nudges(
        admin, session, cfg, rec, clock):
    _upload(admin, "WhatsApp,Name\n17325550101,Priya\n")
    lead = await leads.get(session, "17325550101")
    await nudges.run(session, NOON + timedelta(minutes=5))
    sent = [(kind, body) for kind, body, _ in rec.sent if kind == "template"]
    assert sent == [("template", "sft_followup_1")]
    assert lead.followups_sent == 1 and not lead.needs_attention   # no "never answered" task
    await nudges.run(session, NOON + timedelta(hours=48))        # 10:00 New York
    await nudges.run(session, NOON + timedelta(hours=170))
    assert [b for k, b, _ in rec.sent if k == "template"] == [
        "sft_followup_1", "sft_followup_2", "sft_followup_3"]


async def test_an_upload_behind_200_older_leads_still_gets_its_follow_ups(
        admin, session, cfg, rec, clock):
    """16 Dec 2026: each pass read only the 200 open leads with the oldest
    activity, the same 200 every time; 753 of 837 uploaded leads never got a
    follow-up. Now every open lead is read, page by page."""
    from app.db.models import SftLead
    old = NOON - timedelta(days=30)
    for n in range(250):            # older open leads with nothing due: follow-ups done
        session.add(SftLead(whatsapp_number=f"1555700{n:04d}", name="Done", source="WhatsApp",
                            stage=c.NEW, followups_sent=len(cfg.followup_hours),
                            last_activity_at=old + timedelta(minutes=n), created_at=old,
                            # their team tasks were raised long ago (once each)
                            attention_raised=[c.NEW, "followups_done"],
                            pay_token=f"done{n:04d}"))
    await session.flush()
    _upload(admin, "WhatsApp,Name\n17325550101,Priya\n17325550102,Ravi\n")
    await nudges.run(session, NOON + timedelta(minutes=5))
    sent = sorted(to for kind, body, to in rec.sent if kind == "template" and body == "sft_followup_1")
    assert len(sent) == 2, rec.sent[-5:]


async def test_one_pass_acts_on_at_most_max_acted_leads(admin, session, cfg, rec, clock,
                                                        monkeypatch):
    """Gallabox refuses past its request limit (429, 15 Dec 2026): a pass
    stops at MAX_ACTED and the rest go on the next one."""
    monkeypatch.setattr(nudges, "MAX_ACTED", 2)
    _upload(admin, "WhatsApp\n17325550101\n17325550102\n17325550103\n")
    assert await nudges.run(session, NOON + timedelta(minutes=5)) == 2
    assert await nudges.run(session, NOON + timedelta(minutes=10)) == 1


async def test_test_mode_only_messages_the_test_numbers(admin, session, rec, clock):
    await config.save(session, {"mode": "test", "test_numbers": "17325550101"}, "t@shero")
    page = admin.get(_upload(admin, "WhatsApp\n17325550101\n17325550199\n")
                     .headers["location"]).text
    assert "Test mode" in page
    await nudges.run(session, NOON + timedelta(minutes=5))
    assert [b for k, b, _ in rec.sent if k == "template"] == ["sft_followup_1"]


@pytest.mark.parametrize("text, said", [
    ("", "Choose a CSV file first"),
    ("Name,Email\nPriya,p@example.com\n", "needs a \"WhatsApp\""),
])
def test_a_file_without_numbers_is_refused(admin, cfg, text, said):
    if not text:
        answer = admin.post(URL, data={"country_code": "1"})
    else:
        answer = _upload(admin, text)
    assert said in admin.get(answer.headers["location"]).text.replace("&#34;", '"')


def test_numbers_are_read_with_their_country_code():
    assert uploads.whatsapp("+91 98400 12345", "1") == "919840012345"
    assert uploads.whatsapp("09840012345", "91") == "919840012345"
    assert uploads.whatsapp("0091 98400 12345", "1") == "919840012345"
    assert uploads.whatsapp("7325550102", "1") == "17325550102"
    assert uploads.whatsapp("12345", "1") is None
    assert uploads.whatsapp("+7325550102", "1") is None     # a + with no country code


async def test_a_lead_counts_on_the_day_it_came_in_not_the_upload_day(admin, session, cfg, rec,
                                                                      clock):
    # Gallabox's export, its times in India time: 21 Nov 12:36 AM in India is
    # still 20 Nov in New York, the day the reports count it.
    text = ("WhatsApp,Name,Date\n"
            "17325550101,Priya,2026-11-21 12:36 AM\n"
            "17325550102,Arun,2026-11-20\n"
            "17325550103,Asha,someday\n"
            "17325550104,Komal,2026-12-30 10:00 AM\n"
            "17325550105,Ravi,\n")
    page = admin.get(_upload(admin, text, zone="Asia/Kolkata").headers["location"]).text
    priya = await leads.get(session, "17325550101")
    assert leads.aware(priya.created_at) == datetime(2026, 11, 20, 19, 6, tzinfo=timezone.utc)
    assert priya.stage_times[c.NEW] == "2026-11-20T19:06:00+00:00"
    arun = await leads.get(session, "17325550102")
    assert leads.aware(arun.created_at).date() == date(2026, 11, 20)    # a date alone: that day
    # Unreadable or future: the upload day, and listed to check.
    for number in ("17325550103", "17325550104", "17325550105"):
        assert leads.aware((await leads.get(session, number)).created_at) >= NOON
    assert "2 to check" in page and "not read" in page and "in the future" in page


def test_lead_times_in_new_york_and_with_their_own_zone():
    from app.sft.imports import lead_time
    ny = "America/New_York"
    assert lead_time("2026-11-20 08:00 PM", ny) == datetime(2026, 11, 21, 1, 0, tzinfo=timezone.utc)
    assert lead_time("20/11/2026 20:00", ny) == datetime(2026, 11, 21, 1, 0, tzinfo=timezone.utc)
    assert lead_time("2026-11-20T10:00:00+05:30", ny) == datetime(2026, 11, 20, 4, 30,
                                                                  tzinfo=timezone.utc)
    assert lead_time("2026-11-20 08:00 pm", ny) is not None
    assert lead_time("yesterday", ny) is None and lead_time("", ny) is None
