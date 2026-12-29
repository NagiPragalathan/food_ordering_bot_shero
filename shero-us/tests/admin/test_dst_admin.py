"""DST India's admin: the same pages as Shero US under /dst/admin, chosen
with the business tabs, every link staying inside the business."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.db.models import AdminUser, DeliverySlot, Order, OrderStage, PaymentStatus
from app.db.session import get_session


@pytest.fixture
def admin(session):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


def tabs(html: str) -> list[tuple[str, str, bool]]:
    bar = html.split("data-business-tabs", 1)[1].split("</nav>", 1)[0]
    return [(href, name.strip(), "aria-current" in attrs)
            for href, attrs, name in re.findall(r'<a href="([^"]+)"([^>]*)>([^<]+)</a>', bar)]


def test_both_businesses_have_tabs_and_each_opens_the_same_section(admin):
    us = admin.get("/admin/orders")
    assert us.status_code == 200
    assert tabs(us.text) == [("/admin/orders", "SMO US", True),
                             ("/dst/admin/orders", "SMO India", False),
                             ("/admin/sft", "Shero Food Training", False),
                             ("/admin/party", "Party Orders", False)]

    dst = admin.get("/dst/admin/orders")
    assert dst.status_code == 200
    assert tabs(dst.text) == [("/admin/orders", "SMO US", False),
                              ("/dst/admin/orders", "SMO India", True),
                              ("/admin/sft", "Shero Food Training", False),
                              ("/admin/party", "Party Orders", False)]


# Party Orders' own pages, SMO's list without Party orders and the Uber queue
# (the owner, 16 Dec 2026: Offers, Loyalty, Kitchens, Payouts and Customers are
# needed too, with party orders' own data).
PARTY_SIDEBAR = ["Dashboard", "Menu", "Orders", "Offers", "Loyalty", "Nudges", "Conversations", "Kitchens",
                 "Payouts", "Customers", "Bot replies", "Settings"]


def sidebar_labels(html: str) -> list[str]:
    """The sidebar's items (desktop), in order, without Review's Feedback."""
    nav = html.split("<nav", 1)[1].split("Review", 1)[0]
    return re.findall(r'</svg>\s*([A-Z][A-Za-z ]+?)\s*(?:<span|</a>)', nav)


def test_party_orders_us_is_a_dashboard_of_its_own(admin):
    """Party Orders US (/admin/party) is a tab of the dashboard, like Shero
    Food Training, and a dashboard of its own (the owner's ask, 16 Dec 2026):
    its own sidebar with only the pages a party order needs, its own name,
    and no item in SMO US's sidebar."""
    party = admin.get("/admin/party")
    assert party.status_code == 200
    assert "data-side-nav" in party.text and "data-party-tabs" not in party.text
    assert sidebar_labels(party.text) == PARTY_SIDEBAR
    assert "Uber queue" not in sidebar_labels(party.text)
    assert "Party Orders US dashboard" in party.text
    # Its Dashboard is picked, and each item opens its own tab.
    assert re.search(r'href="http://testserver/admin/party" aria-current="page"', party.text)
    for key in ("orders", "menu", "offers", "loyalty", "nudges", "kitchens", "payouts",
                "customers", "messages", "settings"):
        assert f'href="http://testserver/admin/party?tab={key}"' in party.text, key
        assert admin.get(f"/admin/party?tab={key}").status_code == 200, key
    orders = admin.get("/admin/party?tab=orders").text
    assert re.search(r'href="http://testserver/admin/party\?tab=orders" aria-current="page"', orders)
    # SMO's bot badges are the ordering bot's: never on Party Orders' pages.
    assert "Keywords only" not in party.text
    assert "/admin/notifications?area=party" in party.text   # its own bell
    assert tabs(party.text)[-1] == ("/admin/party", "Party Orders", True)
    assert ("/admin/", "SMO US", False) in tabs(party.text)
    for page in ("/admin/", "/admin/orders"):
        html = admin.get(page).text
        assert "data-side-nav" not in html and "Party orders" not in sidebar_labels(html), page
        assert tabs(html)[-1] == ("/admin/party", "Party Orders", False), page
    assert 'href="http://testserver/dst/admin/party"' not in admin.get("/dst/admin/").text
    alerts = admin.get("/admin/notifications?area=party").text
    assert sidebar_labels(alerts) == PARTY_SIDEBAR
    assert tabs(alerts)[-1] == ("/admin/party", "Party Orders", True)


def test_every_link_on_a_dst_page_stays_in_dst(admin):
    page = admin.get("/dst/admin/menu").text
    # url_for links are absolute: http://testserver/dst/admin/... (the shared
    # /static/css/admin.css stylesheet is not a page link).
    sidebar = re.findall(r'href="(?:https?://[^/"]+)?(/(?!static/)[^"]*admin[^"]*)"',
                         page.split("data-business-tabs")[0])
    assert len(sidebar) > 10 and all(link.startswith("/dst/admin") for link in sidebar)
    assert "SMO India Admin" in page


@pytest.mark.parametrize("section", ["", "menu", "orders", "promotions", "loyalty", "nudges",
                                     "kitchens", "payouts", "deliveries", "customers",
                                     "bot-replies", "settings"])
def test_every_us_page_exists_for_dst_india(admin, section):
    assert admin.get(f"/admin/{section}").status_code == 200
    assert admin.get(f"/dst/admin/{section}").status_code == 200


def test_the_sidebar_is_the_same_for_both(admin):
    def labels(html):
        nav = html.split('aria-label="Business"')[-1] if False else html
        return re.findall(r'</svg>\s*([A-Z][A-Za-z ]+?)\s*(?:<span|</a>)', nav.split("<nav", 2)[1])

    us, dst = labels(admin.get("/admin/").text), labels(admin.get("/dst/admin/").text)
    assert len(us) == len(dst)   # SMO India's Shero POS, SMO US's All orders
    # Only the delivery page is named for who delivers, SMO India alone has
    # the Shero POS page (app/pos/), SMO US alone All orders (its WhatsApp,
    # website and party orders together). Party Orders is a dashboard of its
    # own (its tab), in neither sidebar.
    assert [x for x in us if x not in dst] == ["All orders", "Uber queue"]
    assert [x for x in dst if x not in us] == ["Delivery queue", "Shero POS"]


async def test_dst_delivery_queue_lists_orders_for_its_own_riders(admin, session, customer, outlet):
    start = datetime.now(timezone.utc) + timedelta(hours=4)
    slot = DeliverySlot(outlet_id=outlet.id, starts_at=start, ends_at=start + timedelta(hours=1),
                        capacity=5, reserved_count=1)
    session.add(slot)
    await session.flush()
    order = Order(order_number="DST-261116-RIDER", customer_id=customer.id,
                      outlet_id=outlet.id, slot_id=slot.id, items=[], item_count=2,
                      dish_total=Decimal("498"), delivery_fee=Decimal("40"),
                      total=Decimal("562.90"), currency="INR", delivery_address="12 Anna Salai",
                      postal_code="600002", payment_status=PaymentStatus.PAID,
                      stage=OrderStage.SENT_TO_KITCHEN)
    session.add(order)
    await session.flush()

    page = admin.get("/dst/admin/deliveries").text
    assert "Delivery queue" in page and "Uber" not in page.split("<main", 1)[1]
    assert "DST-261116-RIDER" in page and "₹562.90" in page and "600002" in page
    # The order's next step is Food ready (Mark ready, with Shiprocket), then
    # Out for delivery: the customer hears at each.
    advance = '/dst/admin/orders/DST-261116-RIDER/advance"'
    assert "data-food-ready" in page and advance not in page
    order.ready_at = datetime.now(timezone.utc)
    await session.flush()
    page = admin.get("/dst/admin/deliveries").text
    assert "Out for delivery" in page and advance in page


async def _dated_order(session, customer, outlet, number: str, start: datetime) -> Order:
    slot = DeliverySlot(outlet_id=outlet.id, starts_at=start, ends_at=start + timedelta(hours=1),
                        capacity=5, reserved_count=1)
    session.add(slot)
    await session.flush()
    order = Order(order_number=number, customer_id=customer.id, outlet_id=outlet.id,
                  slot_id=slot.id, slot_starts_at=start, slot_ends_at=start + timedelta(hours=1),
                  items=[], item_count=1, dish_total=Decimal("200"), total=Decimal("240"),
                  currency="INR", delivery_address="12 Anna Salai", postal_code="600002",
                  payment_status=PaymentStatus.PAID, stage=OrderStage.SENT_TO_KITCHEN)
    session.add(order)
    await session.flush()
    return order


async def test_smo_us_orders_have_the_date_filter_too(admin, session, customer, outlet):
    later = datetime.now(timezone.utc) + timedelta(days=7)
    await _dated_order(session, customer, outlet, "SHO-LATER-1", later)
    html = admin.get("/admin/orders").text
    assert 'name="from"' in html and "data-order-day-shortcuts" in html and 'name="date"' in html
    assert "SHO-LATER-1" in html
    assert "SHO-LATER-1" not in admin.get("/admin/orders?from=2000-01-01&to=2000-01-02").text
    assert 'name="from"' in admin.get("/admin/deliveries").text


async def test_orders_filter_by_the_day_ordered_or_paid(admin, session, customer, outlet):
    later = datetime.now(timezone.utc) + timedelta(days=7)
    order = await _dated_order(session, customer, outlet, "SHO-DATES-1", later)
    order.paid_at = datetime(2026, 11, 3, 18, tzinfo=timezone.utc)
    await session.flush()
    ordered = order.created_at.astimezone(ZoneInfo(outlet.timezone)).date().isoformat()
    delivery = later.astimezone(ZoneInfo(outlet.timezone)).date().isoformat()
    assert "SHO-DATES-1" in admin.get(f"/admin/orders?date=ordered&from={ordered}&to={ordered}").text
    assert "SHO-DATES-1" not in admin.get(f"/admin/orders?from={ordered}&to={ordered}").text
    assert "SHO-DATES-1" in admin.get(f"/admin/orders?from={delivery}&to={delivery}").text
    assert "SHO-DATES-1" in admin.get("/admin/orders?date=paid&from=2026-11-03&to=2026-11-03").text
    assert "SHO-DATES-1" not in admin.get(
        f"/admin/orders?date=paid&from={ordered}&to={ordered}").text
    assert admin.get("/admin/orders?date=junk").status_code == 200       # falls back to delivery


async def test_smo_us_days_are_eastern_whatever_the_first_kitchen(admin, session, customer, outlet):
    """Owner, 21 Dec 2026 ("date function filters not working properly"):
    SHO-261130-S8D5M, paid 30 Nov 16:42 EST and delivered 1 Dec 17:25 EST, was
    listed under Paid 1 Dec and missing from Delivered 1 Dec, because the days
    were cut in the first kitchen's zone by name: a test kitchen in IST."""
    from app.db.models import Outlet
    session.add(Outlet(code="ATEST", name="A Test Kitchen", address_line1="1 Anna Salai", city="Chennai",
                       state="TN", postal_code="600002", country="IN", latitude=13.06, longitude=80.25,
                       delivery_radius_km=5.0, cuisines=["andhra"], timezone="Asia/Kolkata"))
    order = await _dated_order(session, customer, outlet, "SHO-S8D5M-1",
                               datetime(2026, 12, 1, 22, tzinfo=timezone.utc))
    # Naive UTC, as SQLite gives them back.
    order.created_at = datetime(2026, 11, 30, 21, 37)
    order.paid_at = datetime(2026, 11, 30, 21, 42)
    order.delivered_at = datetime(2026, 12, 1, 22, 25)
    await session.flush()

    def listed(by, day):
        return "SHO-S8D5M-1" in admin.get(f"/admin/orders?date={by}&from={day}&to={day}").text
    assert listed("paid", "2026-11-30") and not listed("paid", "2026-12-01")
    assert listed("delivered", "2026-12-01") and not listed("delivered", "2026-12-02")
    assert listed("ordered", "2026-11-30") and listed("delivery", "2026-12-01")


async def test_orders_filter_by_the_day_the_lead_came_in(admin, session, customer, outlet):
    """Owner, 16 Dec 2026: every dated page offers Lead came in."""
    later = datetime.now(timezone.utc) + timedelta(days=7)
    await _dated_order(session, customer, outlet, "SHO-CAME-1", later)
    customer.created_at = datetime(2026, 10, 5, 18, tzinfo=timezone.utc)
    await session.flush()
    html = admin.get("/admin/orders?date=lead&from=2026-10-05&to=2026-10-05").text
    assert "SHO-CAME-1" in html and ">Lead came in<" in html
    assert "SHO-CAME-1" not in admin.get("/admin/orders?date=lead&from=2026-10-06&to=2026-10-30").text


@pytest.mark.parametrize("page", ["/dst/admin/orders", "/dst/admin/deliveries"])
async def test_orders_and_the_delivery_queue_filter_by_delivery_date(
        admin, session, customer, outlet, page):
    soon = datetime.now(timezone.utc) + timedelta(days=3)
    later = soon + timedelta(days=4)
    await _dated_order(session, customer, outlet, "DST-SOON-1", soon)
    await _dated_order(session, customer, outlet, "DST-LATER-1", later)
    day = soon.astimezone(ZoneInfo(outlet.timezone)).date().isoformat()
    other = later.astimezone(ZoneInfo(outlet.timezone)).date().isoformat()

    everything = admin.get(page)
    assert everything.status_code == 200, everything.text[:300]
    assert "DST-SOON-1" in everything.text and "DST-LATER-1" in everything.text
    assert "Today" in everything.text and "Tomorrow" in everything.text   # the shortcuts

    one_day = admin.get(f"{page}?from={day}&to={day}").text
    assert "DST-SOON-1" in one_day and "DST-LATER-1" not in one_day
    assert f'value="{day}"' in one_day
    assert "DST-LATER-1" in admin.get(f"{page}?from={other}").text
    assert "DST-LATER-1" not in admin.get(f"{page}?to={day}").text
    assert "DST-SOON-1" in admin.get(f"{page}?from={other}&to={day}").text  # swapped
    assert admin.get(f"{page}?from=junk").status_code == 200                # ignored


def test_the_settings_page_shows_each_business_its_own_delivery(admin):
    us, dst = admin.get("/admin/settings").text, admin.get("/dst/admin/settings").text
    assert 'name="UBER_DISPATCH_HOURS_BEFORE"' in us and 'name="OWN_DELIVERY_FEE"' not in us
    assert 'name="OWN_DELIVERY_FEE"' in dst and 'name="UBER_DISPATCH_HOURS_BEFORE"' not in dst


def test_each_dashboard_shows_its_own_whatsapp_number(admin, monkeypatch):
    from app.core.config import settings_for

    monkeypatch.setattr(settings_for(tenants.US), "whatsapp_business_number", "17325550199")
    monkeypatch.setattr(settings_for(tenants.US), "gallabox_channel_id", "us-channel-1")
    monkeypatch.setattr(settings_for(tenants.DST), "whatsapp_business_number", "919360056005")
    monkeypatch.setattr(settings_for(tenants.DST), "gallabox_channel_id", "6af30a65a7aa4cd16b22569a")

    def banner(path):
        return admin.get(path).text.split("data-channel", 1)[1].split("</div>", 1)[0]

    us, dst = banner("/admin/"), banner("/dst/admin/")
    assert "+1 (732) 555-0199" in us and "https://wa.me/17325550199" in us
    assert "us-channel-1" in us and "93600" not in us
    assert "+91 93600 56005" in dst and "https://wa.me/919360056005" in dst
    assert "6af30a65a7aa4cd16b22569a" in dst and "555-0199" not in dst


def test_a_dashboard_without_a_number_says_which_variable_to_set(admin, monkeypatch):
    from app.core.config import settings_for

    monkeypatch.setattr(settings_for(tenants.DST), "whatsapp_business_number", "")
    page = admin.get("/dst/admin/").text
    assert "WhatsApp number not set" in page and "DST_WHATSAPP_BUSINESS_NUMBER" in page


# --- DST India's own Zoho CRM ---------------------------------------------------
@pytest.fixture
def own_zoho(monkeypatch):
    """Both businesses' Zoho settings as they are, put back after the test
    (saving applies values to the live settings)."""
    from cryptography.fernet import Fernet

    from app.core.config import settings_for
    from app.services import settings_store

    key = Fernet.generate_key().decode()
    for tenant in (tenants.US, tenants.DST):
        own = settings_for(tenant)
        for name in ("zoho_client_id", "zoho_client_secret", "zoho_refresh_token",
                     "zoho_data_center"):
            monkeypatch.setattr(own, name, getattr(own, name))
        monkeypatch.setattr(own, "settings_encryption_key", key)
    monkeypatch.setattr(settings_for(tenants.US), "zoho_client_id", "1000.USCLIENT")
    monkeypatch.setattr(settings_for(tenants.US), "zoho_client_secret", "us-secret")
    monkeypatch.setattr(settings_store, "_applied", settings_store.tenants.PerTenant(set))
    return settings_for(tenants.US), settings_for(tenants.DST)


def test_dst_settings_offer_its_own_zoho_with_a_domain(admin, own_zoho):
    page = admin.get("/dst/admin/settings").text
    card = page.split("data-zoho-client", 1)[1].split("</form>", 1)[0]
    assert 'name="zoho_client_id"' in card and 'name="zoho_client_secret"' in card
    assert "/dst/admin/settings/zoho/callback" in card            # to register on Zoho
    assert '<option value="in" selected>zoho.in</option>' in card  # DST India: zoho.in
    assert '<option value="com" >zoho.com</option>' in card or '<option value="com">zoho.com</option>' in card
    assert "Connect Zoho" in card
    # Shero US's card is the one button it always was: its client is in .env.
    us = admin.get("/admin/settings").text
    assert "data-zoho-client" not in us and "Connect Zoho" in us


def test_connecting_dst_zoho_saves_its_client_and_opens_zoho_in(admin, own_zoho):
    us, dst = own_zoho
    sent = admin.post("/dst/admin/settings/zoho/connect", data={
        "zoho_data_center": "in", "zoho_client_id": "1000.DSTCLIENT",
        "zoho_client_secret": "dst-secret"})
    assert sent.status_code == 303
    to = sent.headers["location"]
    assert to.startswith("https://accounts.zoho.in/oauth/v2/auth?")
    assert "client_id=1000.DSTCLIENT" in to
    assert "redirect_uri=http%3A%2F%2Ftestserver%2Fdst%2Fadmin%2Fsettings%2Fzoho%2Fcallback" in to \
        or "%2Fdst%2Fadmin%2Fsettings%2Fzoho%2Fcallback" in to
    # Saved for DST India only; Shero US keeps its own client.
    assert (dst.zoho_client_id, dst.zoho_client_secret) == ("1000.DSTCLIENT", "dst-secret")
    assert (us.zoho_client_id, us.zoho_client_secret) == ("1000.USCLIENT", "us-secret")


def test_dst_zoho_needs_its_client_first(admin, own_zoho):
    us, dst = own_zoho
    dst.zoho_client_id = dst.zoho_client_secret = ""
    sent = admin.post("/dst/admin/settings/zoho/connect", data={"zoho_data_center": "in"})
    assert sent.status_code == 303 and sent.headers["location"].endswith("/dst/admin/settings")


async def test_the_delivery_date_filter_picks_its_day_before_the_row_limit(
        session, customer, outlet):
    """A busy week must not push a later day off the end of the queue."""
    from app.services import dispatch
    from app.sft import periods

    soon = datetime.now(timezone.utc) + timedelta(days=1)
    later = soon + timedelta(days=5)
    for n in range(3):
        await _dated_order(session, customer, outlet, f"DST-BUSY-{n}", soon + timedelta(minutes=n))
    await _dated_order(session, customer, outlet, "DST-LATER-2", later)
    day = later.astimezone(ZoneInfo(outlet.timezone)).date().isoformat()
    rng = periods.resolve(periods.CUSTOM, day, day, tz=outlet.timezone)

    with tenants.use(tenants.DST):
        every = await dispatch.own_queue(session, limit=2)
        picked = await dispatch.own_queue(session, limit=2, between=rng)
    assert "DST-LATER-2" not in [r.order.order_number for r in every]     # past the limit
    assert [r.order.order_number for r in picked] == ["DST-LATER-2"]
