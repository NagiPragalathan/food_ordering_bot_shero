"""Shared pytest fixtures.

Database-backed tests run on in-memory SQLite for speed and zero setup. The
JSONB compilation shim that allows it lives in `app.db.types` and is
registered by importing the models, so tests and a local SQLite run of the app
behave identically.

Anything that depends on genuine Postgres behaviour (the conditional UPDATE in
slot holding, concurrent capacity claims) should be exercised against a real
Postgres in CI - see docs/testing.md.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.models import Base, Category, Cuisine, Customer, MenuItem, Outlet

# Every service key a developer's .env may hold. A test runs with all of them
# blank, so nothing can reach a live account: Stripe falls back to its mock
# checkout, and the other clients refuse before they call anyone.
SERVICE_KEYS = (
    "gallabox_api_key", "gallabox_api_secret", "gallabox_account_id",
    "stripe_secret_key", "stripe_publishable_key", "stripe_webhook_secret",
    "uber_customer_id", "uber_client_id", "uber_client_secret",
    "zoho_client_id", "zoho_client_secret", "zoho_refresh_token",
    "google_maps_api_key", "google_maps_browser_key",
    "meta_catalog_id", "meta_system_user_token",
)


class NetworkBlocked(RuntimeError):
    """A test tried to reach the network."""


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """No test may reach a real service.

    A developer's .env holds live keys (Stripe, Gallabox, Uber, Google), and a
    test that forgot to fake a client would charge, message or book for real.
    Three layers: every service key is blank; httpx - which every integration
    client uses - refuses to send; and a socket may only connect to this
    machine (asyncio on Windows wires its event loop over a local socket pair,
    and the ASGI test clients never open a socket at all).
    """
    import socket

    import httpx

    from app.core import tenants
    from app.core.config import settings_for

    # Every business's copy: DST India shares the Gallabox account's keys.
    for tenant in tenants.ALL:
        own = settings_for(tenant)
        for key in (*SERVICE_KEYS, "razorpay_key_id", "razorpay_key_secret",
                    "razorpay_webhook_secret", "shiprocket_email", "shiprocket_password"):
            monkeypatch.setattr(own, key, "")

    def refuse(self, request, *args, **kwargs):
        raise NetworkBlocked(f"test tried to call {request.url}")

    async def refuse_async(self, request, *args, **kwargs):
        raise NetworkBlocked(f"test tried to call {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse_async)

    real_connect = socket.socket.connect

    def local_only(sock, address):
        host = address[0] if isinstance(address, tuple) else address
        if host in ("127.0.0.1", "::1", "localhost") or not isinstance(address, tuple):
            return real_connect(sock, address)
        raise NetworkBlocked(f"test tried to connect to {host}")

    monkeypatch.setattr(socket.socket, "connect", local_only)


@pytest.fixture(autouse=True)
def _no_party_keywords(monkeypatch):
    """SMO India reads Party Orders India's keywords from india.shero.in
    (services/party_keywords.py): none in a test, unless it sets its own."""
    from app.services import party_keywords

    monkeypatch.setattr(party_keywords, "url", lambda: "")
    party_keywords.forget()


@pytest.fixture(autouse=True)
def _answer_everyone(monkeypatch):
    """The suite runs as production: the bot answers every number.

    A developer's `.env` may restrict BOT_ALLOWED_NUMBERS to their own phone
    for live testing on the business number. That is a property of one
    machine and must not decide whether the tests pass. A test that wants
    test mode sets it itself, which overrides this.
    """
    monkeypatch.setattr(settings, "bot_allowed_numbers", "")
    monkeypatch.setattr(settings, "bot_reply_mode", "")
    monkeypatch.setattr(settings, "bot_reply_trigger", "")
    monkeypatch.setattr(settings, "bot_trigger_keywords", "")
    monkeypatch.setattr(settings, "bot_welcome_menu", "")
    # The bot's own channel comes from .env; a test that checks the channel
    # filter sets it itself (tests/integrations/test_channel_filter.py).
    monkeypatch.setattr(settings, "gallabox_channel_id", "")
    monkeypatch.setattr(settings, "whatsapp_business_number", "")
    # No team alerts unless a test asks for them.
    monkeypatch.setattr(settings, "order_alert_numbers", "")


@pytest.fixture(autouse=True)
def _no_veg_question(monkeypatch):
    """Shero US asks Veg or Non-veg before the menu (handlers/menu.py). The
    flow tests walk straight to the menu; tests of the question turn it on
    (tests/conversation/test_veg_first.py)."""
    monkeypatch.setattr(settings, "ask_veg_first", False)


@pytest.fixture(autouse=True)
def _ad_map_kept_in_tmp(monkeypatch, tmp_path):
    """Meta's ad list is kept on disk (services/ad_spend.py): in a test it is
    a temp folder, never the checkout's data/, so no test sees another's."""
    from app.services import ad_spend

    monkeypatch.setattr(ad_spend, "AD_MAP_DIR", str(tmp_path / "ad-map-cache"))
    ad_spend._ad_map_missing.clear()


@pytest.fixture(autouse=True)
def _no_zip_lookups(monkeypatch):
    """The Uber dropoff's address lookups never reach the network in a test.
    Every address is in Edison, NJ (the test kitchen's town); a test about the
    town itself patches it back (tests/services/test_uber_delivery.py)."""
    from app.services import delivery_address

    async def nothing(postal_code, country=None):
        return None

    async def edison(street, zip_code):
        return ("Edison", "NJ") if zip_code else ("", "")

    monkeypatch.setattr(delivery_address, "town", edison)
    monkeypatch.setattr(delivery_address, "geocode_postal_code", nothing)

    # A WhatsApp pin shared without a ZIP: every spot is in Edison, 08820.
    from app.integrations.geo.geocoder import GeoPoint
    from app.services import kitchen

    async def edison_pin(latitude, longitude):
        return GeoPoint(latitude, longitude, postal_code="08820", city="Edison",
                        state="New Jersey", state_code="NJ", source="test")

    monkeypatch.setattr(kitchen, "reverse_geocode", edison_pin)
    # Nor does the check that a pin sits at the typed address: no answer, so
    # the pin stands (tests/services/test_pin_vs_address.py patches it).
    monkeypatch.setattr(delivery_address, "geocode_address", nothing)


@pytest.fixture(autouse=True)
def _sft_settings_fresh():
    """SFT's settings are cached for a few seconds per process; one test's
    Live setting must never answer another test's WhatsApp message."""
    from app.sft import config as sft_config
    from app.sft import sending as sft_sending

    sft_config.clear_cache()
    sft_sending.clear_cache()
    yield
    sft_config.clear_cache()
    sft_sending.clear_cache()


@pytest.fixture(autouse=True)
def _templates_approved(monkeypatch):
    """Every template counts as approved unless a test says otherwise.

    The real check asks Gallabox; a test must never reach the network. Tests
    of the not-yet-approved fallback patch this to return False.
    """
    from app.integrations.gallabox import template_status

    async def approved(name: str) -> bool:
        return True

    monkeypatch.setattr(template_status, "is_approved", approved)


@pytest.fixture(autouse=True)
def _no_opt_outs():
    """Every test starts with nobody opted out, and never reads a real database
    for the list (services/opt_out.py)."""
    from app.services import opt_out

    opt_out.reset(loaded=True)
    yield
    opt_out.reset(loaded=True)


@pytest_asyncio.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    """A fresh empty database per test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as db_session:
        yield db_session

    await engine.dispose()


@pytest_asyncio.fixture
async def outlet(session: AsyncSession) -> Outlet:
    """An Edison outlet open 11:00-21:00 daily, 12 km delivery radius."""
    record = Outlet(
        code="EDISON",
        name="Shero Edison",
        address_line1="123 Oak Tree Road",
        city="Edison",
        state="NJ",
        postal_code="08820",
        country="US",
        latitude=40.5187,
        longitude=-74.4121,
        delivery_radius_km=12.0,
        cuisines=["andhra", "kerala"],
        timezone="America/New_York",
        slot_capacity=2,
        slot_length_minutes=60,
        is_primary=True,
        service_area_mode="radius",
        operating_hours={
            day: [["11:00", "21:00"]]
            for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        },
    )
    session.add(record)
    await session.flush()
    return record


@pytest_asyncio.fixture
async def menu(session: AsyncSession):
    """A small menu: two cuisines, three categories, four dishes.

    Mirrors the shape of the client's sheet (MRP as the customer price, PPP as
    cost) without pulling in all 287 rows.
    """
    from decimal import Decimal

    built: dict[str, MenuItem] = {}
    spec = [
        ("Chettinad", "chettinad", [
            ("Sambar", "sambar", [
                ("Drumstick Sambar", "12.50", "8.16", "16 oz pack", "Serves 3 - 4"),
                ("Beans Sambar", "11.28", "7.36", "16 oz pack", "Serves 3 - 4"),
            ]),
            ("Rasam", "rasam", [
                ("Tomato Rasam", "9.50", "6.20", "16 oz pack", "Serves 3 - 4"),
            ]),
        ]),
        ("Kerala", "kerala", [
            ("Sambar", "sambar", [
                ("Appam", "3.25", "2.12", "6 pieces", "Serves 2"),
            ]),
        ]),
    ]

    for c_index, (c_name, c_slug, categories) in enumerate(spec):
        cuisine = Cuisine(name=c_name, slug=c_slug, position=c_index, is_active=True)
        session.add(cuisine)
        await session.flush()

        for cat_index, (cat_name, cat_slug, items) in enumerate(categories):
            category = Category(cuisine_id=cuisine.id, name=cat_name,
                                slug=cat_slug, position=cat_index, is_active=True)
            session.add(category)
            await session.flush()

            for i_index, (name, price, cost, pack, serves) in enumerate(items):
                retailer_id = f"{c_slug}-{cat_slug}-{name.lower().replace(' ', '-')}"
                item = MenuItem(
                    category_id=category.id, retailer_id=retailer_id, name=name,
                    description=f"{pack}. {serves}.", price=Decimal(price),
                    cost_price=Decimal(cost), pack_size=pack, serves=serves,
                    position=i_index, is_available=True,
                )
                session.add(item)
                built[retailer_id] = item

    await session.flush()
    return built


@pytest_asyncio.fixture
async def far_outlet(session: AsyncSession) -> Outlet:
    """Jersey City: ~38 km from Edison, so outside a 10 km radius."""
    record = Outlet(
        code="JERSEYCITY",
        name="Shero Jersey City",
        address_line1="45 Newark Avenue",
        city="Jersey City",
        state="NJ",
        postal_code="07302",
        country="US",
        latitude=40.7215,
        longitude=-74.0466,
        delivery_radius_km=10.0,
        cuisines=["kerala"],
        timezone="America/New_York",
        operating_hours={"mon": [["12:00", "21:00"]]},
    )
    session.add(record)
    await session.flush()
    return record


@pytest_asyncio.fixture
async def customer(session: AsyncSession) -> Customer:
    record = Customer(
        whatsapp_number="17325550142",
        name="Asha Menon",
        email="asha@example.com",
        address_line1="12 Maple Street",
        contact_number="17325550142",
        postal_code="08820",
        latitude=40.5200,
        longitude=-74.4100,
    )
    session.add(record)
    await session.flush()
    return record


@pytest.fixture(autouse=True)
def _nudges_unpaced(monkeypatch):
    """Nudge runs send at full speed in tests (services/nudges/runner pacing)."""
    from app.services.nudges import runner
    monkeypatch.setattr(runner, "SENDS_PER_SECOND", 0)


@pytest.fixture(autouse=True)
def _fresh_try_limits():
    """The wrong-password and wrong-key counters (app/core/guards.py) live in
    the process: each test starts with none."""
    from app.core import guards

    guards.LOGINS._seen.clear()
    guards.API_KEYS._seen.clear()
    yield
