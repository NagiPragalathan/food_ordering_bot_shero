"""Nudges > Sent messages: every send in a date range, for everyone or only
the customers uploaded from a CSV, with counts and a CSV of the same rows
(asked for 15 Dec 2026, so the client can see that the uploaded leads were
messaged)."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db.models import Customer, LeadStage, NudgeSend
from tests.admin.test_nudges_admin import admin  # noqa: F401 - fixture

URL = "/admin/nudges?tab=sent"


async def _seed(session):
    now = datetime.now(timezone.utc)
    up_read = Customer(whatsapp_number="17325550201", name="Meena Krishnan", lead_source="Upload",
                       lead_stage=LeadStage.NEW_ENQUIRY)
    up_failed = Customer(whatsapp_number="17325550202", name="Ravi Iyer",
                         lead_source="Upload: Facebook", lead_stage=LeadStage.NEW_ENQUIRY)
    up_waiting = Customer(whatsapp_number="17325550203", name="Not Yet", lead_source="Upload",
                          lead_stage=LeadStage.NEW_ENQUIRY)
    ad = Customer(whatsapp_number="17325550204", name="From An Ad", lead_source="Meta Ad",
                  lead_stage=LeadStage.CART_CREATED)
    old = Customer(whatsapp_number="17325550205", name="Long Ago", lead_source="Upload",
                   lead_stage=LeadStage.NEW_ENQUIRY)
    session.add_all([up_read, up_failed, up_waiting, ad, old])
    await session.flush()
    session.add_all([
        NudgeSend(customer_id=up_read.id, kind="stage", stage="New Enquiry", attempt=1,
                  template="smo_new_enquiry", status="sent", sent_at=now, delivery_status="read",
                  reply="Order Food"),
        NudgeSend(customer_id=up_failed.id, kind="stage", stage="New Enquiry", attempt=1,
                  template="smo_new_enquiry", status="failed", sent_at=now - timedelta(minutes=5),
                  error="Number is not on WhatsApp"),
        NudgeSend(customer_id=ad.id, kind="stage", stage="Cart Created", attempt=1,
                  template="smo_cart", status="sent", sent_at=now - timedelta(minutes=9),
                  delivery_status="delivered"),
        NudgeSend(customer_id=old.id, kind="stage", stage="New Enquiry", attempt=1,
                  template="smo_new_enquiry", status="sent", sent_at=now - timedelta(days=40)),
    ])
    await session.flush()


async def test_everyone_sent_in_the_last_7_days(admin, session):
    await _seed(session)
    page = admin.get(URL)
    assert page.status_code == 200
    text = page.text
    for word in ("Meena Krishnan", "Ravi Iyer", "From An Ad", "Number is not on WhatsApp",
                 "Read", "Failed", "Delivered", "Order Food"):
        assert word in text, word
    assert "Long Ago" not in text                     # 40 days ago: outside the 7 days
    assert "Leads uploaded from a CSV" in text


async def test_only_the_uploaded_leads(admin, session):
    await _seed(session)
    text = admin.get(URL + "&who=uploaded").text
    rows = text.split("Messages sent")[1]
    assert "Meena Krishnan" in rows and "Ravi Iyer" in rows
    assert "From An Ad" not in rows
    assert "Uploaded" in rows


async def test_the_status_filter(admin, session):
    await _seed(session)
    rows = admin.get(URL + "&who=uploaded&status=failed").text.split("Messages sent")[1]
    assert "Ravi Iyer" in rows and "Meena Krishnan" not in rows
    rows = admin.get(URL + "&status=delivered").text.split("Messages sent")[1]
    # Read counts as delivered too.
    assert "Meena Krishnan" in rows and "From An Ad" in rows and "Ravi Iyer" not in rows


async def test_dates_can_read_when_the_lead_came_in(admin, session):
    """Owner, 16 Dec 2026: every dated page offers Lead came in. Long Ago's
    message went 40 days ago, but he came in yesterday: by lead he is in."""
    await _seed(session)
    long_ago = (await session.execute(select(Customer).where(
        Customer.whatsapp_number == "17325550205"))).scalar_one()
    long_ago.created_at = datetime.now(timezone.utc) - timedelta(days=1)
    for c in (await session.execute(select(Customer).where(
            Customer.whatsapp_number != "17325550205"))).scalars():
        c.created_at = datetime.now(timezone.utc) - timedelta(days=60)
    await session.flush()
    rows = admin.get(URL + "&by=lead").text.split("Messages sent", 1)[1]
    assert "Long Ago" in rows and "Meena Krishnan" not in rows
    assert 'aria-current="true" data-sent-by="lead"' in admin.get(URL + "&by=lead").text
    report = admin.get("/admin/nudges?tab=report&range=7&by=lead").text
    assert "Dates by" in report
    csv = admin.get("/admin/nudges/sent.csv?range=7&by=lead").text
    assert "Long Ago" in csv and "Meena Krishnan" not in csv


async def test_upload_progress_counts(admin, session):
    await _seed(session)
    from app.services.nudges import sent_log
    assert await sent_log.uploaded_progress(session) == {"uploaded": 4, "messaged": 3, "waiting": 1,
                                                         "sft": 0}


async def test_an_uploaded_sft_lead_is_counted_apart(admin, session):
    """15 Dec 2026: 977 uploaded numbers were SFT leads, kept out of the food
    nudges and the Customers page by the shared-number rule, but counted here
    as 'not messaged'. Now counted apart, as the Customers page does."""
    from app.db.models import SftLead
    await _seed(session)
    session.add(Customer(whatsapp_number="17325550206", name="Course Lead", lead_source="Upload",
                         lead_stage=LeadStage.NEW_ENQUIRY))
    session.add(SftLead(whatsapp_number="17325550206", name="Course Lead", source="Upload",
                        stage="new", pay_token="sentlog01"))
    await session.flush()
    from app.services.nudges import sent_log
    assert await sent_log.uploaded_progress(session) == {"uploaded": 4, "messaged": 3, "waiting": 1,
                                                         "sft": 1}
    assert "Shero Food Training lead" in admin.get(URL).text


async def test_the_csv_has_every_row_of_the_filter(admin, session):
    await _seed(session)
    done = admin.get("/admin/nudges/sent.csv?who=uploaded&range=all")
    assert done.status_code == 200 and "text/csv" in done.headers["content-type"]
    body = done.text
    assert "Meena Krishnan" in body and "Ravi Iyer" in body and "Long Ago" in body
    assert "From An Ad" not in body
    assert "Number is not on WhatsApp" in body and "+17325550201" in body
