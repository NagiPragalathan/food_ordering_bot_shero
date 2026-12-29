"""Sweet & Snacks USA (tenants.SSUS): SMO US's flow exactly - Stripe, Uber, a
day ahead - with its own menu, kitchens, orders and customers, on SMO US's
WhatsApp number, at smo.shero.us/ssus with SMO US's login and tabs.

SMO US's welcome menu hands it the chats that pick it (a button going to
"tenant:ssus"), as SMO India's hands S&S India its own. It uses SMO US's
channel, Stripe and Uber accounts unless its own SSUS_ variables say
otherwise; never SFT, Party Orders, the website feed, the POS or Zoho (until
its own is connected).
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from app.core import tenants
from app.core.config import (HOST_FIELDS, US_HOST_FIELDS, SsusSettings, build_settings, settings,
                             settings_for, tenant_database_url)
from app.services import reply_triggers as rt
from app.services import welcome_menu as wm
from tests.conversation.test_happy_path import bot  # noqa: F401 - the same recorder

TESTER = "917401268091"
SNACKS, ORDER = "Sweet & Snacks", "Single Meal Order"


@pytest.fixture
def ssus_on(monkeypatch):
    """S&S USA set up on this server (SSUS_ENABLED=true, and a database)."""
    monkeypatch.setattr(settings_for(tenants.SSUS), "enabled", True)
    monkeypatch.setattr(settings_for(tenants.SSUS), "database_url", "sqlite+aiosqlite:///:memory:")


# --- what it is -----------------------------------------------------------------------
def test_it_is_a_us_business_on_smo_uss_number_and_site():
    ssus = tenants.SSUS
    assert (ssus.key, ssus.name, ssus.url_prefix, ssus.env_prefix) == \
        ("ssus", "S&S USA", "/ssus", "SSUS_")
    assert ssus.channel_of == "us" and ssus.opt_in
    assert not (ssus.india or ssus.uses_pos or ssus.own_crm or ssus.own_site)
    assert tenants.SNS.own_site                         # S&S India: india.shero.in
    assert tenants.for_path("/ssus/admin/orders") is ssus
    assert tenants.for_path("/ssusx") is tenants.US


def test_its_settings_are_smo_uss_with_its_own_prefix(monkeypatch):
    monkeypatch.setenv("SSUS_TAX_PERCENT", "7")
    monkeypatch.setenv("SSUS_ADMIN_PAGE_ONLY_BOT_REPLY_MODE", "allowlist")
    own = SsusSettings()
    assert (own.currency, own.payment_provider, own.delivery_provider, own.instant_orders) == \
        ("USD", "stripe", "uber", False)                 # a day ahead, like SMO US
    assert (own.order_number_prefix, own.business_name, own.tax_percent, own.bot_reply_mode) == \
        ("SSU", "Shero Sweet & Snacks", 7.0, "allowlist")
    assert own.zoho_required is False and own.default_timezone == "America/New_York"
    # Straight to its own menu: never "Veg or Non-veg?" or the shero.us button,
    # both of which lead to SMO US's website (no sweets and snacks there).
    assert own.ask_veg_first is False and own.straight_to_menu is True
    assert own.show_tab is False                       # no tab on SMO US's dashboard yet
    assert settings_for(tenants.US).straight_to_menu is False                   # unchanged
    assert settings_for(tenants.US).order_number_prefix == "SHO"          # SMO US untouched


def test_a_plain_variable_never_reaches_it_and_it_answers_nobody_at_first(monkeypatch):
    monkeypatch.setenv("TAX_PERCENT", "9")
    monkeypatch.setenv("ADMIN_PAGE_ONLY_BOT_ALLOWED_NUMBERS", "15555550123")
    monkeypatch.setenv("ADMIN_PAGE_ONLY_BOT_REPLY_MODE", "all")
    own = SsusSettings()
    assert own.tax_percent != 9.0
    # Its Bot replies page switches it on: until then a test list, empty.
    assert (own.bot_reply_mode, own.bot_allowed_numbers) == ("allowlist", "")


def test_its_database_is_its_own_file():
    assert tenant_database_url("sqlite+aiosqlite:///./data/shero.db", "ssus") == \
        "sqlite+aiosqlite:///./data/shero_ssus.db"


def test_it_takes_smo_uss_number_stripe_and_uber_unless_set(monkeypatch):
    us = settings_for(tenants.US)
    for name in HOST_FIELDS + US_HOST_FIELDS:
        if isinstance(getattr(us, name), str):
            monkeypatch.setattr(us, name, f"us-{name}")
    monkeypatch.setenv("SSUS_UBER_CUSTOMER_ID", "ssus-own")
    own = build_settings(tenants.SSUS)
    assert own.gallabox_channel_id == "us-gallabox_channel_id"
    assert own.stripe_secret_key == "us-stripe_secret_key"
    assert own.stripe_webhook_secret == "us-stripe_webhook_secret"
    assert own.uber_client_id == "us-uber_client_id"
    assert own.uber_customer_id == "ssus-own"                       # its own wins
    assert own.zoho_refresh_token in ("", None) or own.zoho_refresh_token != us.zoho_refresh_token


def test_s_and_s_india_never_takes_stripe_or_uber(monkeypatch):
    monkeypatch.setattr(settings_for(tenants.DST), "stripe_secret_key", "")
    own = build_settings(tenants.SNS)
    assert own.payment_provider == "razorpay" and own.stripe_secret_key == ""


def test_it_is_off_until_switched_on(ssus_on, monkeypatch):
    blank = build_settings(tenants.SSUS)
    assert not blank.enabled
    assert tenants.SSUS in tenants.enabled()
    monkeypatch.setattr(settings_for(tenants.SSUS), "enabled", False)
    assert tenants.SSUS not in tenants.enabled()


def test_it_has_no_menu_of_its_own_and_answers_every_chat_it_is_handed():
    with tenants.use(tenants.SSUS):
        assert not wm.default().enabled
        assert rt.mode() == rt.ANY and rt.triggers() == []


def test_smo_us_may_send_a_button_to_it_once_it_is_set_up(ssus_on, monkeypatch):
    with tenants.use(tenants.US):
        options = wm.goes_to_options()
        assert options["tenant:ssus"] == "S&S USA (its own bot)"
        assert wm.SFT in options                                      # SMO US keeps SFT
        monkeypatch.setattr(settings_for(tenants.SSUS), "enabled", False)
        assert "tenant:ssus" not in wm.goes_to_options()
    with tenants.use(tenants.DST):
        assert "tenant:ssus" not in wm.goes_to_options()


def test_it_never_claims_a_message_on_the_shared_number(ssus_on, monkeypatch):
    from app.integrations.gallabox import channel
    from app.schemas.inbound import parse_inbound

    monkeypatch.setattr(settings_for(tenants.SSUS), "gallabox_channel_id", "c" * 24)
    event = parse_inbound({"channelId": "c" * 24,
                           "whatsapp": {"from": TESTER, "type": "text", "text": {"body": "hi"}}})
    assert channel.tenant_for(event) is not tenants.SSUS


def test_same_login_and_files_as_smo_us():
    from app.admin.auth import session_cookie

    with tenants.use(tenants.SSUS):
        assert session_cookie() == "shero_admin"                     # SMO US's sign-in
        assert tenants.own_path("/static/css/admin.css") == "/static/css/admin.css"
    with tenants.use(tenants.SNS):
        assert session_cookie() == "shero_admin_sns"                 # unchanged
        assert tenants.own_path("/media/x.jpg") == "/sns/media/x.jpg"


def test_us_nudge_timings_and_shero_usas_dish_switch():
    from app.api.routes import ops
    from app.services.nudges import config as nudges_config

    days = nudges_config._repeat_days(3, 6)
    with tenants.use(tenants.SSUS):
        assert days() == 6
        ops._us_only()                                               # allowed
    with tenants.use(tenants.SNS):
        assert days() == 3
        with pytest.raises(Exception):
            ops._us_only()


def test_no_sft_party_or_website_feed():
    from app.party import config as party_config
    from app.services import notify, website_orders

    with tenants.use(tenants.SSUS):
        assert not party_config.available()
        assert list(notify.areas()) == ["smo"]
        assert not website_orders.enabled()
    with tenants.use(tenants.US):
        assert party_config.available() and "sft" in notify.areas()


async def test_the_scheduler_gives_it_smo_uss_jobs_and_uber_tracking(ssus_on, monkeypatch):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from app.workers import scheduler

    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setattr(AsyncIOScheduler, "start", lambda self, *a, **k: None)
    built = scheduler.start_scheduler()
    monkeypatch.setattr(scheduler, "_scheduler", None)
    ids = {job.id for job in built.get_jobs()}
    for job in ("payment_reminders", "courier_dispatch", "courier_tracking", "nudges",
                "slot_generation", "capi"):
        assert f"ssus_{job}" in ids, job
    for job in ("rider_partner_tracking", "pos_outbox", "crm_outbox", "sft_nudges",
                "party_nudges"):
        assert f"ssus_{job}" not in ids, job


# --- the dashboard ----------------------------------------------------------------------
@pytest.fixture
def admin(session, ssus_on, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.admin import router
    from app.admin.deps import require_admin
    from app.db.models import AdminUser
    from app.db.session import get_session

    monkeypatch.setattr(settings_for(tenants.DST), "database_url", "sqlite+aiosqlite:///:memory:")
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


def test_its_tab_is_off_on_smo_uss_dashboard_and_shows_on_its_own_pages(admin, monkeypatch):
    """Owner, 29 Dec 2026: no S&S USA tab on SMO US's dashboard for now. Its
    dashboard is at /ssus/admin/, where its tab shows (picked);
    SSUS_SHOW_TAB=true puts it beside SMO US."""
    from tests.admin.test_dst_admin import tabs

    def named(html):
        return [(href, name.replace("&amp;", "&"), active) for href, name, active in tabs(html)]

    others = [("/dst/admin/orders", "SMO India", False),
              ("/admin/sft", "Shero Food Training", False), ("/admin/party", "Party Orders", False)]
    assert named(admin.get("/admin/orders").text) == [("/admin/orders", "SMO US", True)] + others
    assert named(admin.get("/dst/admin/orders").text)[1] == ("/dst/admin/orders", "SMO India", True)
    own = admin.get("/ssus/admin/orders")
    assert own.status_code == 200
    assert named(own.text) == [("/admin/orders", "SMO US", False),
                               ("/ssus/admin/orders", "S&S USA", True)] + others
    assert "S&amp;S USA Admin" in own.text or "S&S USA Admin" in own.text

    monkeypatch.setattr(settings_for(tenants.SSUS), "show_tab", True)
    assert named(admin.get("/admin/orders").text) == [
        ("/admin/orders", "SMO US", True), ("/ssus/admin/orders", "S&S USA", False)] + others


def test_every_link_on_its_pages_stays_in_ssus(admin):
    import re

    page = admin.get("/ssus/admin/menu").text
    links = re.findall(r'href="(?:https?://[^/"]+)?(/(?!static/)[^"]*admin[^"]*)"',
                       page.split("data-business-tabs")[0])
    assert len(links) > 10 and all(link.startswith("/ssus/admin") for link in links)


@pytest.mark.parametrize("section", ["", "menu", "orders", "promotions", "loyalty", "nudges",
                                     "kitchens", "payouts", "deliveries", "customers",
                                     "bot-replies", "settings"])
def test_every_smo_us_page_exists_for_it(admin, section):
    assert admin.get(f"/ssus/admin/{section}").status_code == 200


def test_its_sidebar_is_smo_uss_without_all_orders_or_pos(admin):
    from tests.admin.test_sns_admin import sidebar

    us, own = sidebar(admin.get("/admin/").text), sidebar(admin.get("/ssus/admin/").text)
    assert [x for x in us if x not in own] == ["All orders"]
    assert "Shero POS" not in own and "Uber queue" in own


# --- the hand-over on SMO US's number ----------------------------------------------------
MENU = wm.Menu(enabled=True, text="Hi!", buttons=(
    wm.MenuButton("Party Order", wm.GALLABOX), wm.MenuButton(SNACKS, "tenant:ssus"),
    wm.MenuButton(ORDER, rt.WHATSAPP)))


@pytest.fixture
async def chat(session, ssus_on, monkeypatch):
    """SMO US's webhook, with its menu sending Sweet & Snacks to S&S USA. What
    it hands over is recorded instead of answered."""
    from app.api.routes import webhooks_gallabox
    from app.integrations.gallabox.sender import use_sender
    from tests.conversation.test_happy_path import FakeGallabox

    handed: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(settings_for(tenants.SSUS), "bot_reply_mode", "")

    async def hand_over(owner, event, *, fresh_start):
        handed.append((owner.key, event.text or event.reply_title or "", fresh_start))
        return {"status": "ok", "business": owner.key}

    async def no_route(session, event):
        return None

    monkeypatch.setattr(webhooks_gallabox, "verify_gallabox_token", lambda t: True)
    monkeypatch.setattr(webhooks_gallabox, "_hand_over", hand_over)
    monkeypatch.setattr(webhooks_gallabox.sft, "route", no_route)
    monkeypatch.setattr(webhooks_gallabox.party_router, "route", no_route)
    us = settings_for(tenants.US)
    for name, value in (("bot_reply_mode", ""), ("bot_allowed_numbers", ""),
                        ("bot_reply_trigger", rt.ANY), ("ask_customer_email", "off"),
                        ("gallabox_channel_id", ""), ("whatsapp_business_number", ""),
                        ("bot_welcome_menu", wm.dump(MENU))):
        monkeypatch.setattr(us, name, value)
    fake, count = FakeGallabox(), iter(range(1, 1000))

    async def send(message: str | None = None, *, pick: str | None = None) -> list:
        whatsapp = ({"type": "interactive", "interactive": {"list_reply": {"id": pick, "title": pick}}}
                    if pick else {"type": "text", "text": {"body": message}})

        class FakeRequest:
            headers: dict = {}

            async def json(self):
                return {"whatsapp": {"from": TESTER, "id": f"wamid.{next(count)}", **whatsapp}}

        before = len(fake.sent)
        with tenants.use(tenants.US), use_sender(fake):
            await webhooks_gallabox.gallabox_webhook(
                FakeRequest(), session=session, authorization="t",
                x_gallabox_token=None, x_webhook_secret=None, token=None)
        return fake.sent[before:]

    send.handed = handed
    return send


async def test_the_pick_and_later_messages_go_to_ssus(chat):
    menu = await chat("hi")
    assert menu                                                        # SMO US's menu
    await asyncio.sleep(0.05)
    assert await chat(pick=SNACKS) == []
    assert chat.handed == [("ssus", SNACKS, True)]
    assert await chat("Asha") == []
    assert chat.handed[-1] == ("ssus", "Asha", False)


async def test_only_its_test_numbers_are_handed_over(chat, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.SSUS), "bot_reply_mode", "allowlist")
    monkeypatch.setattr(settings_for(tenants.SSUS), "bot_allowed_numbers", "15555550123")
    await chat("hi")
    await asyncio.sleep(0.05)
    await chat(pick=SNACKS)
    assert chat.handed == []                                           # the team's, as before
    monkeypatch.setattr(settings_for(tenants.SSUS), "bot_allowed_numbers", TESTER)
    await chat(pick=SNACKS)
    assert chat.handed == [("ssus", SNACKS, True)]


# --- payments on SMO US's Stripe account -------------------------------------------------
async def test_stripe_finds_its_orders_through_smo_uss_webhook(ssus_on, monkeypatch):
    from app.api.routes import webhooks_stripe

    seen: list[str] = []

    async def for_order(session, event_type, obj):
        seen.append(tenants.current().key)
        if tenants.current() is tenants.SSUS:
            return {"status": "ok", "type": event_type}
        return {"status": "ignored", "reason": "order not found"}

    class FakeSession:
        pass

    class FakeScope:
        async def __aenter__(self):
            return FakeSession()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(webhooks_stripe, "verify_webhook", lambda payload, sig: {
        "type": "checkout.session.completed", "id": "evt_1",
        "data": {"object": {"object": "checkout.session", "metadata": {"order_number": "SSU-1"}}}})
    monkeypatch.setattr(webhooks_stripe, "_for_order", for_order)
    monkeypatch.setattr(webhooks_stripe, "session_scope", lambda: FakeScope())
    monkeypatch.setattr(settings_for(tenants.US), "stripe_secret_key", "sk_same")
    monkeypatch.setattr(settings_for(tenants.SSUS), "stripe_secret_key", "sk_same")

    class FakeRequest:
        async def body(self):
            return b"{}"

    with tenants.use(tenants.US):
        result = await webhooks_stripe.stripe_webhook(FakeRequest(), session=FakeSession(),
                                                      stripe_signature="sig")
    assert result == {"status": "ok", "type": "checkout.session.completed", "business": "ssus"}
    assert seen == ["us", "ssus"]

    seen.clear()
    monkeypatch.setattr(settings_for(tenants.SSUS), "stripe_secret_key", "sk_its_own")
    with tenants.use(tenants.US):
        result = await webhooks_stripe.stripe_webhook(FakeRequest(), session=FakeSession(),
                                                      stripe_signature="sig")
    assert result["reason"] == "order not found" and seen == ["us"]   # another account


# --- an order, as SMO US takes one ------------------------------------------------------
async def test_it_takes_an_order_exactly_as_smo_us_does(session, outlet, menu, bot, ssus_on,
                                                        monkeypatch):
    """Sign-up, a dish, Uber's quote, a slot, then a Stripe link for an SSU-
    order whose pages are S&S USA's own (/ssus)."""
    from app.services import payments
    from app.services.conversation.engine import handle_event
    from app.services.orders import get_latest_for_customer
    from tests.conversation import test_happy_path as walk

    own = settings_for(tenants.SSUS)
    monkeypatch.setattr(own, "order_mode", "chat")
    monkeypatch.setattr(own, "public_base_url", "https://smo.shero.us/ssus")
    asked: list[dict] = []
    stripe = payments.checkout.create_checkout_session

    async def checkout(**kwargs):
        asked.append(kwargs)
        return await stripe(**kwargs)

    monkeypatch.setattr(payments.checkout, "create_checkout_session", checkout)
    with tenants.use(tenants.SSUS):
        await walk._sign_up(session, bot)
        # Straight to its menu: no Veg or Non-veg, no shero.us button.
        titles = [t for _, t in bot.rows()]
        assert "Chettinad" in titles and not any(m.kind == "cta_url" for m in bot.sent)
        await handle_event(session, walk.reply("cuisine:chettinad"))
        await handle_event(session, walk.reply(bot.row_id("cat:")))
        await handle_event(session, walk.reply(f"item:{walk.DRUMSTICK}"))
        await handle_event(session, walk.text("2"))
        await handle_event(session, walk.reply("cart:checkout"))
        await handle_event(session, walk.pin(*walk.NEARBY))
        for words in ("12 Maple Street, Edison", "Apt 4B", "skip", "same"):
            await handle_event(session, walk.text(words))
        await handle_event(session, walk.reply(bot.row_id("slot:")))
        assert "*Total: $32.19*" in bot.last().body                  # Uber's fee in
        await handle_event(session, walk.reply("summary:confirm"))
        customer, _ = await walk._state(session)
        order = await get_latest_for_customer(session, customer.id)
    assert order.order_number.startswith("SSU-")
    assert order.stripe_session_id == "cs_test_123" and order.total == Decimal("32.19")
    assert bot.last().payload["button_value"] == order.order_number
    # Stripe's return pages come from its own address (/ssus/pay/success/...).
    assert [(a["order_number"], a["currency"]) for a in asked] == [(order.order_number, "USD")]


async def test_its_web_menu_link_is_its_own(session, outlet, menu, bot, ssus_on, monkeypatch):
    """The default ordering (ORDER_MODE=web, as SMO US). The approved menu_link
    template carries only the link's token (its button's address is SMO US's,
    which sends S&S USA's customers on: below); without it, a link message to
    its own menu page."""
    from app.integrations.gallabox import template_status
    from app.integrations.gallabox import templates as tpl
    from app.services import order_link
    from tests.conversation import test_happy_path as walk

    own = settings_for(tenants.SSUS)
    monkeypatch.setattr(own, "order_mode", "web")
    monkeypatch.setattr(own, "admin_session_secret", "test-signing-secret")
    monkeypatch.setattr(own, "public_base_url", "https://smo.shero.us/ssus")
    with tenants.use(tenants.SSUS):
        await walk._sign_up(session, bot)
        customer, _ = await walk._state(session)
        token = order_link.link_suffix(customer.id)
    sent = bot.last()
    assert (sent.kind, sent.body, sent.payload["button_value"]) == \
        ("template", tpl.MENU_LINK.name, token)

    async def not_approved(name):
        return False

    monkeypatch.setattr(template_status, "is_approved", not_approved)
    with tenants.use(tenants.SSUS):
        await walk.handle_event(session, walk.text("menu"))
    sent = bot.last()
    assert sent.kind == "cta_url"
    assert sent.payload["url"].startswith("https://smo.shero.us/ssus/order/")


# --- SMO US's template buttons, for its orders ------------------------------------------
@pytest.fixture
def site(session, ssus_on):
    """The customer pages, as smo.shero.us serves them."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.routes import order_web, pay, receipts
    from app.db.session import get_session

    app = FastAPI()
    for router in (pay.router, order_web.router, receipts.router):
        app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app, follow_redirects=False)


def test_pay_now_on_smo_uss_button_opens_its_own_pay_page(site, monkeypatch):
    """SMO US's approved templates have https://smo.shero.us/pay/{{1}} fixed in
    their Pay Now button: an SSU- order there goes on to /ssus/pay/."""
    for number in ("SSU-261229-AB12C", "SSU-261229-AB12C-T1"):
        r = site.get(f"/pay/{number}")
        assert (r.status_code, r.headers["location"]) == (302, f"/ssus/pay/{number}")
    assert site.get("/pay/SHO-261229-AB12C").status_code == 404           # SMO US's own
    assert site.get("/ssus/pay/SSU-261229-AB12C").status_code == 404      # no loop
    monkeypatch.setattr(settings_for(tenants.SSUS), "enabled", False)
    assert site.get("/pay/SSU-261229-AB12C").status_code == 404


def test_the_invoice_button_opens_its_own_invoice(site, monkeypatch):
    from app.services import receipts

    monkeypatch.setattr(settings_for(tenants.US), "admin_session_secret", "s3cret")
    monkeypatch.setattr(settings_for(tenants.SSUS), "admin_session_secret", "s3cret")
    with tenants.use(tenants.SSUS):
        token = receipts.build_token("SSU-261229-AB12C")
    r = site.get(f"/receipt/{token}")
    assert (r.status_code, r.headers["location"]) == (302, f"/ssus/receipt/{token}")
    with tenants.use(tenants.US):
        mine = receipts.build_token("SHO-261229-AB12C")
    assert site.get(f"/receipt/{mine}").status_code == 404


async def test_view_menu_opens_its_own_menu_for_its_customer(site, monkeypatch):
    import uuid

    from app.services import guest_links, order_link

    monkeypatch.setattr(settings_for(tenants.US), "admin_session_secret", "s3cret")
    monkeypatch.setattr(settings_for(tenants.SSUS), "admin_session_secret", "s3cret")
    theirs = uuid.uuid4()

    async def owner(customer_id):
        return tenants.SSUS if customer_id == theirs else None

    monkeypatch.setattr(guest_links, "owner_of_customer", owner)
    with tenants.use(tenants.SSUS):
        token = order_link.build_token(theirs)
    for page in ("", "/location"):
        r = site.get(f"/order/{token}{page}")
        assert (r.status_code, r.headers["location"]) == (302, f"/ssus/order/{token}{page}")
    with tenants.use(tenants.US):
        stranger = order_link.build_token(uuid.uuid4())
    assert site.get(f"/order/{stranger}").status_code == 410                # expired page


async def test_a_customer_is_looked_for_in_its_database(session, ssus_on, monkeypatch):
    import uuid
    from contextlib import asynccontextmanager

    from app.db.models import Customer
    from app.services import guest_links

    customer = Customer(whatsapp_number="15555550123", name="Asha")
    session.add(customer)
    await session.flush()
    looked_in: list[str] = []

    @asynccontextmanager
    async def own_session():
        looked_in.append(tenants.current().key)
        yield session

    monkeypatch.setattr(guest_links, "session_scope", own_session)
    with tenants.use(tenants.US):
        assert await guest_links.owner_of_customer(customer.id) is tenants.SSUS
        assert await guest_links.owner_of_customer(uuid.uuid4()) is None
        assert await guest_links.owner_of_customer(None) is None
    assert looked_in == ["ssus", "ssus"]
    with tenants.use(tenants.DST):                       # S&S India has its own site
        assert await guest_links.owner_of_customer(customer.id) is None
