"""Customers uploaded from a CSV on the Customers page (services/customer_import.py),
for SMO US and SMO India: added once at New Enquiry, then the New Enquiry
template and the nudges, as for anyone else."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.db.models import AdminUser, Customer, LeadStage
from app.db.session import get_session
from app.services import customer_import
from app.services.nudges import config, runner
from tests.services.test_nudges import NOW, phone, switch_on  # noqa: F401 - fixture

NEW = LeadStage.NEW_ENQUIRY.value
CSV = ("Name,WhatsApp,Email,Address,ZIP,Source\n"
       "Priya Raman,+1 (732) 555-0101,priya@example.com,12 Elm St,08817,Facebook\n"
       "Arun,7325550102,,,,\n"
       "No number,,x@example.com,,,\n"
       "Again,17325550102,,,,\n")


@pytest.fixture
def admin(session, monkeypatch):
    monkeypatch.setattr(customer_import, "_now", lambda: NOW)
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


def _upload(admin, text: str, base: str = "/admin", country_code: str = "1"):
    return admin.post(f"{base}/customers/import", data={"country_code": country_code},
                      files={"file": ("leads.csv", text.encode(), "text/csv")})


async def _customer(session, number: str) -> Customer | None:
    return (await session.execute(select(Customer).where(
        Customer.whatsapp_number == number))).scalar_one_or_none()


# The WhatsApp blast report's own columns (15 Dec: SFT's copy went in nameless).
BLAST = ("Name in sheet,Greeted as,WhatsApp number,Country,Gallabox,Error,Replied,Reply\n"
         "Meena Krishnan,Meena,+17325550111,US/Canada (+1),Accepted,,,\n"
         ",Ravi,+17325550112,US/Canada (+1),Accepted,,,\n")


async def test_a_blast_report_keeps_its_names(admin, session):
    _upload(admin, BLAST)
    assert (await _customer(session, "17325550111")).name == "Meena Krishnan"
    assert (await _customer(session, "17325550112")).name == "Ravi"      # greeted as


async def test_a_file_without_names_says_so_and_a_later_one_fills_them_in(admin, session):
    page = admin.get(_upload(admin, "WhatsApp number\n+17325550111\n+17325550112\n")
                     .headers["location"]).text
    assert "2 customers added" in page and "no name found" in page
    named = await _customer(session, "17325550112")
    named.name = "Ravi K."                          # named by the team meanwhile
    await session.commit()

    page = admin.get(_upload(admin, BLAST).headers["location"]).text
    assert "1 of them had no name: name filled in" in page
    assert (await _customer(session, "17325550111")).name == "Meena Krishnan"
    assert (await _customer(session, "17325550112")).name == "Ravi K."   # kept


@pytest.mark.parametrize("base", ["/admin", "/dst/admin"])
async def test_uploaded_customers_are_added_once_and_reported(admin, session, base):
    done = _upload(admin, "﻿" + CSV, base)                  # Excel's BOM
    assert done.status_code == 303
    assert done.headers["location"].endswith(f"{base}/customers")
    page = admin.get(done.headers["location"]).text
    assert "2 customers added" in page and "line 4" in page and "the same number as line 3" in page

    priya = await _customer(session, "17325550101")
    arun = await _customer(session, "17325550102")             # 10 digits: country code added
    assert (priya.name, priya.email, priya.postal_code) == ("Priya Raman", "priya@example.com", "08817")
    assert priya.lead_source == "Upload: Facebook" and arun.lead_source == "Upload"
    assert priya.lead_stage == NEW and arun.lead_stage == NEW

    # Uploaded again: nobody is added twice or changed.
    priya.name = "Priya R."
    _upload(admin, CSV, base)
    assert (await _customer(session, "17325550101")).name == "Priya R."
    assert len((await session.execute(select(Customer))).scalars().all()) == 2


def test_the_page_offers_the_upload_with_each_business_country_code(admin):
    us = admin.get("/admin/customers").text
    dst = admin.get("/dst/admin/customers").text
    assert "data-customer-import" in us and 'name="country_code" value="1"' in us
    assert 'name="country_code" value="91"' in dst and "PIN code" in dst
    assert "New Enquiry nudge is off" in us                     # nothing is sent until it is on


async def test_the_new_enquiry_template_goes_with_the_next_run_then_the_nudges(
        admin, session, phone):
    await switch_on(session)
    data = (await config.load(session)).model_dump()
    for rule in data["rules"]:
        if rule["stage"] == NEW:
            rule.update(active=True, message="shero_nudge_cart", wait_hours=6, no_response_hours=24)
    await config.save(session, data, "test")

    page = admin.get(_upload(admin, "WhatsApp,Name\n7325550101,Priya\n").headers["location"]).text
    assert "New Enquiry message within about 5 minutes" in page
    priya = await _customer(session, "17325550101")
    assert priya.stage_timestamps[NEW] == (NOW - timedelta(hours=6)).isoformat()

    await runner.run(session, NOW + timedelta(minutes=5))
    assert phone.nudges() == ["shero_nudge_cart"]
    await runner.run(session, NOW + timedelta(minutes=10))
    assert phone.nudges() == ["shero_nudge_cart"]               # once
    await runner.run(session, NOW + timedelta(hours=25))       # no answer: No response
    await runner.run(session, NOW + timedelta(hours=49, minutes=5))   # its first message
    assert phone.nudges() == ["shero_nudge_cart", "shero_nudge_back"]


async def test_with_the_rule_off_they_are_added_and_nothing_is_sent(admin, session, phone):
    page = admin.get(_upload(admin, "WhatsApp\n7325550101\n").headers["location"]).text
    assert "nothing is sent yet" in page
    await runner.run(session, NOW + timedelta(minutes=5))
    assert phone.nudges() == []
    assert (await _customer(session, "17325550101")).lead_stage == NEW


@pytest.mark.parametrize("text, said", [
    ("", "Choose a CSV file first"),
    ("Name,Email\nPriya,p@example.com\n", "needs a \"WhatsApp\""),
])
def test_a_file_without_numbers_is_refused(admin, text, said):
    answer = (admin.post("/admin/customers/import", data={"country_code": "1"}) if not text
              else _upload(admin, text))
    assert said in admin.get(answer.headers["location"]).text.replace("&#34;", '"')


def test_india_numbers_take_91():
    with tenants.use(tenants.DST):
        assert customer_import.default_country_code() == "91"
    assert customer_import.default_country_code() == "1"
