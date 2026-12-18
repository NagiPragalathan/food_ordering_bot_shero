"""The Dashboard's Menu section (services/menu_overview.py, _menu_overview.html):
live dishes per cuisine as bars, and each cuisine's most ordered dishes."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal

from app.core.config import settings
from app.db.models import Cuisine, Order, OrderStage, PaymentStatus
from app.services import menu_overview
from app.sft import periods
from app.templating import templates

DAY = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)


def _rng():
    return periods.resolve("custom", "2026-12-01", "2026-12-15", tz=settings.report_timezone)


def _line(rid, name, qty):
    return {"retailer_id": rid, "name": name, "quantity": qty, "unit_price": "10.00"}


async def _orders(session, customer, outlet):
    """Real paid orders in the dates, plus ones that must not count."""
    specs = [
        # (number, lines, paid, test-paid, marked test, paid at)
        ("MO-1", [_line("chettinad-sambar-drumstick-sambar", "Drumstick Sambar", 3),
                  _line("chettinad-rasam-tomato-rasam", "Tomato Rasam", 1)], True, False, False, DAY),
        ("MO-2", [_line("chettinad-sambar-drumstick-sambar", "Drumstick Sambar", 1),
                  _line("chettinad-sambar-drumstick-sambar", "Drumstick Sambar", 1),
                  _line("kerala-sambar-appam", "Appam", 2)], True, False, False, DAY),
        ("MO-3", [_line("gone-dish", "Old Special", 4)], True, False, False, DAY),
        ("MO-4", [_line("kerala-sambar-appam", "Appam", 50)], False, False, False, DAY),      # unpaid
        ("MO-5", [_line("kerala-sambar-appam", "Appam", 50)], True, True, False, DAY),        # test page
        ("MO-6", [_line("kerala-sambar-appam", "Appam", 50)], True, False, True, DAY),        # marked test
        ("MO-7", [_line("kerala-sambar-appam", "Appam", 50)], True, False, False,
         datetime(2026, 11, 20, tzinfo=timezone.utc)),                                         # out of dates
    ]
    for number, lines, paid, test_paid, marked, when in specs:
        session.add(Order(
            order_number=number, customer_id=customer.id, outlet_id=outlet.id, items=lines,
            item_count=sum(line["quantity"] for line in lines), dish_total=Decimal("10"),
            total=Decimal("10"), payment_status=PaymentStatus.PAID if paid else PaymentStatus.LINK_SENT,
            stage=OrderStage.DELIVERED if paid else OrderStage.PENDING_PAYMENT,
            stripe_session_id=f"mock_cs_{number}" if test_paid else f"cs_{number}",
            stripe_payment_intent_id=None if test_paid else f"pi_{number}",
            marked_test=marked, paid_at=when if paid else None, created_at=when))
    await session.flush()


async def test_live_dishes_per_cuisine_with_bars(session, menu):
    menu["chettinad-rasam-tomato-rasam"].is_available = False          # switched off
    session.add(Cuisine(name="Andhra", slug="andhra", position=5, is_active=True))   # no dishes yet
    session.add(Cuisine(name="Closed", slug="closed", position=6, is_active=False))  # not shown
    await session.flush()
    m = await menu_overview.load(session, _rng())
    assert [(r.name, r.live, r.bar) for r in m.rows] == [
        ("Chettinad", 2, 100), ("Kerala", 1, 50), ("Andhra", 0, 0)]
    assert (m.live, m.cuisines, m.categories) == (3, 3, 3)
    assert m.live == sum(r.live for r in m.rows)                       # the total is the list's


async def test_most_ordered_counts_real_paid_orders_in_the_dates(session, menu, customer, outlet):
    await _orders(session, customer, outlet)
    m = await menu_overview.load(session, _rng())
    by = {r.name: r for r in m.ordered}
    assert [r.name for r in m.ordered] == ["Chettinad", "Kerala", menu_overview.NOT_ON_MENU]
    chettinad = by["Chettinad"]
    # Drumstick Sambar: 3 + 1 + 1 portions, in 2 orders (two lines in MO-2 are one order).
    assert [(d.name, d.portions, d.orders, d.bar) for d in chettinad.top] == [
        ("Drumstick Sambar", 5, 2, 100), ("Tomato Rasam", 1, 1, 20)]
    assert chettinad.portions == 6 and chettinad.bar == 100 and chettinad.slug == "chettinad"
    # Appam: only MO-2 counts (unpaid, test-paid, marked test and out-of-dates orders do not).
    assert [(d.name, d.portions) for d in by["Kerala"].top] == [("Appam", 2)]
    gone = by[menu_overview.NOT_ON_MENU]
    assert gone.slug == "" and [(d.name, d.portions) for d in gone.top] == [("Old Special", 4)]


async def test_at_most_five_dishes_per_cuisine(session, menu, customer, outlet):
    lines = [_line(f"x-{n}", f"Dish {n}", n + 1) for n in range(8)]
    session.add(Order(order_number="MO-TOP", customer_id=customer.id, outlet_id=outlet.id,
                      items=lines, item_count=36, dish_total=Decimal("10"), total=Decimal("10"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      stripe_session_id="cs_top", stripe_payment_intent_id="pi_top",
                      paid_at=DAY, created_at=DAY))
    await session.flush()
    row = (await menu_overview.load(session, _rng())).ordered[0]
    assert [d.name for d in row.top] == ["Dish 7", "Dish 6", "Dish 5", "Dish 4", "Dish 3"]


async def test_the_block_links_each_cuisine_and_dish_to_the_menu(session, menu, customer, outlet):
    await _orders(session, customer, outlet)
    m = await menu_overview.load(session, _rng())
    src = ('{% import "admin/_macros.html" as ui %}'
           '{% import "admin/_menu_overview.html" as menuc with context %}'
           '{{ menuc.block(menu, ui, rng) }}')
    html = templates.env.from_string(src).render(
        menu=m, rng=_rng(), url_for=lambda name, **kw: "/admin/menu")
    live = html.split("data-menu-live", 1)[1].split("data-menu-top", 1)[0]
    assert re.search(r'href="/admin/menu" [^>]*data-menu-total>\s*<span[^>]*>4</span>', live)   # the 4 dishes of the menu fixture
    assert 'href="/admin/menu?cuisine=chettinad"' in live and 'style="width: 100%"' in live
    top = html.split("data-menu-top", 1)[1]
    assert 'href="/admin/menu?cuisine=chettinad&amp;q=Drumstick%20Sambar"' in top
    # One ranked list (owner, 18 Dec 2026): portions, orders and revenue in their
    # own columns; Drumstick Sambar: 5 portions in 2 orders, 5 x 10.00.
    row = top.split('data-dish-row="Drumstick Sambar"', 1)[1].split("data-dish-tip", 1)[0]
    assert re.findall(r">(\d+)</span>", row)[:3] == ["1", "5", "2"], row      # rank, portions, orders
    assert "50.00" in row
    tip = top.split('data-dish-row="Drumstick Sambar"', 1)[1].split("</li>", 1)[0].split("data-dish-tip", 1)[1]
    for part in ("Qty sold", "Orders", "Revenue", "Price each", "10.00", "Share of dish revenue"):
        assert part in tip, part
    # A dish no longer on the menu has nowhere to link to.
    gone = top.split('data-dish-panel="none"', 1)[1]
    assert "Old Special" in gone and "?cuisine=&" not in gone.split("data-dish-tip", 1)[0]
    # Tags balance: every <a> and <div> opened is closed.
    for tag in ("a", "div", "section"):
        assert html.count(f"<{tag} ") + html.count(f"<{tag}>") == html.count(f"</{tag}>"), tag
