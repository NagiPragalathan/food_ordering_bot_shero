"""One pager for every list: numbered pages, a rows-per-page choice, and no
row out of reach (the Orders queue used to stop at the newest 40)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.admin.listing import Page
from app.db.models import Customer, Order, OrderStage, PaymentStatus
from tests.admin.test_dashboard_range import admin  # noqa: F401  (signed-in client)


def test_the_window_keeps_the_ends_and_the_pages_around_this_one():
    assert Page.of(1, 10, 30).window == [1, 2, 3]
    assert Page.of(1, 10, 200).window == [1, 2, 3, 4, None, 20]
    assert Page.of(10, 10, 200).window == [1, None, 9, 10, 11, None, 20]
    assert Page.of(20, 10, 200).window == [1, None, 17, 18, 19, 20]
    # A gap of one page shows the page, not dots.
    assert Page.of(4, 10, 200).window == [1, 2, 3, 4, 5, None, 20]
    assert Page.of(1, 10, 0).window == [1]


def test_rows_per_page_is_a_known_size_or_the_lists_own():
    assert Page.of(1, 40, 500).sizes == () and Page.of(1, 40, 500).per is None
    chosen = Page.of(2, 40, 500, per="100")
    assert chosen.size == 100 and chosen.per == 100 and chosen.pages == 5
    assert 40 in chosen.sizes and chosen.default == 40
    for bad in ("7", "abc", "", None, "100000"):
        page = Page.of(1, 40, 500, per=bad or "")
        assert page.size == 40 and page.per is None
    # A page past the end lands on the last one.
    assert Page.of(99, 40, 100, per="50").number == 2


@pytest.fixture
async def many_orders(session, outlet):
    person = Customer(whatsapp_number="17325559000", name="Pager")
    session.add(person)
    await session.flush()
    now = datetime.now(timezone.utc)
    for i in range(45):
        when = now - timedelta(minutes=i)
        session.add(Order(order_number=f"PAGE-{i:03d}", customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal("10"), total=Decimal("10"),
                          payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          paid_at=when, created_at=when))
    await session.flush()


def test_every_order_can_be_reached(admin, many_orders):  # noqa: F811
    first = admin.get("/admin/orders").text
    assert "PAGE-000" in first and "PAGE-039" in first and "PAGE-044" not in first
    pager = first.split("data-pager", 1)[1]
    assert "1-40</b> of <b" in pager and ">45</b>" in pager
    assert 'aria-current="page"' in pager and re.search(r'aria-label="Page 2"', pager)
    second = admin.get("/admin/orders?page=2").text
    assert "PAGE-044" in second and "PAGE-040" in second and "PAGE-039" not in second
    # A page past the end shows the last page, not an empty list.
    assert "PAGE-044" in admin.get("/admin/orders?page=9").text


def test_rows_per_page_shows_more_and_stays_on_the_page_links(admin, many_orders):  # noqa: F811
    page = admin.get("/admin/orders?per=25").text
    assert "PAGE-024" in page and "PAGE-025" not in page
    pager = page.split("data-pager", 1)[1].replace("&amp;", "&")
    assert "data-pager-sizes" in pager
    links = re.findall(r'href="([^"]*page=2[^"]*)"', pager)
    assert links and all("per=25" in link for link in links)
    # Changing the size starts again on page 1; the list's own size needs no ?per=.
    sizes = re.findall(r'href="([^"]*)"[^>]*>\s*(?:aria-current="true")?', pager.split("data-pager-sizes", 1)[1].split("</span>\n", 1)[0])
    assert all("page=" not in link for link in sizes)
    everything = admin.get("/admin/orders?per=100").text
    assert "PAGE-044" in everything and "PAGE-000" in everything
    assert "data-pager-pages" not in everything          # one page: no page numbers


def test_a_filter_keeps_its_place_in_the_pager_links(admin, many_orders):  # noqa: F811
    page = admin.get("/admin/orders?q=PAGE&per=25").text
    pager = page.split("data-pager", 1)[1].replace("&amp;", "&")
    assert all("q=PAGE" in link for link in re.findall(r'href="([^"]*page=\d+[^"]*)"', pager))


@pytest.mark.parametrize("path", ["/admin/orders", "/admin/deliveries", "/admin/loyalty",
                                  "/admin/customers"])
def test_the_lists_open_with_or_without_rows(admin, path):  # noqa: F811
    assert admin.get(path).status_code == 200
    assert admin.get(path + "?page=3&per=50").status_code == 200
