"""SMO India's Dashboard KPI row (services/business_orders.py) and the
admin's times in each business's own time zone (owner, 16 Dec 2026: "SMO
India: ad spend, leads split by source, CPL, orders booked, orders
delivered ...; times are in UTC; we need when the order was sent to the
kitchen")."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.db.models import AdminUser, Order, OrderStage, PaymentStatus
from app.db.session import get_session
from app.services import business_orders
from app.sft import periods

RANGE = "range=custom&from=2026-12-01&to=2026-12-15"


@pytest.fixture
def admin(session):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


def utc(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


async def _order(session, customer, outlet, number, *, paid=None, stage=OrderStage.SENT_TO_KITCHEN,
                 status=PaymentStatus.PAID, created=None, slot=None, sent=None, delivered=None,
                 total="240", phone=None):
    o = Order(order_number=number, customer_id=customer.id, outlet_id=outlet.id,
              items=[], item_count=1, dish_total=Decimal("200"), total=Decimal(total),
              discount=Decimal("10"), currency="INR", delivery_address="12 Anna Salai",
              postal_code="600002", payment_status=status, stage=stage, paid_at=paid,
              sent_to_kitchen_at=sent, delivered_at=delivered, slot_starts_at=slot,
              slot_ends_at=slot + timedelta(hours=1) if slot else None,
              contact_number=phone or customer.whatsapp_number)
    session.add(o)
    await session.flush()
    if created:
        o.created_at = created
        await session.flush()
    return o


@pytest.fixture
async def december(session, customer, outlet):
    """1-15 Dec: two paid orders (one delivered, one stuck at the kitchen
    long after its slot), one placed and never paid, one paid in November."""
    await _order(session, customer, outlet, "DST-NOV-1", paid=utc(2026, 11, 20, 6),
                 created=utc(2026, 11, 20, 6), stage=OrderStage.DELIVERED)
    await _order(session, customer, outlet, "DST-DONE-1", paid=utc(2026, 12, 6, 3, 41),
                 created=utc(2026, 12, 6, 3, 40), sent=utc(2026, 12, 6, 3, 44),
                 slot=utc(2026, 12, 6, 5), delivered=utc(2026, 12, 6, 6), stage=OrderStage.DELIVERED)
    await _order(session, customer, outlet, "DST-STUCK-1", paid=utc(2026, 12, 11, 5, 27),
                 created=utc(2026, 12, 11, 5, 25), sent=utc(2026, 12, 11, 5, 33),
                 slot=utc(2026, 12, 11, 6), phone="919840843905", total="262")
    await _order(session, customer, outlet, "DST-UNPAID-1", status=PaymentStatus.EXPIRED,
                 stage=OrderStage.PENDING_PAYMENT, created=utc(2026, 12, 8, 13), total="183")


async def test_booked_delivered_and_the_rest_count_the_paid_days(session, december):
    rng = periods.resolve("custom", "2026-12-01", "2026-12-15", tz="Asia/Kolkata")
    with tenants.use(tenants.DST):
        booked = await business_orders.load(session, rng, now=utc(2026, 12, 16, 12))
    f = booked.figures
    assert (f.booked, f.delivered, f.not_delivered) == (2, 1, 1)
    assert f.booked_value == Decimal("502")
    assert f.revenue == Decimal("240")             # the delivered one alone
    assert (f.unpaid, f.unpaid_total) == (1, Decimal("183"))
    # The customer paid in November, so DONE-1 is an existing customer's;
    # STUCK-1 is another phone's first order.
    assert (f.new_customers, f.existing_customers) == (1, 1)
    assert sorted(f.kitchen_minutes) == [3, 6] and f.kitchen_median == 4
    assert [(a["order"].order_number, a["kind"]) for a in booked.attention] == [("DST-STUCK-1", "overdue")]


async def test_india_dashboard_shows_the_kpi_row_and_kitchen_times_in_ist(admin, december):
    html = admin.get(f"/dst/admin/?{RANGE}").text
    assert "data-biz-cards" in html and "data-us-channels" not in html

    def card(key):
        part = html.split(f'data-us-card="{key}"', 1)[1]
        return re.search(r'text-2xl[^>]*>\s*([^<]+?)\s*<', part).group(1)

    assert card("booked") == "2"
    assert card("delivered") == "1"
    assert card("unpaid") == "1"
    assert card("kitchen") == "4 min"
    # Leads to orders booked (owner, 17 Dec 2026): no leads in these dates here.
    assert card("lead-to-order") == "—"
    assert "data-biz-cards" in html and "-webkit-line-clamp: 1" in html       # compact cards
    # A summary only (owner, 17 Dec 2026): no list of every booked order here,
    # each order's times are on the Orders page; stuck orders are still named.
    assert "data-biz-booked" not in html and "data-booked-order" not in html
    assert 'data-attention="overdue"' in html
    # The cards that moved into the row are not shown twice below it.
    assert html.count('data-us-card="leads"') == 1 and "data-marketing-cards" not in html


async def test_leads_details_tally_with_meta_results(admin, session, monkeypatch):
    """The Leads card's Details split the leads the way they tally with Ads
    Manager: ad leads from our campaigns (the CPL) and from other ads, direct
    leads, then Meta's own Results and the repeat chats between the two."""
    from app.core.config import settings
    from app.db.models import Customer
    from app.services import ad_spend

    day = utc(2026, 12, 5, 6)
    for n, (source, ad) in enumerate([("Meta Ad", "111"), ("Meta Ad", "111"), ("Meta Ad", "222"),
                                      ("Meta Ad", None), ("WhatsApp", None)]):
        session.add(Customer(whatsapp_number=f"9198400011{n:02d}", name=f"Lead {n}", created_at=day,
                             lead_source=source, ad_id=ad,
                             stage_timestamps={"New Enquiry": day.isoformat()}))
    await session.flush()
    with tenants.use(tenants.DST):       # SMO India's own settings
        monkeypatch.setattr(settings, "meta_ads_account_id", "act_278974773282719")
        monkeypatch.setattr(settings, "meta_ads_token", "test-token-000000")
        monkeypatch.setattr(settings, "meta_ads_campaign_match", "IN_SMO")

    async def fake_fetch(account, params):
        return [{"campaign_name": "IN_SMO_Chennai", "spend": "300.00", "account_currency": "INR",
                 "actions": [{"action_type": ad_spend.CONVERSATIONS, "value": "4"}]},
                {"campaign_name": "IN_KOB_Locations", "spend": "1000.00"}]

    async def fake_ads(account):
        return [{"id": "111", "campaign": {"name": "IN_SMO_Chennai"}},
                {"id": "222", "campaign": {"name": "IN_KOB_Locations"}}]

    monkeypatch.setattr(ad_spend, "_fetch", fake_fetch)
    monkeypatch.setattr(ad_spend, "_fetch_ads", fake_ads)
    ad_spend._cache.clear()
    html = admin.get(f"/dst/admin/?{RANGE}").text
    panel = html.split('data-us-card="leads"', 1)[1].split("</table>", 1)[0]
    rows = [(re.sub(r"\s+", " ", a).strip(), b.strip()) for a, b in
            re.findall(r'<td class="py-1 pr-3[^"]*">(.*?)</td><td[^>]*>(.*?)</td>', panel, re.S)]
    got = dict(rows)
    assert got.get("Campaign: IN_SMO_Chennai") == "2", rows
    assert got["Ads of campaigns not counted here"] == "1"          # KOB's ad
    assert got["Meta ad, ad not known"] == "1"
    assert got["Not from an ad (typed the number, shared link)"] == "1"
    assert got["= Leads (each person once, on the day they first wrote)"] == "5"
    assert got["Counted for the CPL (all but other businesses&#39; campaigns and direct)"] == "3"
    assert got["Meta&#39;s Results: chats started by our campaigns"] == "4"
    assert got["− our new leads matched to those campaigns"] == "2"
    assert got["= repeat chats, or people who wrote before"] == "2"
    # Owner, 21 Dec 2026: the card writes Meta's total; Details split it.
    short = re.search(r"data-kpi-short>([^<]*)<", html.split('data-us-card="leads"', 1)[1]).group(1)
    assert "4 from our campaigns" in short, short
    ad_spend._cache.clear()


async def test_roas_and_leads_to_orders(admin, session, monkeypatch, customer, outlet):
    """Owner, 17 Dec 2026: ROAS = revenue ÷ ad spend, and leads → orders
    booked as a percentage, for the same dates."""
    from app.core.config import settings
    from app.db.models import Customer
    from app.services import ad_spend

    day = utc(2026, 12, 5, 6)
    for n in range(5):
        session.add(Customer(whatsapp_number=f"9198400033{n:02d}", name=f"L{n}", created_at=day,
                             lead_source="WhatsApp", stage_timestamps={"New Enquiry": day.isoformat()}))
    await session.flush()
    await _order(session, customer, outlet, "DST-ROAS-1", paid=utc(2026, 12, 6, 6),
                 created=utc(2026, 12, 6, 6), delivered=utc(2026, 12, 6, 8), stage=OrderStage.DELIVERED, total="600")
    with tenants.use(tenants.DST):
        monkeypatch.setattr(settings, "meta_ads_account_id", "act_278974773282719")
        monkeypatch.setattr(settings, "meta_ads_token", "test-token-000000")
        monkeypatch.setattr(settings, "meta_ads_campaign_match", "IN_SMO")

    async def fake_fetch(account, params):
        return [{"campaign_name": "IN_SMO_Chennai", "spend": "300.00", "account_currency": "INR"}]

    async def no_ads(account):
        return []

    monkeypatch.setattr(ad_spend, "_fetch", fake_fetch)
    monkeypatch.setattr(ad_spend, "_fetch_ads", no_ads)
    ad_spend._cache.clear()
    html = admin.get(f"/dst/admin/?{RANGE}").text
    ad_spend._cache.clear()

    def card(key):
        part = html.split(f'data-us-card="{key}"', 1)[1]
        return re.search(r'text-2xl[^>]*>\s*([^<]+?)\s*<', part).group(1)

    leads = int(card("leads"))
    assert leads >= 5
    assert card("roas") == "2.00×"                                      # 600 ÷ 300
    assert card("lead-to-order") == "%.1f%%" % (100 / leads)


def test_us_dashboard_keeps_its_own_cards(admin):
    html = admin.get(f"/admin/?{RANGE}").text
    assert "data-biz-cards" not in html


async def test_orders_page_shows_times_in_the_business_time_zone(admin, december):
    dst = admin.get("/dst/admin/orders?q=DST-STUCK-1").text
    line = dst.split("data-order-timeline", 1)[1].split("</dl>", 1)[0]
    assert "Sent to kitchen" in line and "11 Dec 11:03" in line
    assert "11 Dec, 10:55" in dst                # placed 05:25 UTC
    assert re.search(r"data-times-zone>· times IST<", dst)
    us = admin.get("/admin/orders?q=DST-STUCK-1").text
    assert "11 Dec, 00:25" in us                 # the same moment, US Eastern
    assert re.search(r"data-times-zone>· times E[SD]T<", us)
    assert " UTC" not in dst.split("data-order-timeline", 1)[0].rsplit("<tr", 1)[1]
