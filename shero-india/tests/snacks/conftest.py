"""Shared bits of the Sweet & Snacks tests: Party Orders' recorder (with
WhatsApp lists), India's settings and test kitchen, Sweet & Snacks in Test
mode, and the WhatsApp steps up to the snack shop's link."""

from __future__ import annotations

import itertools

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import router as admin_router
from app.admin.deps import require_admin
from app.api.routes import webhooks_razorpay
from app.core import tenants
from app.db.models import AdminUser
from app.db.session import get_session
from app.integrations.gallabox.sender import use_sender
from app.schemas.inbound import InboundEvent, InboundKind
from app.snacks import config, flow, subs
from app.snacks import menu as snack_menu
from app.snacks import web as snacks_web
from tests.party.conftest import NUMBER  # noqa: F401
from tests.party.conftest import Recorder as PartyRecorder
from tests.party.conftest import india, kitchen, razorpay_keys, templates_on_the_number  # noqa: F401

_ids = itertools.count()


class Recorder(PartyRecorder):
    """As Party Orders' recorder, with WhatsApp lists: ("list", body, [row ids], to)."""

    async def send_list(self, to, body, sections, button_text=None, **kw):
        self.sent.append(("list", body, [r.id for s in sections for r in s.rows], to))

    def rows(self) -> list[str]:
        for kind, _, extra, _ in reversed(self.sent):
            if kind == "list":
                return list(extra)
        return []

    def links(self) -> list[tuple[str, str]]:
        return [s[2] for s in self.sent if s[0] == "link"]


@pytest.fixture(autouse=True)
def _no_map_lookups(monkeypatch):
    """The PIN code is never looked up on a map: the test kitchen's PIN list answers."""
    async def nowhere(postal_code, country=None):
        return None
    monkeypatch.setattr(flow, "geocode_postal_code", nowhere)


@pytest.fixture(autouse=True)
def _snacks_fresh():
    config.clear_cache()
    snack_menu.clear_cache()
    yield
    config.clear_cache()
    snack_menu.clear_cache()


@pytest.fixture
def rec():
    recorder = Recorder()
    with use_sender(recorder):
        yield recorder


@pytest_asyncio.fixture
async def cfg(session):
    """Sweet & Snacks in Test mode for NUMBER (it pays with a test payment)."""
    return await config.save(session, {"mode": "test", "test_numbers": [NUMBER]}, "test@shero")


@pytest.fixture
def client(session):
    """The snack page, its pay page, Razorpay's webhook and the admin, as India's."""
    app = FastAPI()
    app.include_router(snacks_web.router)
    app.include_router(webhooks_razorpay.router)
    app.include_router(admin_router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    return TestClient(app, follow_redirects=False)


def event(text: str = "", *, button: str = "", title: str = "", number: str = NUMBER,
          name: str = "priya r", kind: InboundKind | None = None) -> InboundEvent:
    return InboundEvent(whatsapp_number=number,
                        kind=kind or (InboundKind.REPLY if button else InboundKind.TEXT),
                        text="" if button else text, reply_id=button, reply_title=title,
                        contact_name=name, message_id=f"s{next(_ids)}")


async def say(session, cfg, text: str = "", **kw) -> str:
    """One message from the customer, through the flow."""
    ev = event(text, **kw)
    return await flow.handle(session, ev, cfg, await subs.current(session, ev.whatsapp_number))


async def to_shop(session, cfg, *, plan: str = "fortnightly", name: str = "Priya",
                  pin: str = "600001"):
    """The WhatsApp steps (flow image 1-6) up to the shop's link; returns the plan."""
    await say(session, cfg, "Sweet & Snacks")
    await say(session, cfg, button="sns:sub", title="Start Subscription")
    await say(session, cfg, name)
    await say(session, cfg, pin)
    await say(session, cfg, button="sns:loc_yes", title="Yes, Continue")
    await say(session, cfg, button=f"sns:plan:{plan}", title=plan)
    if plan != "one":
        await say(session, cfg, button="sns:box:saved_edit", title="Recommended: Saved Box")
    await say(session, cfg, button="sns:cat:all", title="View All Products")
    return await subs.current(session, NUMBER)


BOX = [{"product_id": "mysore-pak", "pack": "200g", "quantity": 1},
       {"product_id": "thenkuzhal-murukku", "pack": "400g", "quantity": 1}]   # 180 + 220 = 400
