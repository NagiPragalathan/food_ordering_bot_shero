"""The dashboard's Cuisine chosen card: customers by the cuisine they last
picked, with how many of them paid, inside the dashboard's date range."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.db.models import Cuisine, Customer, Order, OrderStage, PaymentStatus

from tests.admin.test_marketing_cards import client

NOW = datetime.now(timezone.utc)


def rows(html: str) -> dict[str, tuple[str, int, int]]:
    card = html.split("data-cuisines-chosen", 1)[1].split("data-cuisines-chosen-end", 1)[0]
    found = re.findall(
        r'data-cuisine-row="([^"]*)">.*?<span class="truncate[^"]*">([^<]+)</span>'
        r'.*?(\d+) <span class="text-stone-400">· (\d+) paid', card, re.S)
    return {slug: (name, int(n), int(p)) for slug, name, n, p in found}


async def seed(session, outlet):
    session.add_all([Cuisine(name="Chettinad", slug="chettinad", position=1),
                     Cuisine(name="Kerala", slug="kerala", position=2)])
    people = [("chettinad", True, NOW), ("chettinad", False, NOW), ("kerala", False, NOW),
              (None, False, NOW), ("kerala", True, NOW - timedelta(days=90))]
    for n, (slug, paid, joined) in enumerate(people):
        person = Customer(whatsapp_number=f"1732556{n}000", name=f"Cuisine {n}",
                          cuisine_preference=slug, created_at=joined)
        session.add(person)
        await session.flush()
        if paid:
            session.add(Order(order_number=f"CUI-{n}", customer_id=person.id, outlet_id=outlet.id,
                              items=[], item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                              payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                              paid_at=NOW, created_at=NOW))
    await session.flush()


async def test_customers_counted_by_cuisine_with_paid(session, outlet):
    await seed(session, outlet)
    got = rows(client(session, "executive").get("/admin/").text)
    assert got["chettinad"] == ("Chettinad", 2, 1)
    assert got["kerala"] == ("Kerala", 2, 1)
    assert got[""] == ("Not chosen yet", 1, 0)


async def test_range_counts_only_customers_who_came_in_then(session, outlet):
    await seed(session, outlet)
    got = rows(client(session, "executive").get("/admin/?range=30").text)
    assert got["kerala"] == ("Kerala", 1, 0)      # the 90-day-old Kerala payer is outside
    assert got["chettinad"] == ("Chettinad", 2, 1)
    # Most chosen first.
    page = client(session, "executive").get("/admin/?range=30").text
    assert page.index('data-cuisine-row="chettinad"') < page.index('data-cuisine-row="kerala"')
