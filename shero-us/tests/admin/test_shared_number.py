"""SFT and the ordering bot share Shero US's WhatsApp number. Someone who is
an SFT lead and has never ordered food is SFT's: they are not counted as an
ordering customer on the Dashboard or the Customers page, and get no food nudges."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import Customer, Order, OrderStage, PaymentStatus, SftLead
from app.services import customer_admin
from app.services.customers import food_customer
from tests.admin.test_dashboard_range import admin, stat  # noqa: F401  (signed-in client)
from tests.services.test_nudges import phone  # noqa: F401  (records nudges)

SFT_ONLY = "15551110001"
BOTH = "15551110002"
FOOD = "15551110003"


@pytest.fixture
async def people(session, outlet):
    """An SFT lead the ordering bot also met (no order), an SFT lead who also
    ordered food, and a plain food customer."""
    for number in (SFT_ONLY, BOTH, FOOD):
        session.add(Customer(whatsapp_number=number, name=f"P{number[-1]}",
                             stage_timestamps={"New Enquiry": "2026-12-01T10:00:00+00:00"}))
    for number, token in ((SFT_ONLY, "shared01"), (BOTH, "shared02")):
        session.add(SftLead(whatsapp_number=number, name="Lead", source="WhatsApp", stage="new",
                            pay_token=token))
    await session.flush()
    both = await session.scalar(select(Customer).where(Customer.whatsapp_number == BOTH))
    session.add(Order(order_number="SHARED-1", customer_id=both.id, outlet_id=outlet.id, items=[],
                      item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED))
    await session.flush()


async def test_an_sft_lead_without_food_orders_is_not_an_ordering_customer(session, people):
    numbers = set((await session.execute(
        select(Customer.whatsapp_number).where(food_customer()))).scalars())
    assert SFT_ONLY not in numbers
    assert {BOTH, FOOD} <= numbers


async def test_the_customers_page_leaves_them_out_and_says_so(session, people):
    assert await customer_admin.count_customers(session) == 2
    stats = await customer_admin.customer_stats(session, since=datetime(2000, 1, 1, tzinfo=timezone.utc))
    assert stats["total"] == 2 and stats["new"] == 2 and stats["sft_only"] == 1


def test_the_dashboard_counts_every_lead_and_names_the_sft_ones(admin, people):  # noqa: F811
    """Leads is everyone who messaged, as the team counts them (December 2026:
    the team's 388 against the Dashboard's 385). The SFT enquiry is named, and
    the food figures stay over the food leads."""
    page = admin.get("/admin/").text
    assert stat(page, "Leads") == "3"
    assert "2 food + 1 SFT who messaged this bot" in page
    assert "1 of 2 food lead(s) have paid" in page               # BOTH paid; SFT_ONLY left out


async def test_food_nudges_skip_sft_leads(session, customer, phone):  # noqa: F811
    from datetime import timedelta

    from app.services.nudges import runner
    from tests.services.test_nudges import CART, NOW, at_stage, switch_on

    await switch_on(session)
    at_stage(customer, CART, hours_ago=5)
    session.add(SftLead(whatsapp_number=customer.whatsapp_number, name="Asha", source="WhatsApp",
                        stage="new", pay_token="shared03"))
    await session.flush()
    for hours in (0, 1, 3):
        await runner.run(session, NOW + timedelta(hours=hours))
    assert phone.nudges() == []

    # The same customer, not an SFT lead, is nudged as before (the control).
    await session.delete(await session.scalar(select(SftLead)))
    await session.flush()
    for hours in (4, 5, 7):
        await runner.run(session, NOW + timedelta(hours=hours))
    assert phone.nudges() == ["shero_nudge_cart"]
