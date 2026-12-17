"""Party Orders as SMO US runs it on smo.shero.us: dollars, ZIP codes, Stripe
Checkout, the US number's templates, and Off for SMO India (whose party
orders run on india.shero.in). Nothing reaches Stripe or WhatsApp."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.api.routes import webhooks_stripe
from app.core import tenants
from app.core.config import settings_for
from app.db.models import Outlet
from app.integrations.stripe_gw import checkout as stripe_gw
from app.party import config, orders, payments, rules, sending, wa_templates
from app.party import content as c
from app.party import router as party_router
from app.party.config import PartyConfig, PartyConfigError
from tests.party.conftest import event, say

US = "15551230001"


@pytest.fixture(autouse=True)
def india(monkeypatch):
    """Overrides the India fixture of conftest.py: these tests are SMO US's,
    with the server's real rule (Party Orders for SMO US only)."""
    own = settings_for(tenants.US)
    monkeypatch.setattr(own, "public_base_url", "https://bot.example")
    monkeypatch.setattr(own, "tax_percent", 0.0)
    monkeypatch.setattr(own, "stripe_secret_key", "")

    async def nowhere(*args, **kwargs):
        return None
    from app.party import web as party_web_module
    from app.services import delivery_address
    from app.services import kitchen as kitchen_service
    monkeypatch.setattr(kitchen_service, "geocode_postal_code", nowhere)
    monkeypatch.setattr(delivery_address, "geocode_postal_code", nowhere)
    monkeypatch.setattr(delivery_address, "geocode_address", nowhere)
    monkeypatch.setattr(party_web_module, "reverse_geocode", nowhere)
    monkeypatch.setattr(party_web_module, "geocode_address", nowhere)
    with tenants.use(tenants.US):
        yield own


@pytest.fixture
def stripe_checkout(india, monkeypatch):
    """Stripe keys, and Stripe answering from a script: every session made
    is recorded; `state` is what a lookup says."""
    monkeypatch.setattr(india, "stripe_secret_key", "sk_test_party")
    made: list[dict] = []
    state = {"status": "open", "payment_status": "unpaid", "payment_intent": None}

    async def create(params, order_number):
        made.append(params)
        return SimpleNamespace(id=f"cs_test_{len(made)}",
                               url=f"https://checkout.stripe.com/c/pay/cs_test_{len(made)}")

    async def lookup(session_id):
        return dict(state)

    async def expire(session_id):
        made.append({"expired": session_id})

    monkeypatch.setattr(stripe_gw, "_create", create)
    monkeypatch.setattr(stripe_gw, "session_state", lookup)
    monkeypatch.setattr(stripe_gw, "expire_session", expire)
    return made, state


@pytest_asyncio.fixture
async def us_kitchen(session):
    """A New Jersey kitchen that delivers to ZIP codes 08817 and 08820."""
    record = Outlet(
        code="NJ1", name="Shero Edison", address_line1="1 Main St", city="Edison",
        state="NJ", postal_code="08817", country="US", latitude=40.52, longitude=-74.41,
        delivery_radius_km=10.0, cuisines=[], timezone="America/New_York", slot_capacity=5,
        slot_length_minutes=60, is_primary=True, service_area_mode="zips",
        service_zips=["08817", "08820"],
        operating_hours={day: [["09:00", "21:00"]]
                         for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})
    session.add(record)
    await session.flush()
    return record


async def _live(session):
    """Live mode: a real customer, who pays through Stripe."""
    return await config.save(session, {"mode": "live", "team_numbers": ["15550000009"]}, "t")


async def _to_link(session, cfg):
    await say(session, cfg, "Party Order", number=US)
    await say(session, cfg, button="party:start", title="Start Party Order", number=US)
    await say(session, cfg, "Sam", number=US)
    await say(session, cfg, button="party:yes", title="Yes, Proceed", number=US)
    return await orders.current(session, US)


async def _awaiting_payment(session, client):
    cfg = await _live(session)
    order = await _to_link(session, cfg)
    day = (rules.today(cfg) + timedelta(days=10)).isoformat()
    assert client.post(f"/party/{order.token}/event", json={"food": "both", "type": "Birthday", "date": day, "guests": 40, "time": "13:00"}).json()["ok"]
    assert client.post(f"/party/{order.token}/location", json={
        "postal_code": "08817", "address": "12 Oak Ave, Edison NJ"}).json()["ok"]
    assert client.post(f"/party/{order.token}/cart",
                       json={"id": "chicken-biryani", "quantity": 50}).json()["ok"]
    assert client.post(f"/party/{order.token}/confirm", json={}).json()["kind"] == "standard"
    return order, cfg


# --- SMO US's settings -------------------------------------------------------------------
def test_us_defaults_new_york_us_numbers_and_the_us_templates():
    cfg = PartyConfig()
    assert cfg.timezone == "America/New_York"
    assert PartyConfig(test_numbers="555 123 0001").test_numbers == [US]   # +1 added
    # After WhatsApp's 24 hours: only templates approved on the US number.
    assert not wa_templates.fits("dst_rnr_1", "details")
    assert wa_templates.fits("smo_us_payment_retry", "payment")
    assert cfg.later_template == "" and cfg.update_templates["paid"] == ""
    assert cfg.nudge_templates["payment"] == ["smo_us_payment_reminder", "smo_us_payment_retry"]
    assert sending.pay_template(cfg, "quote") == "smo_us_payment_reminder"
    assert "ZIP code" in c.say(cfg, "nudge_location_1", first="Sam")
    assert c.title() == "Party Orders US"


def test_smo_india_keeps_its_own_numbers_and_templates():
    with tenants.use(tenants.DST):
        cfg = PartyConfig()
        assert cfg.timezone == "Asia/Kolkata"
        assert PartyConfig(test_numbers="98765 00001").test_numbers == ["919876500001"]
        assert wa_templates.fits("dst_rnr_1", "details")
        assert "PIN code" in c.say(cfg, "nudge_location_1", first="Priya")


# --- SMO India: Off on this server ------------------------------------------------------
async def test_smo_india_never_gets_party_orders_here(session, client, rec):
    with tenants.use(tenants.DST):
        assert not config.available()
        with pytest.raises(PartyConfigError):
            await config.save(session, {"mode": "live"}, "t")
        assert (await config.load(session)).mode == config.OFF
        assert await party_router.route(session, event("Party Order", number=US)) is None
    assert client.get("/dst/admin/party").status_code == 404
    assert client.get("/dst/party/anything").status_code == 404
    assert client.get("/admin/party").status_code == 200
    assert "Party Orders US" in client.get("/admin/party").text


async def test_the_test_number_starts_a_party_order_and_others_are_left_alone(
        session, rec):
    await config.save(session, {"mode": "test", "test_numbers": [US]}, "t")
    taken = await party_router.route(session, event("Party Order", number=US))
    assert taken is not None and taken["status"] == "ok"
    assert await party_router.route(session, event("Party Order", number="15559990000")) is None


# --- Stripe -------------------------------------------------------------------------------
async def test_pay_opens_a_stripe_checkout_for_the_orders_total(
        session, rec, client, dishes, us_kitchen, stripe_checkout):
    made, _ = stripe_checkout
    order, _ = await _awaiting_payment(session, client)

    page = client.get(f"/party/pay/{order.token}")
    assert "Pay $9,000 securely" in page.text and "processed by Stripe" in page.text

    went = client.post(f"/party/pay/{order.token}/go")
    assert went.status_code == 303
    assert went.headers["location"] == "https://checkout.stripe.com/c/pay/cs_test_1"
    params = made[-1]
    line = params["line_items"][0]
    assert line["quantity"] == 1 and line["price_data"]["unit_amount"] == 900000
    assert line["price_data"]["currency"] == "usd"
    assert "50 x Chicken Biryani" in line["price_data"]["product_data"]["description"]
    assert params["metadata"] == {"party_order": order.number}
    assert params["payment_intent_data"]["metadata"] == {"party_order": order.number}
    assert params["success_url"] == (f"https://bot.example/party/pay/{order.token}/done"
                                     "?session_id={CHECKOUT_SESSION_ID}")
    assert params["cancel_url"] == f"https://bot.example/party/pay/{order.token}"
    left = params["expires_at"] - int(orders.now().timestamp())
    assert 30 * 60 < left <= 24 * 3600                       # inside what Stripe takes
    assert order.payment_link_id == "cs_test_1"

    # A second tap reuses the open session.
    client.post(f"/party/pay/{order.token}/go")
    assert len([p for p in made if "line_items" in p]) == 1


async def test_stripes_webhook_confirms_the_order_once(
        session, rec, client, dishes, us_kitchen, stripe_checkout, monkeypatch):
    order, _ = await _awaiting_payment(session, client)
    client.post(f"/party/pay/{order.token}/go")
    paid = {"type": "checkout.session.completed", "id": "evt_1", "data": {"object": {
        "object": "checkout.session", "id": order.payment_link_id, "payment_status": "paid",
        "amount_total": 900000, "currency": "usd", "payment_intent": "pi_party_1",
        "metadata": {"party_order": order.number}}}}
    monkeypatch.setattr(webhooks_stripe, "verify_webhook", lambda payload, signature: paid)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.db.session import get_session
    app = FastAPI()
    app.include_router(webhooks_stripe.router)
    app.dependency_overrides[get_session] = lambda: session
    hook = TestClient(app)

    rec.clear()
    first = hook.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "x"})
    assert first.json() == {"status": "ok", "type": "checkout.session.completed",
                            "party_order": order.number, "paid": True}
    assert order.paid_at is not None and order.payment_id == "pi_party_1"
    assert order.payment_status == payments.PAID and order.amount_paid == 9000
    assert any("Payment received" in body and "$9,000" in body for body in rec.bodies(US))
    again = hook.post("/webhooks/stripe", content=b"{}", headers={"Stripe-Signature": "x"})
    assert again.json()["paid"] is False                     # once only


async def test_a_stripe_payment_that_is_not_the_orders_total_goes_to_a_person(
        session, rec, client, dishes, us_kitchen, stripe_checkout):
    order, _ = await _awaiting_payment(session, client)
    client.post(f"/party/pay/{order.token}/go")
    answer = await payments.handle_stripe(session, "checkout.session.completed", {
        "object": "checkout.session", "id": order.payment_link_id, "payment_status": "paid",
        "amount_total": 100, "currency": "usd", "metadata": {"party_order": order.number}})
    assert answer["check"] is True and order.paid_at is None
    assert order.needs_executive and "Stripe took $1" in order.executive_reason


async def test_coming_back_from_stripe_asks_stripe_and_confirms(
        session, rec, client, dishes, us_kitchen, stripe_checkout):
    _, state = stripe_checkout
    order, _ = await _awaiting_payment(session, client)
    client.post(f"/party/pay/{order.token}/go")
    state.update(status="complete", payment_status="paid", payment_intent="pi_party_2")
    back = client.get(f"/party/pay/{order.token}/done?session_id={order.payment_link_id}")
    assert back.status_code == 200 and order.paid_at is not None
    assert order.payment_id == "pi_party_2"


async def test_an_expired_session_is_replaced_on_the_next_tap(
        session, rec, client, dishes, us_kitchen, stripe_checkout):
    made, state = stripe_checkout
    order, _ = await _awaiting_payment(session, client)
    client.post(f"/party/pay/{order.token}/go")
    answer = await payments.handle_stripe(session, "checkout.session.expired", {
        "object": "checkout.session", "id": order.payment_link_id,
        "metadata": {"party_order": order.number}})
    assert answer["status"] == "ok" and order.payment_link_id is None
    went = client.post(f"/party/pay/{order.token}/go")
    assert went.headers["location"].endswith("cs_test_2")
    # ...and one Stripe expired without its webhook is replaced too.
    state.update(status="expired")
    went = client.post(f"/party/pay/{order.token}/go")
    assert went.headers["location"].endswith("cs_test_3")


def test_only_party_checkouts_are_handed_to_party_orders():
    assert payments.is_party({"metadata": {"party_order": "PTY-1"}})
    assert not payments.is_party({"metadata": {"order_number": "SHO-1"}})
    assert not payments.is_party({})
