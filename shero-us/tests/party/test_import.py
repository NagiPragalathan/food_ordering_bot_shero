"""Party leads uploaded from a CSV on the Orders tab (app/party/imports.py):
added once at "Party link sent", then the event-details template and the
reminders, as any quiet lead."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.db.models import PartyOrder
from app.party import config, imports, nudges, orders
from app.party import content as c
from tests.party.conftest import NUMBER, approve
from tests.party.test_nudge_templates import NOON, RNR_1, RNR_2

URL = "/dst/admin/party/import"
CSV = ("Customer name,WhatsApp number,Email,Event type,Event date,Guest count,PIN code\n"
       "Priya Raman,+91 98765 00001,priya@example.com,Birthday,24/12/2026,40,600001\n"
       "Arun,9876500002,,,someday,lots,\n"
       "No number,,x@example.com,,,,\n"
       "Again,919876500002,,,,,\n")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(orders, "now", lambda: NOON)


def _upload(client, text: str):
    return client.post(URL, data={"country_code": "91"},
                       files={"file": ("party-leads.csv", text.encode(), "text/csv")})


async def _lead(session, number: str) -> PartyOrder | None:
    return (await session.execute(select(PartyOrder).where(
        PartyOrder.whatsapp_number == number))).scalars().first()


async def test_uploaded_leads_are_added_once_and_reported(session, cfg, rec, client):
    done = _upload(client, "﻿" + CSV)                       # Excel's BOM
    assert done.status_code == 303
    page = client.get(done.headers["location"]).text
    assert "2 party leads added" in page and "line 4" in page
    assert "the same number as line 3" in page

    priya = await _lead(session, NUMBER)
    arun = await _lead(session, "919876500002")                  # 10 digits: 91 added
    assert (priya.customer_name, priya.email, priya.event_type) == ("Priya Raman", "priya@example.com", "Birthday")
    assert (priya.event_date, priya.guest_count, priya.postal_code) == (date(2026, 12, 24), 40, "600001")
    assert arun.event_date is None and arun.guest_count is None   # left for the page to ask
    assert priya.source == "Upload" and priya.stage == c.LINK_SENT and priya.number.startswith("PO-")

    # Uploaded again: nobody is added twice or changed.
    priya.customer_name = "Priya R."
    _upload(client, CSV)
    assert (await _lead(session, NUMBER)).customer_name == "Priya R."
    assert len((await session.execute(select(PartyOrder))).scalars().all()) == 2


async def test_the_event_details_template_goes_with_the_next_run_then_the_reminder(
        session, cfg, rec, client, templates_on_the_number):
    approve(templates_on_the_number, "dst_rnr_1", RNR_1)
    approve(templates_on_the_number, "dst_rnr_2", RNR_2)
    await config.save(session, {**cfg.model_dump(), "nudges_on": True}, "t@shero")
    page = client.get(_upload(client, f"WhatsApp,Name\n{NUMBER},Priya\n919876500099,Ravi\n")
                      .headers["location"]).text
    assert "event-details template within a few minutes" in page and "Test mode" in page

    assert await nudges.run(session, at=NOON + timedelta(minutes=5)) == 1
    assert rec.last() == ("template", "dst_rnr_1", ("Priya",))
    assert [to for *_, to in rec.sent] == [NUMBER]             # test mode: the test number only
    assert await nudges.run(session, at=NOON + timedelta(minutes=10)) == 0
    assert await nudges.run(session, at=NOON + timedelta(hours=23, minutes=5)) == 1
    assert rec.last() == ("template", "dst_rnr_2", ("Priya",))


async def test_without_a_template_the_page_says_nothing_is_sent(session, cfg, rec, client):
    await config.save(session, {**cfg.model_dump(), "nudges_on": True,
                                "nudge_templates": {**cfg.nudge_templates, "details": []}}, "t@shero")
    assert "Nothing is sent yet" in client.get("/dst/admin/party?tab=orders").text
    page = client.get(_upload(client, f"WhatsApp\n{NUMBER}\n").headers["location"]).text
    assert "No template is chosen for event-details reminder 1" in page


@pytest.mark.parametrize("text, said", [
    ("", "Choose a CSV file first"),
    ("Name,Email\nPriya,p@example.com\n", "needs a \"WhatsApp number\""),
])
def test_a_file_without_numbers_is_refused(cfg, client, text, said):
    answer = client.post(URL, data={"country_code": "91"}) if not text else _upload(client, text)
    assert said in client.get(answer.headers["location"]).text.replace("&#34;", '"')


def test_dates_are_read_as_india_writes_them():
    assert imports._date("24/12/2026") == imports._date("2026-12-24") == date(2026, 12, 24)
    assert imports._date("12/24/2026") is None


def test_a_guest_count_is_the_first_number_in_the_cell():
    assert imports._guests("50-60") == 50          # was read as 5060 guests
    assert imports._guests("120.0") == 120 and imports._guests("1,200") == 1200
    assert imports._guests("about 80 pax") == 80
    assert imports._guests("") is None and imports._guests("many") is None


def test_excel_shortened_numbers_and_broken_files_are_reported(cfg, client):
    page = client.get(_upload(client, "WhatsApp,Name\n9.8765E+11,Priya\n").headers["location"]).text
    assert "Excel shortened the number" in page and "0 party leads added" in page
    broken = "WhatsApp,Name\n" + "9876500001,\"" + "x" * 140000 + "\n"
    page = client.get(_upload(client, broken).headers["location"]).text
    assert "could not be read as CSV" in page
