"""The Customers page: Came in, Location and Paid columns, and the detail popup
(routes/customers.py details) with everything about one customer."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.db.models import Customer, InboundMessage, Order, OrderStage, PaymentStatus
from app.db.models.capi import CapiEvent
from app.db.models.nudge import NudgeSend
from app.services import locations
from tests.admin.test_dashboard_range import admin  # noqa: F401  (signed-in client)

NOW = datetime.now(timezone.utc)
CAME = NOW - timedelta(days=40)
REFERRAL = {"source_id": "120001", "source_type": "ad", "headline": "Missing South Indian Food?",
            "ctwa_clid": "clid-detail-1"}


@pytest.fixture
async def asha(session, outlet):
    """An ad lead from 40 days ago in Maryland: two paid orders (one part
    refunded), a test payment, a nudge, her ad click, and what Meta was told."""
    person = Customer(whatsapp_number="12405550101", name="Asha Rao", lead_source="Meta Ad",
                      ad_id="120001", postal_code="21076", created_at=CAME, last_seen_at=NOW,
                      referral_payload=dict(REFERRAL), lead_stage="Converted", is_converted=True,
                      stage_timestamps={"New Enquiry": CAME.isoformat(), "Converted": NOW.isoformat()})
    session.add(person)
    await session.flush()
    for n, (total, refund, session_id, intent) in enumerate((("40", "5", "cs_a1", "pi_a1"),
                                                             ("30", None, "cs_a2", "pi_a2"),
                                                             ("99", None, "mock_cs_a3", None))):
        session.add(Order(order_number=f"ASHA-{n}", customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=2, dish_total=Decimal(total), total=Decimal(total),
                          payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          stripe_session_id=session_id, stripe_payment_intent_id=intent,
                          refund_amount=Decimal(refund) if refund else None,
                          refunded_at=NOW if refund else None,
                          paid_at=NOW - timedelta(days=n), created_at=NOW - timedelta(days=n)))
    session.add(InboundMessage(provider_message_id="wamid.asha1", whatsapp_number=person.whatsapp_number,
                               created_at=CAME,
                               payload={"id": "wamid.asha1", "contact": {"name": "Asha"}, "whatsapp": {
                                   "from": person.whatsapp_number, "type": "text",
                                   "text": {"body": "Do you deliver to Ellicott City?"},
                                   "referral": dict(REFERRAL)}}))
    session.add(NudgeSend(customer_id=person.id, kind="stage", stage="New Enquiry", attempt=1,
                          template="smo_new_enquiry_1", status="sent", sent_at=CAME + timedelta(hours=2),
                          delivery_status="read"))
    session.add(CapiEvent(name="Purchase", event_id="purchase:ASHA-0", ctwa_clid="clid-detail-1",
                          event_time=NOW, sent_at=NOW))
    await session.flush()
    return person


def test_the_list_shows_when_they_came_in_where_they_are_and_what_they_paid(admin, asha):
    page = admin.get("/admin/customers").text
    row = page.split(f'data-customer-row="{asha.id}"', 1)[1].split("</tr>", 1)[0]
    came = row.split("data-came-in", 1)[1].split("</td>", 1)[0]
    assert "Meta Ad" in came and "Missing South Indian Food?" in came
    assert "Maryland" in row.split("data-location", 1)[1].split("</td>", 1)[0]
    paid = row.split("data-paid-total", 1)[1].split("</td>", 1)[0]
    assert "$65.00" in paid                 # 40 - 5 refunded + 30; the test payment is no payment
    assert f'data-open-customer="{asha.id}"' in row


def test_the_popup_has_everything_about_the_customer(admin, asha):
    res = admin.get(f"/admin/customers/{asha.id}/details")
    assert res.status_code == 200
    page = res.text
    assert "<html" not in page                                   # a fragment for the dialog
    assert 'id="customer-dialog-title"' in page and "Asha Rao" in page
    numbers = page.split("data-detail-numbers", 1)[1].split("role=\"tablist\"", 1)[0]
    assert "$65.00" in numbers and "$5.00 refunded" in numbers and ">2<" in re.sub(r"\s+", "", numbers)
    assert 'data-reorders="1"' in numbers and "paid after the first" in numbers   # 2 paid orders
    assert "Maryland" in page and "21076" in page
    assert "Missing South Indian Food?" in page and "120001" in page
    for kind in ("Clicked an ad and wrote", "Nudge sent: smo_new_enquiry_1", "Paid ASHA-0",
                 "Refunded ASHA-0", "Told Meta: Purchase",
                 "Stage: Converted", "Came in: Meta Ad"):
        assert kind in page, kind
    assert "Do you deliver to Ellicott City?" in page
    assert "Paid ASHA-2 (test payment)" in page                    # shown, and marked
    for tab in ("panel-overview", "panel-activity", "panel-orders", "panel-addresses"):
        assert f'id="{tab}"' in page
    # The row hides its buttons on narrower screens, so the popup carries them,
    # each behind the page's own confirm.
    actions = page.split("data-detail-actions", 1)[1]
    assert f'/admin/customers/{asha.id}/delete"' in actions
    assert 'data-confirm-title="Delete this customer?"' in actions


def test_a_missing_or_malformed_customer_is_a_404(admin):
    assert admin.get(f"/admin/customers/{uuid.uuid4()}/details").status_code == 404
    assert admin.get("/admin/customers/not-a-uuid/details").status_code == 404


@pytest.mark.parametrize("code, country, state", [
    ("21076", "1", "Maryland"), ("22209", "1", "Virginia"), ("07030", "1", "New Jersey"),
    ("20001", "1", "Washington DC"), ("600042", "91", "Tamil Nadu"), ("500060", "91", "Telangana"),
    ("403001", "91", "Goa"), ("605001", "91", "Puducherry"),
    ("248001", "91", None),                 # Uttarakhand or Uttar Pradesh: no guess
    ("2107", "1", None), ("", "1", None), ("600042", "1", None),
])
def test_state_from_zip_or_pin(code, country, state):
    assert locations.state_of(code, country) == state


def test_the_popup_edits_name_and_email(admin, asha):
    page = admin.get(f"/admin/customers/{asha.id}/details").text
    assert 'data-panel="edit"' in page and f"/admin/customers/{asha.id}/edit" in page
    assert 'value="Asha Rao"' in page

    res = admin.post(f"/admin/customers/{asha.id}/edit",
                     data={"name": "  Asha   Ramesh ", "email": "Asha@Example.COM"},
                     headers={"referer": "http://testserver/admin/customers?q=asha"},
                     follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"].endswith("/admin/customers?q=asha")
    assert asha.name == "Asha Ramesh" and asha.email == "asha@example.com"


def test_a_bad_email_changes_nothing_and_a_blank_box_clears(admin, asha):
    admin.post(f"/admin/customers/{asha.id}/edit", data={"name": "Asha Rao", "email": "not-an-email"})
    assert asha.email is None and asha.name == "Asha Rao"
    admin.post(f"/admin/customers/{asha.id}/edit", data={"name": "", "email": ""})
    assert asha.name is None


def test_editing_a_customer_that_is_gone_says_so(admin):
    res = admin.post(f"/admin/customers/{uuid.uuid4()}/edit", data={"name": "X"},
                     follow_redirects=False)
    assert res.status_code == 303


def test_smo_india_has_the_same_edit(admin):
    res = admin.post(f"/dst/admin/customers/{uuid.uuid4()}/edit", data={"name": "X"},
                     follow_redirects=False)
    assert res.status_code == 303 and "/dst/admin/customers" in res.headers["location"]


async def test_the_team_sets_the_stage_but_never_converted(admin, session):
    lead = Customer(whatsapp_number="12405550199", name="Ravi", lead_stage="New Enquiry",
                    stage_timestamps={"New Enquiry": CAME.isoformat()})
    session.add(lead)
    await session.flush()
    page = admin.get(f"/admin/customers/{lead.id}/details").text
    assert 'name="lead_stage"' in page and '<option value="Converted"' not in page

    admin.post(f"/admin/customers/{lead.id}/edit",
               data={"name": "Ravi", "email": "", "lead_stage": "Payment Link Sent"})
    assert lead.lead_stage == "Payment Link Sent"
    assert "Payment Link Sent" in lead.stage_timestamps          # stamped: funnel + nudges see it
    admin.post(f"/admin/customers/{lead.id}/edit",
               data={"name": "Ravi", "email": "", "lead_stage": "Converted"})
    assert lead.lead_stage == "Payment Link Sent" and not lead.is_converted


SELECT = 'name="lead_stage" data-edit-stage'


def test_a_paid_customer_stays_converted_and_her_new_order_step_can_be_set(admin, asha):
    """Owner, 16 Dec 2026: once paid, the stage stays Converted; what the team
    can set is the step of a new order."""
    page = admin.get(f"/admin/customers/{asha.id}/details").text
    assert "Converted" in page.split("data-edit-stage-fixed", 1)[1].split("</p>", 1)[0]
    edit = page.split(SELECT, 1)[1].split("</select>", 1)[0]
    assert '<option value="Converted" selected>No new order</option>' in edit
    # Saving the form as it is changes nothing.
    admin.post(f"/admin/customers/{asha.id}/edit", data={"name": "Asha Rao", "lead_stage": "Converted"})
    assert asha.lead_stage == "Converted"

    admin.post(f"/admin/customers/{asha.id}/edit", data={"name": "Asha Rao", "lead_stage": "Cart Created"})
    assert asha.lead_stage == "Cart Created" and asha.is_converted      # her new order's step
    page = admin.get(f"/admin/customers/{asha.id}/details").text
    assert "Converted" in page.split("data-edit-stage-fixed", 1)[1].split("</p>", 1)[0]
    assert '<option value="Converted"' not in page.split(SELECT, 1)[1].split("</select>", 1)[0]
    admin.post(f"/admin/customers/{asha.id}/edit", data={"name": "Asha Rao", "lead_stage": "Converted"})
    assert asha.lead_stage == "Cart Created"                            # only a payment makes it


async def test_stage_and_paid_status_read_the_same_on_the_list_and_the_popup(admin, session, asha,
                                                                             outlet):
    """Paid customers back on a new order (Shubha, AZ: 16 Dec 2026) read
    Converted on the list, the popup, the CSV and the API, with their new
    order's step underneath; a customer who never paid shows the step itself."""
    asha.lead_stage = "Cart Created"
    once = Customer(whatsapp_number="12405550188", name="Shubha", lead_stage="Cart Created",
                    is_converted=True)
    never = Customer(whatsapp_number="12405550177", name="Neha", lead_stage="Cart Created")
    session.add_all([once, never])
    await session.flush()
    session.add(Order(order_number="ONCE-1", customer_id=once.id, outlet_id=outlet.id,
                      items=[], item_count=1, dish_total=Decimal("31.14"), total=Decimal("31.14"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      stripe_session_id="cs_once", stripe_payment_intent_id="pi_once",
                      paid_at=NOW, created_at=NOW))
    await session.flush()

    page = admin.get("/admin/customers").text
    def stage_cell(c):
        return page.split(f'data-customer-row="{c.id}"', 1)[1].split("data-customer-stage", 1)[1] \
                   .split("</div>", 1)[0]
    for person, label in ((asha, "Repeat customer · 2 orders"), (once, None), (never, None)):
        cell = stage_cell(person)
        popup = admin.get(f"/admin/customers/{person.id}/details").text
        header = popup.split("customer-dialog-title", 1)[1].split("</header>", 1)[0]
        for shown in (cell, header):
            if person is never:
                assert "Cart Created" in shown and "Converted" not in shown
                assert "New order" not in shown and "customer ·" not in shown
                continue
            assert ">Converted</span>" in shown and "New order: Cart Created" in shown
            if label:
                assert label in shown

    # The CSV and the Stage filter say the same.
    from app.services import customer_export
    text, _ = await customer_export.csv_text(session, timezone="America/New_York")
    import csv
    import io
    rows = {r["WhatsApp number"]: r for r in csv.DictReader(io.StringIO(text.lstrip("﻿")))}
    # Read by column name: repeat-buying columns now follow "New order step".
    assert rows["+12405550188"]["Stage"] == "Converted"
    assert rows["+12405550188"]["New order step"] == "Cart Created"
    assert rows["+12405550177"]["Stage"] == "Cart Created"
    sitting = admin.get("/admin/customers?stage=Converted&at=now").text
    assert "Shubha" in sitting and "Neha" not in sitting
    assert "Shubha" not in admin.get("/admin/customers?stage=Cart+Created&at=now").text


def test_customers_show_a_dates_bar_like_sft_leads(admin, asha):
    page = admin.get("/admin/customers?q=asha&stage=Converted").text
    bar = page.split("data-customers-dates", 1)[1].split("</form>", 1)[0]
    assert 'name="range" value="7"' in bar and 'name="from"' in bar and "data-customers-date-by" in bar
    assert 'name="q" value="asha"' in bar                         # keeps the search
    assert "r.value = 'all';" in bar                              # the basis switch keeps the range
    assert "Asha Rao" not in admin.get("/admin/customers?range=custom&from=2000-01-01&to=2000-01-02").text
