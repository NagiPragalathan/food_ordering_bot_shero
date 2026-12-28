"""Sweet & Snacks India (tenants.SNS): SMO India's flow with its own menu,
kitchens, orders and customers, on SMO India's WhatsApp number.

SMO India's welcome menu hands it the chats that pick it (a button going to
"tenant:sns"); every later message goes to it until a trigger or a menu pick
brings the customer back to SMO India. It uses SMO India's channel, Razorpay,
Shiprocket and Shadowfax accounts unless its own SNS_ variables say otherwise,
and never the Shero POS or the DST CRM.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.core import tenants
from app.core.config import (HOST_FIELDS, DstSettings, SnsSettings, build_settings, settings,
                             settings_for, tenant_database_url)
from app.services import reply_triggers as rt
from app.services import welcome_menu as wm

TESTER = "917401268091"
SNACKS, ORDER = "Sweets & Snacks", "Hungry Now? Order Food"


@pytest.fixture
def sns_on(monkeypatch):
    """S&S India set up on this server (SNS_ENABLED=true, and a database: in a
    test the shared one is in memory, so there is no file beside it)."""
    monkeypatch.setattr(settings_for(tenants.SNS), "enabled", True)
    monkeypatch.setattr(settings_for(tenants.SNS), "database_url", "sqlite+aiosqlite:///:memory:")


# --- what it is -----------------------------------------------------------------------
def test_it_is_an_indian_business_on_smo_indias_number_without_pos_or_crm():
    sns = tenants.SNS
    assert (sns.key, sns.url_prefix, sns.env_prefix) == ("sns", "/sns", "SNS_")
    assert sns.india and sns.channel_of == "dst" and sns.opt_in
    assert not sns.uses_pos and not sns.own_crm
    assert tenants.DST.uses_pos and tenants.DST.own_crm and tenants.DST.india
    assert tenants.for_path("/sns/admin/orders") is sns
    assert tenants.for_path("/sns") is sns and tenants.for_path("/snsx") is tenants.US


def test_its_settings_are_smo_indias_with_its_own_prefix(monkeypatch):
    monkeypatch.setenv("SNS_TAX_PERCENT", "12")
    monkeypatch.setenv("SNS_ADMIN_PAGE_ONLY_BOT_REPLY_MODE", "everyone")
    own, dst = SnsSettings(), DstSettings()
    assert (own.currency, own.payment_provider, own.delivery_provider, own.instant_orders) == \
        ("INR", "razorpay", "own", False)        # a day ahead, like Shero US (below)
    assert (own.template_prefix, own.order_number_prefix, own.tax_percent, own.bot_reply_mode) == \
        ("dst_", "SNS", 12.0, "everyone")       # SMO India's approved templates
    # SMO India's own are untouched.
    assert (dst.template_prefix, dst.order_number_prefix, dst.tax_percent) == ("dst_", "DST", 5.0)
    assert dst.bot_reply_mode == "allowlist"
    assert set(DstSettings.model_fields) == set(SnsSettings.model_fields)


def test_its_database_is_its_own_file():
    assert tenant_database_url("sqlite+aiosqlite:///./data/shero.db", "sns") == \
        "sqlite+aiosqlite:///./data/shero_sns.db"


def test_it_takes_smo_indias_channel_and_accounts_unless_set(monkeypatch):
    dst = settings_for(tenants.DST)
    for name in HOST_FIELDS:
        if isinstance(getattr(dst, name), str):
            monkeypatch.setattr(dst, name, f"dst-{name}")
    monkeypatch.setenv("SNS_RAZORPAY_KEY_ID", "rzp_sns_own")
    own = build_settings(tenants.SNS)
    assert own.gallabox_channel_id == "dst-gallabox_channel_id"
    assert own.shiprocket_email == "dst-shiprocket_email"
    assert own.razorpay_key_id == "rzp_sns_own"                     # its own wins


def test_it_is_off_until_switched_on(sns_on, monkeypatch):
    blank = build_settings(tenants.SNS)                 # nothing in .env: off
    assert not blank.enabled and blank.database_url == ""
    monkeypatch.setenv("SNS_DATABASE_URL", "sqlite+aiosqlite:///./data/sns.db")
    assert build_settings(tenants.SNS).enabled          # its own database: on
    assert tenants.SNS in tenants.enabled()
    monkeypatch.setattr(settings_for(tenants.SNS), "enabled", False)
    assert tenants.SNS not in tenants.enabled()


def test_it_never_claims_a_message_on_the_shared_number(sns_on, monkeypatch):
    from app.integrations.gallabox import channel
    from app.schemas.inbound import parse_inbound

    monkeypatch.setattr(settings_for(tenants.SNS), "gallabox_channel_id", "c" * 24)
    event = parse_inbound({"channelId": "c" * 24,
                           "whatsapp": {"from": TESTER, "type": "text", "text": {"body": "hi"}}})
    assert channel.tenant_for(event) is not tenants.SNS


def test_it_has_no_menu_of_its_own_and_answers_every_chat_it_is_handed():
    with tenants.use(tenants.SNS):
        assert not wm.default().enabled
        assert rt.mode() == rt.ANY and rt.triggers() == []
    with tenants.use(tenants.DST):
        assert wm.default().enabled and rt.mode() == rt.KEYWORDS        # unchanged


def test_smo_india_may_send_a_button_to_it_once_it_is_set_up(sns_on, monkeypatch):
    with tenants.use(tenants.DST):
        assert wm.goes_to_options()["tenant:sns"] == "S&S India (its own bot)"
        monkeypatch.setattr(settings_for(tenants.SNS), "enabled", False)
        assert "tenant:sns" not in wm.goes_to_options()
    with tenants.use(tenants.US):
        assert not any(k.startswith(wm.TENANT) for k in wm.goes_to_options())
    button = wm.MenuButton(SNACKS, "tenant:sns")
    assert button.to_tenant == "sns" and button.to_gallabox            # SMO India keeps out


def test_jobs_and_pages_follow_the_flags():
    india = {t.key for t in tenants.ALL if t.india}
    pos = {t.key for t in tenants.ALL if t.uses_pos}
    crm = {t.key for t in tenants.ALL if t.own_crm}
    assert india == {"dst", "sns"} and pos == {"dst"} and crm == {"dst"}
    from app.api.routes.integration import CRM_BUSINESSES
    from app.services.ops_webhooks import CUSTOMER_EVENTS_FOR

    assert CRM_BUSINESSES == CUSTOMER_EVENTS_FOR == frozenset({"dst"})


async def test_the_scheduler_gives_it_india_jobs_but_never_the_pos(sns_on, monkeypatch):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from app.workers import scheduler

    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setattr(AsyncIOScheduler, "start", lambda self, *a, **k: None)
    built = scheduler.start_scheduler()
    monkeypatch.setattr(scheduler, "_scheduler", None)
    ids = {job.id for job in built.get_jobs()}
    assert "sns_rider_partner_tracking" in ids and "sns_pos_outbox" not in ids
    assert "sns_crm_outbox" not in ids


# --- the hand-over on SMO India's number ------------------------------------------------
MENU = wm.Menu(enabled=True, text=wm.DST_TEXT, numbers=(TESTER,), buttons=(
    wm.MenuButton("Party Order", wm.GALLABOX), wm.MenuButton("Food Subscription", wm.GALLABOX),
    wm.MenuButton(SNACKS, "tenant:sns"), wm.MenuButton(ORDER, rt.WHATSAPP)))


@pytest.fixture
async def chat(session, sns_on, monkeypatch):
    """SMO India's webhook, with its menu sending Sweets & Snacks to S&S India.
    What it hands over is recorded instead of answered (S&S India's side is
    tested on its own below)."""
    from app.api.routes import webhooks_gallabox
    from app.integrations.gallabox.sender import use_sender
    from tests.conversation.test_happy_path import FakeGallabox

    handed: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(settings_for(tenants.SNS), "bot_reply_mode", "")

    async def hand_over(owner, event, *, fresh_start):
        handed.append((owner.key, event.text or event.reply_title or "", fresh_start))
        return {"status": "ok", "business": owner.key}

    monkeypatch.setattr(webhooks_gallabox, "verify_gallabox_token", lambda t: True)
    monkeypatch.setattr(webhooks_gallabox, "_hand_over", hand_over)
    dst = settings_for(tenants.DST)
    for name, value in (("bot_reply_mode", ""), ("bot_allowed_numbers", ""),
                        ("bot_reply_trigger", rt.ANY), ("ask_customer_email", "off"),
                        ("gallabox_channel_id", ""), ("whatsapp_business_number", ""),
                        ("bot_trigger_keywords", rt.dump([rt.Trigger(ORDER, rt.CONTAINS,
                                                                     rt.WHATSAPP)])),
                        ("bot_welcome_menu", wm.dump(MENU))):
        monkeypatch.setattr(dst, name, value)
    fake, count = FakeGallabox(), iter(range(1, 1000))

    async def send(message: str | None = None, *, pick: str | None = None) -> list:
        whatsapp = ({"type": "interactive", "interactive": {"list_reply": {"id": pick, "title": pick}}}
                    if pick else {"type": "text", "text": {"body": message}})

        class FakeRequest:
            headers: dict = {}

            async def json(self):
                return {"whatsapp": {"from": TESTER, "id": f"wamid.{next(count)}", **whatsapp}}

        before = len(fake.sent)
        with tenants.use(tenants.DST), use_sender(fake):
            await webhooks_gallabox.gallabox_webhook(
                FakeRequest(), session=session, authorization="t",
                x_gallabox_token=None, x_webhook_secret=None, token=None)
        return fake.sent[before:]

    send.handed = handed
    return send


async def test_the_pick_and_every_later_message_go_to_sns_until_ordering_food(chat):
    menu = await chat("hi")
    assert [m.kind for m in menu] == ["list"]                       # SMO India's own list
    await asyncio.sleep(0.05)
    assert await chat(pick=SNACKS) == []                            # SMO India says nothing
    assert chat.handed == [("sns", SNACKS, True)]                   # a fresh start there
    assert await chat("Asha") == []
    assert chat.handed[-1] == ("sns", "Asha", False)
    replies = await chat(ORDER)                                     # back to SMO India
    assert replies and len(chat.handed) == 2
    await chat("Ravi")
    assert len(chat.handed) == 2                                    # SMO India's again


async def test_typing_snacks_hands_over_too(chat):
    await chat("hi")
    await asyncio.sleep(0.05)
    await chat("I want sweets and snacks")
    assert chat.handed and chat.handed[0][0] == "sns" and chat.handed[0][2] is True


async def test_only_the_numbers_sns_answers_are_handed_over(chat, monkeypatch):
    """SMO India's menu goes to everyone; S&S India answers its test number
    only. Anyone else tapping Sweets & Snacks keeps the Gallabox flow."""
    monkeypatch.setattr(settings_for(tenants.SNS), "bot_reply_mode", "allowlist")
    monkeypatch.setattr(settings_for(tenants.SNS), "bot_allowed_numbers", "919999999999")
    await chat("hi")
    await asyncio.sleep(0.05)
    assert await chat(pick=SNACKS) == []
    assert await chat("Asha") == [] and chat.handed == []          # the flow's, as before
    monkeypatch.setattr(settings_for(tenants.SNS), "bot_allowed_numbers", TESTER)
    await chat(pick=SNACKS)
    assert chat.handed == [("sns", SNACKS, True)]


async def test_nothing_is_handed_while_sns_is_off(chat, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.SNS), "enabled", False)
    await chat("hi")
    await asyncio.sleep(0.05)
    await chat(pick=SNACKS)
    assert chat.handed == []


async def test_sns_answers_what_it_is_handed_as_itself(session, sns_on, monkeypatch):
    from app.api.routes import webhooks_gallabox
    from app.schemas.inbound import parse_inbound

    seen = []

    @asynccontextmanager
    async def own_session():
        yield session

    async def handle_event(s, event, *, fresh_start, reply, claimed):
        seen.append((tenants.current().key, fresh_start, reply, claimed))
        return True

    monkeypatch.setattr(webhooks_gallabox, "session_scope", own_session)
    monkeypatch.setattr(webhooks_gallabox, "handle_event", handle_event)
    monkeypatch.setattr(settings_for(tenants.SNS), "bot_reply_mode", "")
    event = parse_inbound({"whatsapp": {"from": TESTER, "id": "wamid.1", "type": "text",
                                        "text": {"body": SNACKS}}})
    with tenants.use(tenants.DST):
        result = await webhooks_gallabox._hand_over(tenants.SNS, event, fresh_start=True)
        again = await webhooks_gallabox._hand_over(tenants.SNS, event, fresh_start=True)
    assert result == {"status": "ok", "business": "sns"}
    assert seen == [("sns", True, rt.WHATSAPP, True)]
    assert again["reason"] == "duplicate"                            # Gallabox's resend


async def test_sns_test_mode_answers_only_its_test_numbers(session, sns_on, monkeypatch):
    from app.api.routes import webhooks_gallabox
    from app.schemas.inbound import parse_inbound

    @asynccontextmanager
    async def own_session():
        yield session

    monkeypatch.setattr(webhooks_gallabox, "session_scope", own_session)
    monkeypatch.setattr(settings_for(tenants.SNS), "bot_reply_mode", "allowlist")
    monkeypatch.setattr(settings_for(tenants.SNS), "bot_allowed_numbers", "919999999999")
    event = parse_inbound({"whatsapp": {"from": TESTER, "id": "wamid.2", "type": "text",
                                        "text": {"body": "hi"}}})
    result = await webhooks_gallabox._hand_over(tenants.SNS, event, fresh_start=False)
    assert result["reason"] == "sender not whitelisted"


# --- its bot: SMO India's own steps ---------------------------------------------------
async def _handed_chat(session, fake, monkeypatch, *messages: str) -> None:
    """Messages handed over by SMO India, answered by S&S India's real bot."""
    from app.api.routes import webhooks_gallabox
    from app.integrations.gallabox.sender import use_sender
    from app.schemas.inbound import parse_inbound

    @asynccontextmanager
    async def own_session():
        yield session

    monkeypatch.setattr(webhooks_gallabox, "session_scope", own_session)
    monkeypatch.setattr(settings_for(tenants.SNS), "bot_reply_mode", "")
    for count, message in enumerate(messages, start=1):
        event = parse_inbound({"whatsapp": {"from": TESTER, "id": f"wamid.sns{count}",
                                            "type": "text", "text": {"body": message}}})
        with tenants.use(tenants.DST), use_sender(fake):
            await webhooks_gallabox._hand_over(tenants.SNS, event, fresh_start=count == 1)


async def test_its_web_ordering_sends_its_own_menu_link(session, outlet, menu, sns_on,
                                                        monkeypatch):
    from app.integrations.gallabox import template_status
    from tests.conversation.test_happy_path import FakeGallabox

    async def not_approved(name):
        return False

    monkeypatch.setattr(settings_for(tenants.SNS), "order_mode", "web")
    # The order link is signed with the admin session secret (shared with Shero US).
    monkeypatch.setattr(settings_for(tenants.SNS), "admin_session_secret", "test-secret")
    monkeypatch.setattr(settings_for(tenants.SNS), "ask_customer_email", "off")
    monkeypatch.setattr(template_status, "is_approved", not_approved)
    fake = FakeGallabox()
    await _handed_chat(session, fake, monkeypatch, SNACKS, "Asha Menon")
    last = fake.last()
    assert last.kind == "cta_url" and last.payload["label"] == "View Menu"
    assert "/sns/order/" in last.payload["url"]                     # its own order page


async def test_its_chat_ordering_asks_smo_indias_questions(session, outlet, menu, sns_on,
                                                            monkeypatch):
    from tests.conversation.test_happy_path import FakeGallabox

    for tenant in (tenants.DST, tenants.SNS):
        monkeypatch.setattr(settings_for(tenant), "order_mode", "chat")
        monkeypatch.setattr(settings_for(tenant), "ask_customer_email", "off")
    fake = FakeGallabox()
    await _handed_chat(session, fake, monkeypatch, SNACKS, "Asha Menon")
    last = fake.last()
    assert last.kind == "list" and last.body == "Which cuisine would you like today?"


async def test_its_orders_are_numbered_sns(session):
    from app.services.orders import allocate_order_number

    with tenants.use(tenants.SNS):
        assert (await allocate_order_number(session)).startswith("SNS-")


# --- its pages ask for their files under /sns ------------------------------------------------
def test_its_pages_ask_for_files_under_its_own_prefix():
    """india.shero.in's root is the Shero-India app: /media/x.jpg there is a 404."""
    from app.templating import static_url

    with tenants.use(tenants.SNS):
        assert tenants.own_path("/media/abc.jpg") == "/sns/media/abc.jpg"
        assert tenants.own_path("/media/thumb/abc.jpg") == "/sns/media/thumb/abc.jpg"
        assert tenants.own_path("/sns/media/abc.jpg") == "/sns/media/abc.jpg"  # never twice
        assert tenants.own_path("https://cdn.example/x.jpg") == "https://cdn.example/x.jpg"
        assert tenants.own_path("") == ""
        assert static_url("css/order.css").startswith("/sns/static/css/order.css?v=")
    for tenant in (tenants.US, tenants.DST):  # served where the root is theirs: unchanged
        with tenants.use(tenant):
            assert tenants.own_path("/media/abc.jpg") == "/media/abc.jpg"
            assert static_url("css/order.css").startswith("/static/css/order.css?v=")


def test_it_delivers_a_day_ahead_like_shero_us(monkeypatch):
    """Owner, 28 Dec 2026: S&S delivers only 24 hours after ordering, as Shero
    US does: no "Now", and no slot - so no date in the picker - before then.
    SMO India keeps its orders for now."""
    from datetime import datetime, timedelta, timezone
    from app.services import slots
    assert SnsSettings().instant_orders is False and DstSettings().instant_orders is True
    monkeypatch.setenv("SNS_INSTANT_ORDERS", "true")
    assert SnsSettings().instant_orders is True                     # still a switch in .env
    monkeypatch.delenv("SNS_INSTANT_ORDERS")
    now = datetime(2026, 12, 28, 10, tzinfo=timezone.utc)
    with tenants.use(tenants.SNS):
        monkeypatch.setattr(settings_for(tenants.SNS), "instant_orders", False)
        monkeypatch.setattr(settings_for(tenants.SNS), "slot_min_lead_hours", 24.0)
        assert not slots.instant()
        assert slots.earliest_bookable(now) == now + timedelta(hours=24)
        assert not slots.is_bookable(now + timedelta(hours=23), now + timedelta(hours=24), now)
        assert slots.is_bookable(now + timedelta(hours=24), now + timedelta(hours=25), now)
