"""Repeat orders on the admin (SMO US and SMO India): the Customers and Orders
lists each carry a Repeat orders column, with a filter for the customers who
came back. A repeat order is a paid order after the customer's first paid one.

And a customer who has not typed a name is shown by their WhatsApp name (kept
apart in `whatsapp_profile_name`), marked as such: the list no longer reads
"No name yet" for somebody the business can already name."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.db.models import Customer, Order, OrderStage, PaymentStatus
from app.services import customer_admin
from tests.admin.test_dashboard_range import admin  # noqa: F401  (signed-in client)

NOW = datetime.now(timezone.utc)


def _order(number: str, person: Customer, outlet, *, minutes_ago: int, paid: bool = True) -> Order:
    when = NOW - timedelta(minutes=minutes_ago)
    return Order(order_number=number, customer_id=person.id, outlet_id=outlet.id,
                 items=[], item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                 payment_status=PaymentStatus.PAID if paid else PaymentStatus.LINK_SENT,
                 stage=OrderStage.DELIVERED if paid else OrderStage.PENDING_PAYMENT,
                 paid_at=when if paid else None, created_at=when)


@pytest.fixture
async def people(session, outlet):
    """Rekha paid three times (and left one cart), Sam once; Tia has only a
    WhatsApp name and no order."""
    rekha = Customer(whatsapp_number="17325557001", name="Rekha Iyer")
    sam = Customer(whatsapp_number="17325557002", name="Sam Cole")
    tia = Customer(whatsapp_number="17325557003", whatsapp_profile_name="Tia Fernandes")
    session.add_all([rekha, sam, tia])
    await session.flush()
    session.add_all([
        _order("RPT-R1", rekha, outlet, minutes_ago=300),
        _order("RPT-R2", rekha, outlet, minutes_ago=200),
        _order("RPT-RX", rekha, outlet, minutes_ago=150, paid=False),
        _order("RPT-R3", rekha, outlet, minutes_ago=100),
        _order("RPT-S1", sam, outlet, minutes_ago=50),
    ])
    await session.flush()
    return rekha, sam, tia


def _row(page: str, marker: str) -> str:
    """The table row holding `marker`."""
    start = page.rindex("<tr", 0, page.index(marker))
    return page[start:page.index("</tr>", start)]


async def test_a_customers_repeat_orders_are_the_paid_ones_after_the_first(session, people):
    rekha, sam, tia = people
    rows = {r.customer.whatsapp_number: r for r in await customer_admin.list_customers(session)}
    assert rows[rekha.whatsapp_number].repeat_orders == 2
    assert rows[sam.whatsapp_number].repeat_orders == 0
    assert rows[tia.whatsapp_number].repeat_orders == 0


async def test_the_customers_list_filters_and_sorts_by_repeat_orders(session, people):
    rekha, sam, tia = people
    numbers = lambda rows: [r.customer.whatsapp_number for r in rows]  # noqa: E731
    repeat = await customer_admin.list_customers(session, activity="repeat")
    assert rekha.whatsapp_number in numbers(repeat)
    assert sam.whatsapp_number not in numbers(repeat) and tia.whatsapp_number not in numbers(repeat)
    assert await customer_admin.count_customers(session, activity="repeat") == len(repeat)
    by_orders = numbers(await customer_admin.list_customers(session, sort="orders"))
    assert by_orders.index(rekha.whatsapp_number) < by_orders.index(sam.whatsapp_number) \
        < by_orders.index(tia.whatsapp_number)


def test_the_customers_page_has_a_repeat_orders_column(admin, people):  # noqa: F811
    page = admin.get("/admin/customers").text
    assert ">Repeat orders</th>" in page and "data-repeat-customers" in page
    assert 'data-repeat="2"' in _row(page, "17325557001")
    assert 'data-repeat="0"' in _row(page, "17325557002")
    only = admin.get("/admin/customers?activity=repeat").text
    assert "17325557001" in only and "17325557002" not in only


def test_the_orders_page_says_which_orders_are_repeat_orders(admin, people):  # noqa: F811
    page = admin.get("/admin/orders").text
    assert "data-repeat-filter" in page
    assert 'data-repeat="0"' in _row(page, "RPT-R1") and "First order" in _row(page, "RPT-R1")
    assert 'data-repeat="1"' in _row(page, "RPT-R2") and "2nd order" in _row(page, "RPT-R2")
    assert 'data-repeat="2"' in _row(page, "RPT-R3") and "3rd order" in _row(page, "RPT-R3")
    assert 'data-repeat="0"' in _row(page, "RPT-S1")
    # A cart that was never paid is not an order of either kind.
    assert "data-repeat=" not in _row(page, "RPT-RX")

    only = admin.get("/admin/orders?repeat=1").text
    assert "RPT-R2" in only and "RPT-R3" in only
    for other in ("RPT-R1", "RPT-RX", "RPT-S1"):
        assert other not in only
    # The filter stays on the stage chips and the pager's links.
    assert "repeat=1" in only.split("<table", 1)[0]


async def test_a_customer_without_a_typed_name_shows_their_whatsapp_name(session, people):
    rekha, _, tia = people
    assert tia.shown_name == "Tia Fernandes" and tia.name_from_whatsapp
    assert rekha.shown_name == "Rekha Iyer" and not rekha.name_from_whatsapp
    nobody = Customer(whatsapp_number="17325557009", name="  ", whatsapp_profile_name=" ")
    assert nobody.shown_name is None and not nobody.name_from_whatsapp
    # What they typed stays untouched: the bot still asks for it.
    assert tia.name is None
    found = await customer_admin.list_customers(session, "fernandes")
    assert [r.customer.whatsapp_number for r in found] == [tia.whatsapp_number]


def test_the_lists_show_the_whatsapp_name_and_mark_it(admin, people, session, outlet):  # noqa: F811
    row = _row(admin.get("/admin/customers").text, "17325557003")
    assert "Tia Fernandes" in row and "No name yet" not in row and "data-whatsapp-name" in row
    assert "data-whatsapp-name" not in _row(admin.get("/admin/customers").text, "17325557001")
