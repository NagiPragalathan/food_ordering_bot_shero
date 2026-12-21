"""The dashboard's marketing cards: the discount the paid orders were given
(everyone), and Meta ad spend with what a lead and a paid order cost (admins
only; executives never see spend)."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.core.config import settings
from app.db.models import AdminUser, Customer, Order, OrderStage, PaymentStatus
from app.db.session import get_session
from app.services import ad_spend

NOW = datetime.now(timezone.utc)


def client(session, role: str | None) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True, role=role)
    return TestClient(app, follow_redirects=False)


def stat(html: str, label: str) -> str:
    block = html.split(f">{label}</div>", 1)[1]
    return re.search(r'tabular-nums[^>]*>\s*([^<]+?)\s*</div>', block).group(1)


@pytest.fixture
async def orders(session, outlet):
    """Two paid orders with discounts (10 + 5) and an unpaid one (discount 50,
    never counted); three customers, two of them from a Meta ad."""
    for n, (status, discount) in enumerate(((PaymentStatus.PAID, "10"),
                                            (PaymentStatus.PAID, "5"),
                                            (PaymentStatus.LINK_SENT, "50"))):
        person = Customer(whatsapp_number=f"17325559{n}00", name=f"Disc {n}", created_at=NOW,
                          lead_source="Meta Ad" if n < 2 else "WhatsApp",
                          stage_timestamps={"New Enquiry": NOW.isoformat()})
        session.add(person)
        await session.flush()
        session.add(Order(order_number=f"DISC-{n}", customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal("100"), total=Decimal("90"),
                          discount=Decimal(discount), payment_status=status,
                          stage=OrderStage.DELIVERED if status == PaymentStatus.PAID
                          else OrderStage.PENDING_PAYMENT,
                          paid_at=NOW if status == PaymentStatus.PAID else None, created_at=NOW))
    await session.flush()


@pytest.fixture
def meta(monkeypatch):
    """Meta ad spend set up, with Meta's answer faked: 30 + 30 on this
    business's campaigns, 1000 on another business's."""
    monkeypatch.setattr(settings, "meta_ads_account_id", "act_278974773282719")
    monkeypatch.setattr(settings, "meta_ads_token", "test-token-000000")
    monkeypatch.setattr(settings, "meta_ads_campaign_match", "SMO, Sweets")
    calls = []

    async def fake_fetch(account, params):
        calls.append((account, params))
        return [{"campaign_name": "IN_SMO_Chennai", "spend": "30.00", "account_currency": "INR"},
                {"campaign_name": "Sweets & Snacks | WA", "spend": "30.00"},
                {"campaign_name": "IN_KOB_Locations", "spend": "1000.00"}]

    monkeypatch.setattr(ad_spend, "_fetch", fake_fetch)
    ad_spend._cache.clear()
    return calls


def test_discount_counts_paid_orders_only(session, orders):
    page = client(session, "executive").get("/admin/").text
    assert stat(page, "Discount given").endswith("15.00")


def test_admin_sees_spend_and_costs(session, orders, meta):
    page = client(session, "admin").get("/admin/?range=30").text
    assert stat(page, "Ad spend").endswith("60.00")          # KOB's 1000 is not this business's
    # CPL is over every lead the Leads card counts (owner, 16 Dec 2026): 60 / 3;
    # the cost per Meta ad lead (60 / 2) is shown under it.
    assert stat(page, "Cost per lead").endswith("20.00")
    assert "per Meta ad lead $30.00" in page
    assert stat(page, "Cost per order").endswith("30.00")    # 60 / 2 paid orders
    assert stat(page, "Total marketing spend").endswith("75.00")  # 60 ads + 15 discount
    assert "still settling" in page                           # the range reaches today
    account, params = meta[0]
    assert account == "278974773282719" and "time_range" in params
    assert "test-token-000000" not in str(params)             # the token is never in the URL


def test_all_time_spend_says_where_it_starts(session, orders, meta):
    """"All time" is since the bot's first customer, not Meta's lifetime: the
    card says the date, so nobody compares it with Ads Manager's lifetime."""
    page = client(session, "admin").get("/admin/?range=all").text
    assert "when the bot went live" in page and "since " in page


def test_an_unsaved_login_counts_as_admin(session, orders, meta):
    page = client(session, None).get("/admin/").text
    assert "data-ad-spend" in page


def test_an_executive_never_sees_spend(session, orders, meta):
    page = client(session, "executive").get("/admin/").text
    assert "Discount given" in page
    for hidden in ("data-ad-spend", ">Ad spend<", ">Total marketing spend<", ">Cost per lead<", ">Cost per order<"):
        assert hidden not in page
    assert meta == []                                         # Meta is not even asked


def test_no_spend_card_until_set_up(session, orders, monkeypatch):
    monkeypatch.setattr(settings, "meta_ads_account_id", "")
    monkeypatch.setattr(settings, "meta_ads_token", "")
    page = client(session, "admin").get("/admin/").text
    assert ">Ad spend<" not in page and "Discount given" in page


def test_a_meta_error_shows_on_the_card_and_the_page_still_loads(session, orders, meta, monkeypatch):
    async def broken(account, params):
        raise RuntimeError("Meta: (#200) Ad account owner has NOT grant ads_read")

    monkeypatch.setattr(ad_spend, "_fetch", broken)
    res = client(session, "admin").get("/admin/")
    assert res.status_code == 200
    assert "data-ad-spend-error" in res.text and "NOT grant ads_read" in res.text


def test_campaign_rules():
    assert ad_spend.matches("IN_SMO_Chennai+Hyd", "smo, sweets")
    assert ad_spend.matches("Sweets & Snacks | WA", "SMO,Sweets")
    assert not ad_spend.matches("IN_KOB_Locations", "SMO, Sweets")
    assert ad_spend.matches("anything", "")                   # no words: every campaign


def test_settling_covers_the_last_two_days():
    today = date(2026, 12, 9)
    assert ad_spend.settling(today, today)
    assert ad_spend.settling(today - timedelta(days=1), today)
    assert not ad_spend.settling(today - timedelta(days=2), today)
    assert ad_spend.settling(None, today)                     # all time includes today


@pytest.fixture(autouse=True)
def _orders_on_the_day_paid(monkeypatch):
    """These tests cover the paid basis (orders and revenue on the day paid,
    SMO India's rule). SMO US counts on delivery: see
    tests/services/test_delivery_basis.py."""
    from app.core import tenants as _tenants
    from app.core.config import settings_for as _settings_for
    monkeypatch.setattr(_settings_for(_tenants.US), "order_basis", "paid")
