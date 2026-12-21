"""Shared bits of the Party Orders tests: a recorder in place of Gallabox, a
customer's messages, a small menu, and Party Orders switched on."""

from __future__ import annotations

import itertools
from decimal import Decimal

import pytest
import pytest_asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin.deps import require_admin
from app.api.routes import webhooks_razorpay
from app.core import tenants
from app.core.config import settings_for
from app.db.models import AdminUser, Category, Cuisine, MenuItem, Outlet
from app.db.session import get_session
from app.integrations.gallabox.sender import use_sender
from app.admin import router as admin_router
from app.party import config, flow, orders
from app.party import web as party_web
from app.schemas.inbound import InboundEvent, InboundKind

NUMBER = "919876500001"
_ids = itertools.count()


class Recorder:
    """What Party Orders would have sent on WhatsApp, as (kind, body, extra, to)."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, object, str]] = []

    async def send_text(self, to, body, name=None):
        self.sent.append(("text", body, None, to))

    async def send_buttons(self, to, body, buttons, header=None, footer=None):
        self.sent.append(("buttons", body, [(b.id, b.title) for b in buttons], to))

    async def send_cta_url(self, to, body, *, url, display_text, header=None, footer=None):
        self.sent.append(("link", body, (url, display_text), to))

    async def handover_to_agent(self, to, note=None):
        self.sent.append(("handover", note or "", None, to))

    async def send_template_only(self, to, spec, *values, button_value=None):
        self.sent.append(("template", spec.name, tuple(values), to))

    def to_customer(self, number: str = NUMBER):
        return [s for s in self.sent if s[3] == number and s[0] != "handover"]

    def last(self, number: str = NUMBER):
        shown = self.to_customer(number)
        assert shown, "nothing was sent"
        return shown[-1][:3]

    def bodies(self, number: str = NUMBER) -> list[str]:
        return [s[1] for s in self.to_customer(number)]

    def buttons(self) -> list[str]:
        for kind, _, extra, _ in reversed(self.sent):
            if kind == "buttons":
                return [title for _, title in extra]
        return []

    def kinds(self) -> list[str]:
        return [s[0] for s in self.sent]

    def clear(self) -> None:
        self.sent.clear()


@pytest.fixture(autouse=True)
def _party_settings_fresh():
    """Party Orders' settings are cached per process; one test's Live setting
    must never answer another test's WhatsApp message. The party menu too:
    one test's menu must never be another's."""
    from app.party import menu as party_menu

    config.clear_cache()
    party_menu.clear_cache()
    yield
    config.clear_cache()
    party_menu.clear_cache()


@pytest.fixture(autouse=True)
def templates_on_the_number(monkeypatch):
    """The approved templates on the business's number, as wa_templates.live
    returns them: none, unless a test approves some (never Gallabox)."""
    from app.party import wa_templates

    approved: dict[str, dict] = {}

    async def live(*, fresh=False):
        return approved
    monkeypatch.setattr(wa_templates, "live", live)
    return approved


def approve(approved: dict, name: str, body: str) -> None:
    """`name` approved on the number with this text."""
    approved[name] = {"status": "approved", "body": body, "usable": True, "problem": ""}


@pytest.fixture(autouse=True)
def india(monkeypatch):
    """Party Orders as the India business's: rupees, PIN codes, 5% GST,
    Razorpay. On smo.shero.us party orders run for SMO US only
    (config.available); these tests lift that, to check the module's own
    logic with India's settings. tests/party/test_us.py runs it as SMO US."""
    monkeypatch.setattr(config, "available", lambda: True)
    own = settings_for(tenants.DST)
    monkeypatch.setattr(own, "public_base_url", "https://bot.example/dst")
    monkeypatch.setattr(own, "tax_percent", 5.0)

    async def nowhere(postal_code, country=None):
        return None            # no map lookups: the test kitchen delivers by PIN code list
    from app.services import kitchen as kitchen_service
    monkeypatch.setattr(kitchen_service, "geocode_postal_code", nowhere)
    # ...nor for the party page's map: a pin stands as given, a search and
    # the address at a pin find nothing, unless a test says otherwise.
    from app.party import web as party_web_module
    from app.services import delivery_address

    async def nothing(*args, **kwargs):
        return None
    monkeypatch.setattr(delivery_address, "geocode_postal_code", nowhere)
    monkeypatch.setattr(delivery_address, "geocode_address", nothing)
    monkeypatch.setattr(party_web_module, "reverse_geocode", nothing)
    monkeypatch.setattr(party_web_module, "geocode_address", nothing)
    with tenants.use(tenants.DST):
        yield own


@pytest.fixture
def razorpay_keys(india, monkeypatch):
    """The business has Razorpay keys: real customers can pay."""
    monkeypatch.setattr(india, "razorpay_key_id", "rzp_test_abc123")
    monkeypatch.setattr(india, "razorpay_key_secret", "key_secret_xyz")
    monkeypatch.setattr(india, "razorpay_webhook_secret", "hook_secret")
    return india


@pytest.fixture
def client(session):
    """The party page, the pay page, Razorpay's webhook and the admin page,
    as India's (/dst/...)."""
    app = FastAPI()
    app.include_router(party_web.router)
    app.include_router(webhooks_razorpay.router)
    app.include_router(admin_router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


@pytest_asyncio.fixture
async def kitchen(session):
    """A Chennai kitchen that delivers to PIN codes 600001 and 600002."""
    record = Outlet(
        code="CHN1", name="Shero Anna Nagar", address_line1="12 2nd Avenue", city="Chennai",
        state="TN", postal_code="600040", country="IN", latitude=13.0850, longitude=80.2101,
        delivery_radius_km=8.0, cuisines=[], timezone="Asia/Kolkata", slot_capacity=5,
        slot_length_minutes=60, is_primary=True, service_area_mode="zips",
        service_zips=["600001", "600002"],
        operating_hours={day: [["09:00", "21:00"]]
                         for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})
    session.add(record)
    await session.flush()
    return record


@pytest.fixture
def rec():
    recorder = Recorder()
    with use_sender(recorder):
        yield recorder


@pytest_asyncio.fixture
async def cfg(session):
    """Party Orders in Test mode for NUMBER (so it pays with a test payment)."""
    return await config.save(session, {"mode": "test", "test_numbers": [NUMBER]}, "test@shero")


@pytest_asyncio.fixture
async def dishes(session):
    """A small party menu: two cuisines, three dishes."""
    made = {}
    for position, (cuisine_name, category_name, rows) in enumerate((
            ("Chettinad", "Biryani", (("Chicken Biryani", "180"), ("Veg Biryani", "140"))),
            ("Sweets", "Traditional", (("Gulab Jamun", "25"),)))):
        cuisine = Cuisine(name=cuisine_name, slug=cuisine_name.lower(), position=position)
        session.add(cuisine)
        await session.flush()
        category = Category(cuisine_id=cuisine.id, name=category_name,
                            slug=category_name.lower(), position=0)
        session.add(category)
        await session.flush()
        for index, (name, price) in enumerate(rows):
            item = MenuItem(category_id=category.id, name=name, price=Decimal(price),
                            retailer_id=name.lower().replace(" ", "-"), position=index,
                            currency="INR")
            session.add(item)
            made[item.retailer_id] = item
    await session.flush()
    return made


def event(text: str = "", *, button: str = "", title: str = "", number: str = NUMBER,
          name: str = "priya r", kind: InboundKind | None = None) -> InboundEvent:
    return InboundEvent(whatsapp_number=number,
                        kind=kind or (InboundKind.REPLY if button else InboundKind.TEXT),
                        text="" if button else text, reply_id=button, reply_title=title,
                        contact_name=name, message_id=f"p{next(_ids)}")


async def say(session, cfg, text: str = "", **kw) -> str:
    """One message from the customer, through the flow."""
    ev = event(text, **kw)
    return await flow.handle(session, ev, cfg, await orders.current(session, ev.whatsapp_number))


async def to_link(session, cfg, name: str = "Priya"):
    """The WhatsApp steps up to the party page's link; returns the order."""
    await say(session, cfg, "Party Order")
    await say(session, cfg, button="party:start", title="Start Party Order")
    await say(session, cfg, name)
    await say(session, cfg, button="party:yes", title="Yes, Proceed")
    return await orders.current(session, NUMBER)
