"""The whole US business on the SMO US Dashboard (services/all_orders.py):
the WhatsApp bot's orders plus the shero.us website's website and party
channels, never its smo copy. The website orders below are 1-15 Dec 2026's
(totals, tips, kitchens, days as the website counts them; names, phones and
addresses made up), with the bot's orders of tests/services/test_delivery_basis.
Owner, 16 Dec 2026: 19 completed, $1,295.82 with tips."""

from __future__ import annotations

import io
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.core.config import settings
from app.db.models import AdminUser
from app.db.session import get_session
from app.services import all_orders, website_orders as wo
from tests.services.test_delivery_basis import QUERY, december  # noqa: F401
from tests.services.test_website_orders import api  # noqa: F401

FIRST, LAST = date(2026, 12, 1), date(2026, 12, 15)
NOW = datetime(2026, 12, 16, 9, tzinfo=timezone.utc)


def web(id, channel, bucket, day, total, *, kitchen="Shero Home Food - Andhra", tip=0, items=4,
        mrp=None, discount=0, fee=5, tax=2, status=None, payment="paid", phone=None,
        name="Web Customer", address="1 Main Street, Columbia", placed=None, sub=None, ppp=0):
    # Everyone their own phone unless told: a shared one would read as a repeat customer.
    phone = phone if phone is not None else "410555" + f"{sum(map(ord, id)) % 10000:04d}"
    raw = {"id": id, "channel": channel, "status": status or {"completed": "delivered",
           "cancelled": "cancelled", "open": "pending"}[bucket], "bucket": bucket,
           "placed_at": placed or f"{day}T12:00:00+00:00", "counted_on": day,
           "customer": {"name": name, "phone": phone, "address": address},
           "kitchen": kitchen, "items": items, "mrp": mrp if mrp is not None else total,
           "discount": discount, "delivery_fee": fee, "packing": 0, "tax": tax, "tip": tip,
           "total": total, "payment_status": payment, "payment_method": "Visa ending 0000",
           "ppp": ppp}
    if sub:
        raw["sub_channel"] = sub
    return raw


WEBSITE = [
    # The website's own half-cent discount: added up exactly, rounded once.
    web("SH-INS-MXICD0GM", "website", "completed", "2026-12-11", 87.86, kitchen="Shero Home Food - Kerala",
        discount=29.865, ppp=64.91),
    web("SH-INS-MXD84RGR", "website", "completed", "2026-12-11", 100.45, kitchen="Shero Home Food - Chettinad",
        tip=5, ppp=53.82),
    web("SH-INS-MXEWZQOL", "website", "completed", "2026-12-09", 36.46, ppp=19.36),
    web("SH-INS-MXEUKWUU", "website", "completed", "2026-12-09", 111.02, tip=5, ppp=65.21),
    web("SH-INS-MXDTNOQS", "website", "completed", "2026-12-09", 154.75, tip=20, ppp=82.9),
    web("SH-INS-MX9D6V2S", "website", "completed", "2026-12-08", 126.85000000000002, ppp=78.04),
    # The same person as the bot's SHO-261130-S8D5M: the website keeps no country code.
    web("SH-INS-MX6II7OB", "website", "completed", "2026-12-06", 51.50,
        kitchen="Shero Home Food - Kerala", phone="3015550000", ppp=28.61),
    web("SH-INS-MX9RTT83", "website", "completed", "2026-12-05", 70.07,
        kitchen="Shero Home Food - Chettinad", tip=5, ppp=28.85),
    # Cancelled, paid, no refund recorded.
    web("SH-INS-MXDGX0CM", "website", "cancelled", "2026-12-07", 124.48, tip=10),
]
PARTY = [
    # $1 item, an address in another country's script: a likely test.
    web("SH-PTY-MXKKOI5A", "party", "open", "2026-12-12", 13.06, kitchen="", items=1, mrp=1,
        fee=12, tax=0.06, address="அண்ணாமலை அவென்யூ, Ambattur", sub="website"),
    web("SH-CASH-MX8QTKHC", "party", "open", "2026-12-04", 24.70, kitchen="Shero Home Food - Chettinad",
        items=1, fee=0, tax=0, status="accepted", name="Cash Sale", phone="", sub="manual"),
]


@pytest.fixture
async def everything(api, session, december):  # noqa: F811
    """The website answering: its website and party orders, and its smo copy
    made from our own orders (so the two copies agree)."""
    from app.db.models import Customer
    from sqlalchemy import select

    # The bot's S8D5M customer is the website's MX6II7OB customer; the bot
    # stored a chat reply as two names.
    for who, name, phone in (("Asra", "Yes", "13015550000"), ("Rahul", "Do you deliver?", None)):
        c = await session.scalar(select(Customer).where(Customer.name == who))
        c.name = name
        if phone:
            c.whatsapp_number = phone
    await session.flush()
    ours = await all_orders.our_rows(session, FIRST, LAST)
    # The website's copy counts a delivered order on its slot (its own rule);
    # ours on the day delivered (owner, 21 Dec 2026), which may differ.
    from app.services import website_orders
    smo_copy = [web(r.id, "smo", r.bucket,
                    (website_orders.eastern_day(r.slot) if r.bucket == "completed" and r.slot
                     else r.counted_on).isoformat(), float(r.total),
                    phone=r.phone, payment=r.payment_status) for r in ours]

    def answer(path, params):
        rows = {"website": WEBSITE, "party": PARTY, "smo": smo_copy}[params["channel"]]
        # Only what falls in the dates asked (the history before 1 Dec is empty).
        rows = [r for r in rows if params["from"] <= r["counted_on"] <= params["to"]] \
            if params["channel"] != "smo" else rows
        return 200, {"orders": rows, "has_more": False}

    api.answer = answer
    all_orders._cache.clear()
    return api


async def test_all_channels_add_up_as_the_website_does(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    assert loaded.website_error is None
    c = all_orders.combine(loaded.rows, "all", FIRST, LAST)
    assert c.total.completed == 19
    assert c.total.revenue == Decimal("1295.82")             # the website's total paid
    assert c.total.tips == Decimal("35.00")              # 5 + 5 + 20 + 5
    assert c.total.revenue_without_tips == Decimal("1260.82")
    assert c.by_channel["smo"].completed == 11 and c.by_channel["smo"].revenue == Decimal("556.86")
    assert c.by_channel["website"].completed == 8
    assert c.by_channel["website"].revenue == Decimal("738.96")
    assert (c.by_channel["website"].cancelled, c.by_channel["website"].cancelled_total) == \
        (1, Decimal("124.48"))
    assert c.by_channel["party"].completed == 0 and c.by_channel["party"].open == 2
    assert c.total.open == 5 and c.total.open_paid == 3 and c.total.open_unpaid == 2
    assert c.orders == 26
    # As the website shows them: its discount $29.865 is $29.87, its payout $421.70.
    site = c.by_channel["website"]
    assert site.discount == Decimal("29.87") and site.ppp == Decimal("421.70")
    assert site.items == 32 and site.after_kitchens == site.revenue - site.ppp
    # Never the website's smo copy on top of our own orders.
    assert c.total.completed != 30 and c.total.revenue != Decimal("1852.68")


async def test_each_channel_on_its_own(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    smo = all_orders.combine(loaded.rows, "smo", FIRST, LAST)
    assert (smo.total.completed, smo.total.revenue, smo.orders) == (11, Decimal("556.86"), 15)
    site = all_orders.combine(loaded.rows, "website", FIRST, LAST)
    assert (site.total.completed, site.total.revenue, site.orders) == (8, Decimal("738.96"), 9)
    party = all_orders.combine(loaded.rows, "party", FIRST, LAST)
    assert (party.total.completed, party.total.open, party.orders) == (0, 2, 2)


async def test_kitchens_days_and_repeat_customers(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    c = all_orders.combine(loaded.rows, "all", FIRST, LAST)
    assert sum(r["revenue"] for r in c.by_cuisine) == c.total.revenue
    assert all_orders.cuisine_of("Shero Home Food-Andhra-SKID-US-1007 D") == "Andhra"
    assert all_orders.cuisine_of("Shero Home Food - Andhra") == "Andhra"
    day_7 = next(d for d in c.by_day if d["day"] == date(2026, 12, 7))
    assert (day_7["cancelled"], day_7["cancelled_total"]) == (1, Decimal("124.48"))
    assert sum(r["ppp"] for r in c.by_cuisine) == c.total.ppp
    # Two bot orders of a 9 Dec slot were delivered on 15 Dec: they count on 15 Dec
    # (owner, 21 Dec 2026: "based on the delivered date").
    day_9 = next(d for d in c.by_day if d["day"] == date(2026, 12, 9))
    assert "smo" not in day_9["channels"] and day_9["channels"]["website"]["orders"] == 3
    day_15 = next(d for d in c.by_day if d["day"] == date(2026, 12, 15))
    assert day_15["channels"]["smo"]["orders"] == 2
    assert sum(d["orders"] for d in c.by_day) == 19
    # Bhaskar (two bot orders) and Asra (one bot, one website: same last 10 digits).
    repeat = {tuple(sorted(r["channels"])) for r in c.repeat_customers}
    assert len(c.repeat_customers) == 2 and ("smo", "website") in repeat


async def test_what_needs_attention(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    got = {(a["kind"], a["order"]) for a in all_orders.needs_attention(loaded.rows, loaded.reconcile, NOW)}
    assert ("cancelled_paid", "SH-INS-MXDGX0CM") in got
    assert {("expired_open", "SHO-261213-2N2TW"), ("expired_open", "SHO-261204-7V1SC")} <= got
    assert ("likely_test", "SH-PTY-MXKKOI5A") in got
    assert {("bad_name", "SHO-261130-S8D5M"), ("bad_name", "SHO-261205-ZAFR9")} <= got
    assert ("overdue", "SH-CASH-MX8QTKHC") in got
    assert not any(kind == "sync" for kind, _ in got)          # the copies agree
    assert ("cancelled_paid", "SHO-261211-ZWT32") not in got   # never paid


async def test_a_copy_that_disagrees_is_named(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    check = {"only_ours": [{"order": "SHO-X", "stage": "Delivered"}], "only_website": [],
             "differ": [{"order": "SHO-Y", "problems": ["total: ours 10.00, website 12.00"]},
                        {"order": "SHO-Z", "problems": ["never paid (ours: Pending Payment), ..."]}]}
    got = {(a["kind"], a["order"]) for a in all_orders.needs_attention(loaded.rows, check, NOW)}
    assert ("sync", "SHO-X") in got and ("sync", "SHO-Y") in got and ("sync", "SHO-Z") not in got


async def test_when_the_website_fails_only_our_orders_show_and_it_says_so(api, session, december):  # noqa: F811
    api.answer = lambda path, params: (401, {"error": {"code": "invalid_api_key"}})
    all_orders._cache.clear()
    loaded = await all_orders.load(session, FIRST, LAST)
    assert loaded.website_error and "refused" in loaded.website_error
    assert {r.channel for r in loaded.rows} == {"smo"}


def _client(session) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True, role="admin")
    return TestClient(app, follow_redirects=False)


async def test_the_dashboard_block_the_report_and_the_csv_agree(session, everything):
    from tests.admin.test_dashboard_range import stat

    client = _client(session)
    page = client.get(f"/admin/?{QUERY}").text
    block = page.split("data-us-channels", 1)[1].split("data-bot-heading", 1)[0]
    assert stat(block, "Delivered Orders") == "19"
    assert stat(block, "Revenue") == "$1295.82"
    assert "incl. tips $35.00" in block and "$1260.82" in block   # tips and without tips: in Details
    assert "SMO 11 · Web 8 · Party 0" in block
    assert legend(block, "Open") == "5" and stat(block, "Booked Orders") == "26"
    import re
    assert re.search(r'aria-current="true"[^>]*>All channels<', block)
    # The bot's own figures stay below, on the delivery basis.
    assert stat(page, "Delivered Orders") == "19"                   # the block's comes first
    website_only = client.get(f"/admin/?{QUERY}&channel=website").text
    assert stat(website_only, "Delivered Orders") == "8"
    assert "data-bot-heading" not in website_only and 'data-tile-group="sales"' not in website_only

    wb = load_workbook(io.BytesIO(client.get(f"/admin/report.xlsx?{QUERY}").content))
    by = {r[0]: r for r in wb["By channel"].iter_rows(values_only=True) if r and r[0]}
    total = by["Total (All channels)"]
    assert (total[1], total[2], total[3], total[4]) == (26, 19, 17, 2)
    assert f"{total[5]:.2f}" == "1295.82" and f"{total[7]:.2f}" == "1260.82"
    assert by["WhatsApp (SMO)"][2] == 11 and by["Website"][2] == 8
    assert wb["All orders"].max_row - 1 == 26
    party_book = load_workbook(io.BytesIO(client.get(f"/admin/report.xlsx?{QUERY}&channel=party").content))
    assert party_book["All orders"].max_row - 1 == 2

    listing = client.get(f"/admin/all-orders?{QUERY}")
    assert listing.status_code == 200 and listing.text.count("data-order-row data-detail") == 26
    csv = client.get(f"/admin/all-orders.csv?{QUERY}&channel=website&bucket=completed").text
    assert len(csv.strip().splitlines()) == 1 + 8
    search = client.get(f"/admin/all-orders?{QUERY}&q=MX6II7OB").text
    assert search.count("data-order-row data-detail") == 1


async def test_the_connector_tool_gives_the_same_figures(session, everything, monkeypatch):
    from contextlib import asynccontextmanager

    from app import connector_website

    @asynccontextmanager
    async def same_session():
        yield session

    monkeypatch.setattr("app.db.session.factory_for", lambda tenant: same_session)
    tools = {}

    class Mcp:
        def tool(self, annotations=None):
            def keep(fn):
                tools[fn.__name__] = fn
                return fn
            return keep

    connector_website.register(Mcp(), None)
    got = await tools["us_orders"]("2026-12-01", "2026-12-15")
    assert got["total"]["completed_orders"] == 19 and got["total"]["revenue"] == "1295.82"
    assert got["total"]["revenue_without_tips"] == "1260.82" and got["total"]["tips"] == "35.00"
    assert got["by_channel"]["smo"]["revenue"] == "556.86" and got["orders_listed"] == 26
    assert any(a["kind"] == "likely_test" for a in got["needs_attention"])


def test_smo_india_has_no_whole_business_block(session):
    html = _client(session).get("/dst/admin/?range=7").text
    assert "data-us-channels" not in html


def test_without_the_website_key_the_page_is_the_bot_s_alone(session, monkeypatch):
    monkeypatch.setattr(settings, "shero_orders_api_key", "")
    html = _client(session).get(f"/admin/?{QUERY}").text
    assert "data-us-channels" not in html and 'data-tile-group="sales"' in html


def test_the_order_panel_script_parses():
    """An inline script error would leave the page silent: parse it."""
    import re
    import subprocess
    import shutil
    from pathlib import Path

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    root = Path(__file__).resolve().parents[2] / "app/templates/admin"
    page = "".join((root / name).read_text("utf-8") for name in ("all_orders.html", "_us_channels.html"))
    for script in re.findall(r"<script>(.*?)</script>", page, re.S):
        result = subprocess.run([node, "-e", "new Function(require('fs').readFileSync(0, 'utf8'))"],
                                input=script, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


_ = wo


async def test_our_kitchen_payout_is_each_dish_s_ppp(session, outlet, menu):
    """Our orders' payout as our order export gives it to the website: the
    line's unit_ppp, or the menu's cost price for an order from before it."""
    from app.db.models import Customer, Order, OrderStage, PaymentStatus

    dish = next(iter(menu.values()))
    c = Customer(whatsapp_number="13015559999", name="Payout", created_at=NOW)
    session.add(c)
    await session.flush()
    session.add(Order(order_number="SHO-PPP-1", customer_id=c.id, outlet_id=outlet.id,
                      items=[{"retailer_id": "kept-ppp", "name": "A", "quantity": 2, "unit_ppp": "3.10"},
                             {"retailer_id": dish.retailer_id, "name": "B", "quantity": 1}],
                      item_count=3, dish_total=Decimal("20"), total=Decimal("20"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      paid_at=NOW, created_at=NOW, slot_starts_at=datetime(2026, 12, 10, 17, tzinfo=timezone.utc)))
    await session.flush()
    rows = await all_orders.our_rows(session, FIRST, LAST)
    assert [r.ppp for r in rows] == [Decimal("6.20") + Decimal(dish.cost_price)]



async def test_new_and_existing_customers_any_channel(session, everything):
    """New: the customer's first completed order ever, any channel, by phone.
    Bhaskar's second bot order and Asra's website order (after her bot
    order, same last 10 digits) are existing customers' orders."""
    loaded = await all_orders.load(session, FIRST, LAST)
    c = all_orders.combine(loaded.rows, "all", FIRST, LAST)
    assert (c.total.orders, c.total.new_customers, c.total.existing_customers) == (26, 17, 2)
    existing = {r.id for r in loaded.rows if r.customer_type == "existing"}
    assert existing == {"SHO-261203-HEAMG", "SH-INS-MX6II7OB"}


async def test_a_customer_from_before_the_dates_is_existing(session, everything, outlet):
    """A November buyer who orders again in December is an existing customer."""
    from sqlalchemy import select

    from app.db.models import Customer, Order, OrderStage, PaymentStatus
    nidhi = await session.scalar(select(Customer).where(Customer.name == "Nidhi"))
    session.add(Order(order_number="SHO-261101-OLD1", customer_id=nidhi.id, outlet_id=outlet.id,
                      items=[], item_count=1, dish_total=Decimal("20"), total=Decimal("20"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      paid_at=datetime(2026, 11, 1, 15, tzinfo=timezone.utc),
                      slot_starts_at=datetime(2026, 11, 2, 15, tzinfo=timezone.utc)))
    await session.flush()
    all_orders._cache.clear()
    loaded = await all_orders.load(session, FIRST, LAST)
    assert next(r for r in loaded.rows if r.id == "SHO-261130-X5QM2").customer_type == "existing"


async def test_the_kpi_cards_come_in_the_owner_s_order_and_open_their_lists(session, everything):
    import re

    page = _client(session).get(f"/admin/?{QUERY}").text
    block = page.split("data-us-cards", 1)[1].split("data-us-more", 1)[0]
    order = re.findall(r'data-us-card="([a-z-]+)"', block)
    # The owner's row (18 Dec 2026): every card always there, "—" where Meta is not set up.
    assert order == ["ad-spend", "leads", "cpl", "booked", "delivered", "new-orders", "repeat-orders", "revenue", "roas", "cost-per-order",
                     "conversion", "repeat-rate"]
    assert "bucket=completed&amp;customer=new" in block or "bucket=completed&customer=new" in block
    listing = _client(session).get(f"/admin/all-orders?{QUERY}&bucket=completed&customer=existing").text
    assert listing.count("data-order-row data-detail") == 2


def test_a_curly_apostrophe_is_not_a_foreign_address():
    """Live 16 Dec 2026: "1970 Scott’s crossing way" was flagged as an
    address outside the US. Only letters of another alphabet count."""
    assert not all_orders.foreign_script("1970 Scott\u2019s crossing way, 204")
    assert not all_orders.foreign_script("Café Résidence, Apt 3 – rear")
    assert all_orders.foreign_script("அண்ணாமலை அவென்யூ, Ambattur")


async def test_cancelled_says_how_many_were_never_paid(session, everything):
    loaded = await all_orders.load(session, FIRST, LAST)
    t = all_orders.combine(loaded.rows, "all", FIRST, LAST).total
    # SH-INS-MXDGX0CM (paid) and SHO-261211-ZWT32 (its link expired: never paid).
    assert (t.cancelled, t.cancelled_unpaid, t.cancelled_unpaid_total) == (2, 1, Decimal("31.85"))


async def test_repeat_customers_include_those_who_ordered_before_these_dates(session, everything, outlet):
    """Owner, 16 Dec 2026: "from 2 existing customers 7 orders?". A customer
    who ordered before these dates and again in them is a repeat customer,
    so Repeat customers covers every existing customer's order, and its list
    is those customers' orders."""
    from sqlalchemy import select

    from app.db.models import Customer, Order, OrderStage, PaymentStatus
    nidhi = await session.scalar(select(Customer).where(Customer.name == "Nidhi"))
    session.add(Order(order_number="SHO-261101-OLD2", customer_id=nidhi.id, outlet_id=outlet.id,
                      items=[], item_count=1, dish_total=Decimal("20"), total=Decimal("20"),
                      payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                      paid_at=datetime(2026, 11, 1, 15, tzinfo=timezone.utc),
                      slot_starts_at=datetime(2026, 11, 2, 15, tzinfo=timezone.utc)))
    await session.flush()
    all_orders._cache.clear()
    loaded = await all_orders.load(session, FIRST, LAST)
    c = all_orders.combine(loaded.rows, "all", FIRST, LAST, loaded.prior)
    # Bhaskar and Asra (twice in these dates) and Nidhi (before them).
    assert len(c.repeat_customers) == 3 and c.total.existing_customers == 3
    listing = _client(session).get(f"/admin/all-orders?{QUERY}&bucket=completed&customer=repeat").text
    assert listing.count("data-order-row data-detail") == 5      # 2 + 2 + 1


def _unbalanced(html: str) -> list:
    """Container tags closed by the wrong tag, or never closed."""
    from html.parser import HTMLParser

    void = {"br", "img", "input", "meta", "link", "hr", "path", "circle", "rect", "line",
            "polyline", "source", "col", "area", "base", "wbr", "embed", "param", "track"}
    problems: list = []
    stack: list = []

    class Check(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag not in void:
                stack.append((tag, self.getpos()))

        def handle_endtag(self, tag):
            if tag in void:
                return
            if stack and stack[-1][0] == tag:
                stack.pop()
            else:
                problems.append((tag, self.getpos(), stack[-1] if stack else None))

    Check().feed(html)
    return problems + [s for s in stack if s[0] not in ("html", "head", "body")]


async def test_every_dashboard_view_closes_its_tags(session, everything):
    """Live 16 Dec 2026: a card turned into a link kept its closing </div>,
    and the open link swallowed the rest of the Dashboard."""
    client = _client(session)
    for url in ("/admin/", f"/admin/?{QUERY}", f"/admin/?{QUERY}&channel=website",
                f"/admin/all-orders?{QUERY}", "/dst/admin/?range=30"):
        assert _unbalanced(client.get(url).text) == [], url


async def test_all_time_shows_the_kpi_row_too(session, everything):
    """Owner, 16 Dec 2026: All time showed "Pick a date range" and only the
    bot's own cards. It now reads the website in 93-day parts from the start."""
    import re

    page = _client(session).get("/admin/").text
    block = page.split("data-us-cards", 1)[1].split("data-us-more", 1)[0]
    assert re.findall(r'data-us-card="([a-z-]+)"', block)[:4] == ["ad-spend", "leads", "cpl", "booked"]
    # The 19 orders of 1-15 Dec and the bot's 29 Nov delivery.
    assert stat_of(block, "Delivered Orders") == "20"
    assert "data-us-needs-range" not in page


def legend(html: str, label: str) -> str:
    """A count under Order status's bar (Delivered, Open, Cancelled)."""
    import re
    return re.search(rf'<dt[^>]*>{label}</dt><dd[^>]*>(\d+)', html.split("data-order-status", 1)[1]).group(1)


def mix(html: str, kind: str) -> str:
    """Customer mix's delivered orders from new or existing customers."""
    import re
    return re.search(r'<b class="tabular-nums">(\d+)</b>', html.split(f'data-mix="{kind}"', 1)[1]).group(1)


def stat_of(html: str, label: str) -> str:
    from tests.admin.test_dashboard_range import stat
    return stat(html, label)


async def test_revenue_is_by_cuisine_not_by_kitchen(session, everything):
    """Owner, 16 Dec 2026: "Not revenue as a Kitchen, should be Cuisine". One
    table, by cuisine; it adds up to the completed revenue, on the page
    (Cuisine contribution; the Revenue by cuisine table is off since 22 Dec
    2026) and in the report."""
    import io
    import re

    from openpyxl import load_workbook

    loaded = await all_orders.load(session, FIRST, LAST)
    c = all_orders.combine(loaded.rows, "all", FIRST, LAST, loaded.prior)
    assert sum(r["revenue"] for r in c.by_cuisine) == c.total.revenue
    page = _client(session).get(f"/admin/?{QUERY}").text
    assert ">Revenue by cuisine<" not in page and ">Revenue by kitchen<" not in page
    shown = page.split("data-cuisine-contribution", 1)[1].split("</section>", 1)[0]
    money = [Decimal(m) for m in re.findall(r"text-stone-900\">\$([\d.]+)</td>", shown)]
    assert len(money) == len(c.by_cuisine) and sum(money) == c.total.revenue
    wb = load_workbook(io.BytesIO(_client(session).get(f"/admin/report.xlsx?{QUERY}").content))
    assert "By kitchen" not in wb.sheetnames
    rows = [r for r in wb["By cuisine"].iter_rows(values_only=True)][1:]
    assert round(sum(r[2] for r in rows), 2) == float(c.total.revenue)


async def test_every_table_ends_with_its_total(session, everything):
    """Owner, 16 Dec 2026: "also total counts show at the end"."""
    import re

    client = _client(session)
    page = client.get(f"/admin/?{QUERY}").text
    assert page.count("data-total-row") >= 1            # day-wise (Revenue by cuisine is off since 22 Dec 2026)
    day_total = page.split("data-day-wise", 1)[1].split("data-total-row", 1)[1].split("</tr>", 1)[0]
    assert ">26<" in day_total and ">19<" in day_total and "$1295.82" in day_total
    listing = client.get(f"/admin/all-orders?{QUERY}").text
    foot = listing.split("data-total-row", 1)[1].split("</tr>", 1)[0]
    assert "26 order(s): 19 completed, 2 cancelled, 5 open" in foot
    totals = re.findall(r"\$[\d.]+", foot)
    assert "$35.00" in totals or "$45.00" in totals      # tips of every listed order


async def test_the_report_has_the_kpis_and_every_day_matching_the_dashboard(session, everything):
    """Owner, 16 Dec 2026: "Download report needs day wise ... same details as
    in KPI ... everything should match"."""
    import io

    from openpyxl import load_workbook

    from tests.admin.test_dashboard_range import stat

    client = _client(session)
    for query in (QUERY, f"{QUERY}&channel=website", "range=all"):
        page = client.get(f"/admin/?{query}").text
        block = page.split("data-us-cards", 1)[1].split("data-us-kitchens", 1)[0]
        wb = load_workbook(io.BytesIO(client.get(f"/admin/report.xlsx?{query}").content))
        assert wb.sheetnames[:3] == ["Summary", "KPIs", "Day by day"], query
        kpis = {r[0]: r[1] for r in wb["KPIs"].iter_rows(values_only=True) if r and r[0] and r[1] is not None}
        # The report's names; on the page, the KPI row, Order status and Customer mix.
        shown = {"Total orders booked": stat(block, "Booked Orders"), "Completed orders": stat(block, "Delivered Orders"),
                 "Orders (new customers)": mix(block, "new"), "Orders (existing customers)": mix(block, "existing"),
                 "Cancelled orders": legend(block, "Cancelled"), "Open orders": legend(block, "Open"),
                 "Repeat customers": stat(block, "Repeat customers"), "Dishes sold": stat(block, "Dishes sold")}
        for label, value in shown.items():
            assert str(kpis[label]) == value, (query, label)
        for label in ("Revenue", "Average order", "Discounts", "Kitchen payout"):
            assert f"${kpis[label]:.2f}" == stat(block, label), (query, label)
        rows = list(wb["Day by day"].iter_rows(values_only=True))
        head, body, total = rows[0], rows[1:-1], rows[-1]
        assert total[0] == "Total"
        for i, name in enumerate(head):
            if i and name != "Leads":
                assert round(sum(r[i] or 0 for r in body), 2) == round(total[i] or 0, 2), (query, name)
        assert total[head.index("Completed")] == kpis["Completed orders"]


async def test_the_lists_are_paged(session, everything):
    """Owner, 16 Dec 2026: "add proper paginations for everything"."""
    client = _client(session)
    first = client.get(f"/admin/all-orders?{QUERY}&per=25").text
    second = client.get(f"/admin/all-orders?{QUERY}&per=25&page=2").text
    assert first.count("data-order-row data-detail") == 25
    assert second.count("data-order-row data-detail") == 1
    assert "data-pager" in first and "of all pages" in first      # totals stay over every page
    page = client.get(f"/admin/?{QUERY}").text
    assert 'id="perf_page"' in page and page.count("data-pager") >= 1


async def test_smo_us_has_no_removed_sections(session, everything):
    """Owner, 18 Dec 2026: off the SMO US Dashboard: Leads by source, the
    "WhatsApp bot: conversion, funnel and ads" heading with its Converted /
    Lead conversion / Refunded cards, Cuisine chosen, Needs attention and
    Recent orders. The menu tiles stay; the old duplicate cards stay gone."""
    page = _client(session).get(f"/admin/?{QUERY}").text
    # (">Converted<" is also the header's Count by switch: the cards are data-bot-only-cards.)
    for gone in ("data-bot-heading", "data-bot-only-cards", ">Lead conversion<",
                 ">Leads by source<", "data-us-lead-sources", "data-cuisines-chosen", ">Cuisine chosen<",
                 ">Needs attention<", "data-us-attention", ">Recent orders<", 'id="alerts_page"',
                 ">Completed orders<", ">Paid, awaiting delivery<"):
        assert gone not in page, gone
    assert 'data-tile-group="menu"' in page
    # Off since 22 Dec 2026: Revenue by cuisine, the small Run rate card, Buyers by month.
    for gone in ("data-us-cuisines", ">Revenue by cuisine<", 'data-us-card="run-rate"', "data-came-in"):
        assert gone not in page, gone
    # SMO India keeps its own Stuck orders and Leads by source.
    india = _client(session).get("/dst/admin/?range=30").text
    assert "data-biz-attention" in india and "data-bot-only-cards" in india


async def test_dishes_sold_shows_how_revenue_is_made_up(session, everything):
    """Owner, 16 Dec 2026: the split-up in the Dishes sold text. List price -
    discounts + delivery fees + tax + tips = revenue, any gap named."""
    loaded = await all_orders.load(session, FIRST, LAST)
    t = all_orders.combine(loaded.rows, "all", FIRST, LAST, loaded.prior).total
    assert t.unexplained == t.revenue - (t.mrp - t.discount + t.delivery_fees + t.tax + t.tips)
    block = _client(session).get(f"/admin/?{QUERY}").text.split('data-us-card="dishes"', 1)[1].split("</details>", 1)[0]
    for part in ("List price", "− Discounts", "+ Delivery fees", "+ Tax", "+ Tips", "= Revenue", "$1295.82"):
        assert part in block, part


def test_every_admin_template_compiles():
    """A quote inside a Jinja string (this business's) broke the whole
    Dashboard in tests on 16 Dec 2026: compile every admin template."""
    from pathlib import Path

    from app.admin.deps import templates
    root = Path(__file__).resolve().parents[2] / "app" / "templates"
    for path in sorted((root / "admin").rglob("*.html")):
        templates.env.get_template(path.relative_to(root).as_posix())


async def test_the_leads_card_writes_its_split_under_the_number(session, everything):
    """Owner, 17 Dec: the source split is written under Leads, not only in Details."""
    import re
    from app.db.models import Customer

    for n, source in enumerate(["Meta Ad", "Meta Ad", "WhatsApp"]):
        session.add(Customer(whatsapp_number=f"1301555100{n}", name=f"Lead {n}", lead_source=source,
                             created_at=datetime(2026, 12, 5, 15, tzinfo=timezone.utc)))
    await session.flush()
    page = _client(session).get(f"/admin/?{QUERY}").text
    card = page.split('data-us-card="leads"', 1)[1].split("data-kpi-details", 1)[0]
    short = re.search(r"data-kpi-short>([^<]*)<", card).group(1)
    assert "Meta Ad 2" in short and "WhatsApp 1" in short, short
    assert short.endswith("from our campaigns"), short


async def test_nothing_widens_the_dashboard_on_a_phone(session, everything):
    """17 Dec: at 390 px the page scrolled sideways: the closed Details panels
    were still laid out, and the cuisine table had no scroll box of its own
    (Cuisine contribution is the one table by cuisine since 22 Dec 2026)."""
    import re
    page = _client(session).get(f"/admin/?{QUERY}").text
    panels = re.findall(r'<div class="([^"]*)"[^>]*data-kpi-panel', page)
    assert panels and all("hidden" in c.split() and "group-open:block" in c.split() for c in panels)
    cuisines = page.split("data-cuisine-contribution", 1)[1].split("</section>", 1)[0]
    assert re.search(r'class="overflow-x-auto[^"]*">\s*<table', cuisines)
