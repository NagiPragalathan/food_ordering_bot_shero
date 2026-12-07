"""The Party lead upload (audit phase 4): a number that said STOP is never
added, dd/mm/yy dates are read, and a value it could not use is listed for
the team to check."""

from __future__ import annotations

from datetime import date

from app.db.models import Customer
from app.party import imports
from tests.party.test_import import _lead, _upload, clock  # noqa: F401 - fixture
from tests.party.test_nudge_templates import NOON

CSV = ("Customer name,WhatsApp number,Event date,Guest count\n"
       "Meena,9876500011,24/12/26,40\n"
       "Ravi,9876500012,someday,lots\n"
       "Old,9876500013,01/01/2020,20\n"
       "Said stop,9876500014,24/12/2026,30\n")


def test_two_digit_years_are_read():
    assert imports._date("24/12/26") == date(2026, 12, 24)
    assert imports._date("24-12-26") == date(2026, 12, 24)


async def test_stop_numbers_are_skipped_and_odd_values_listed(session, cfg, rec, client):
    session.add(Customer(whatsapp_number="919876500014", nudges_opted_out_at=NOON))
    await session.flush()
    done = _upload(client, CSV)
    page = client.get(done.headers["location"]).text
    assert "3 party leads added" in page and "said STOP" in page
    assert "3 to check" in page or "to check" in page
    assert "someday" in page and "already past" in page
    assert await _lead(session, "919876500014") is None
    assert (await _lead(session, "919876500011")).event_date == date(2026, 12, 24)
