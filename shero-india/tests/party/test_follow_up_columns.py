"""The next follow-up and the reminders sent, in the party orders CSV and in
what DST India's CRM is told (crm.snapshot), with the customised quote's
details there too. The CRM is never called."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone

from app.party import crm, nudges, orders, reports
from app.party import content as c
from tests.party.conftest import to_link

PAGE = "/dst/admin/party"


def _row(client, number: str) -> dict:
    rows = list(csv.DictReader(io.StringIO(client.get(f"{PAGE}/export.csv").text)))
    return next(row for row in rows if row["Party Order ID"] == number)


async def test_the_csv_says_the_next_reminder_when_there_is_no_later_date(
        session, cfg, rec, client):
    order = await to_link(session, cfg)
    expected = nudges.next_nudge(order, cfg)
    assert expected.startswith("Reminder 1 at")
    row = _row(client, order.number)
    assert row["Next follow-up"] == expected and row["Follow-ups sent"] == "0"

    # Reminders at two stages; the marks (escalated, feedback) are not reminders.
    order.nudges_sent = {order.stage: 1, c.CART: 2, f"{order.stage}:escalated": 1,
                         "feedback:waiting": 1}
    await session.flush()
    row = _row(client, order.number)
    assert row["Follow-ups sent"] == "3"
    assert row["Next follow-up"] == nudges.next_nudge(order, cfg)

    # They asked for Later: the day they chose.
    order.followup_at = datetime(2027, 1, 5, 5, 0, tzinfo=timezone.utc)
    await session.flush()
    assert _row(client, order.number)["Next follow-up"] == "05 Jan, 10:30 AM"


async def test_a_paid_order_has_no_next_follow_up(session, cfg, rec, client):
    order = await to_link(session, cfg)
    order.paid_at = datetime.now(timezone.utc)
    await session.flush()
    assert _row(client, order.number)["Next follow-up"] == ""
    assert reports.next_follow_up(order, cfg) == ""


async def test_the_crm_is_told_the_next_follow_up_reminders_and_customisation(
        session, cfg, rec):
    order = await to_link(session, cfg)
    order.nudges_sent = {order.stage: 1, "feedback:waiting": 1}
    order.customisation = True
    order.custom_request = {"items": [{"name": "Masala Dosa", "quantity": 50,
                                       "size": "Large Tray"}],
                            "note": "less spicy", "diet": ["veg"]}
    await session.flush()

    party = crm.snapshot(order, cfg)["party_order"]
    assert party["next_follow_up"] == nudges.next_nudge(order, cfg) != ""
    assert party["next_follow_up"].startswith("Reminder 2 at")
    assert party["reminders_sent"] == 1
    assert party["customisation_details"] == "Masala Dosa (Large Tray) x 50; Diet: Veg; less spicy"
    # The keys the CRM already reads are all still there, as they were.
    for key in ("number", "stage", "pipeline", "lead_stage", "response", "retarget", "event",
                "where", "items", "special_instructions", "customisation", "money", "payment",
                "team", "fulfilment", "feedback"):
        assert key in party, key
    assert party["customisation"] is True

    # Later: the date they chose; with no settings to read, no follow-up.
    order.followup_at = orders.now() + timedelta(days=2)
    assert crm.snapshot(order, cfg)["party_order"]["next_follow_up"] == \
        reports.next_follow_up(order, cfg)
    assert crm.snapshot(order)["party_order"]["next_follow_up"] is None


async def test_an_order_with_nothing_custom_tells_the_crm_none(session, cfg, rec):
    order = await to_link(session, cfg)
    party = crm.snapshot(order, cfg)["party_order"]
    assert party["customisation_details"] is None and party["reminders_sent"] == 0
    # The snapshot is the same twice: an unchanged order is not sent again.
    assert crm.fingerprint(crm.snapshot(order, cfg)) == crm.fingerprint(crm.snapshot(order, cfg))
