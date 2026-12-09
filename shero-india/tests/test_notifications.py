"""The team's notifications in the Party Orders app (core/alerts.py,
services/notify.py): everything here is Party Orders' own bell."""

from __future__ import annotations

import contextlib

import pytest
import structlog

from app.core import alerts, tenants
from app.core.logging import configure_logging
from app.services import notify


@pytest.fixture(autouse=True)
def empty_queue():
    alerts.QUEUE.clear()
    yield
    alerts.QUEUE.clear()


@pytest.fixture
def saved(session, monkeypatch):
    @contextlib.asynccontextmanager
    async def scope():
        yield session

    monkeypatch.setattr(notify, "session_scope", scope)
    return session


def test_this_app_s_bell_is_party_orders():
    assert alerts.HAS_PARTY
    with tenants.use(tenants.DST):
        assert list(notify.areas()) == ["party"]
        assert notify.area("") == "party" and notify.area("smo") == "party"


@pytest.mark.parametrize("event, level, kind", [
    ("party_order_submitted", "info", "people"),
    ("party_needs_executive", "info", "people"),
    ("party_order_paid", "info", "people"),
    ("party_confirm_failed", "error", "money"),
    ("party_shadowfax_failed", "error", "delivery"),
    ("party_nudge_failed", "error", "system"),
    ("party_some_new_failure", "error", "system"),
])
def test_what_each_party_event_becomes(event, level, kind):
    got = alerts.entry(event, level, {"number": "PO-1042"})
    assert (got["area"], got["kind"]) == ("party", kind)
    assert got["detail"].startswith("Order: PO-1042")


@pytest.mark.parametrize("event", ["party_message_handled", "party_nudges_run",
                                   "party_admin_action", "party_deliveries_checked"])
def test_ordinary_party_lines_are_not_notifications(event):
    assert alerts.entry(event, "info", {"number": "PO-1"}) is None


async def test_saved_counted_and_linked_to_the_party_order(saved):
    configure_logging()
    log = structlog.get_logger("test")
    with tenants.use(tenants.DST):
        log.error("party_shadowfax_failed", number="PO-1042", error="no rider near the kitchen")
        log.error("party_shadowfax_failed", number="PO-1042", error="no rider near the kitchen")
        log.info("party_order_paid", number="PO-1043", test=False)
    assert await notify.flush() == 3
    rows, by_kind = await notify.listing(saved, "party")
    assert sorted((r.event, r.count, r.link) for r in rows) == [
        ("party_order_paid", 1, "/admin/party?q=PO-1043"),
        ("party_shadowfax_failed", 2, "/admin/party?q=PO-1042")]
    assert by_kind == {"delivery": 1, "people": 1}
    assert await notify.unread(saved, "party") == {"unread": 2, "urgent": 1}
    assert await notify.mark_read(saved, "party", "Ops") == 2
    assert await notify.unread(saved, "party") == {"unread": 0, "urgent": 0}


async def test_a_party_notification_is_pushed_to_party_orders_browsers(session, monkeypatch):
    """Browser alerts (services/push.py): Party Orders' own switch, and the
    pop-up opens Party Orders' notifications under /dst."""
    import json

    import httpx

    from app.core.config import settings_for
    from app.services import push
    from tests.test_push_helpers import Browser

    public, private = push.generate_keys()
    cfg = settings_for(tenants.DEFAULT)
    monkeypatch.setattr(cfg, "vapid_public_key", public)
    monkeypatch.setattr(cfg, "vapid_private_key", private)
    sent = []
    real = httpx.AsyncClient

    def client(**kw):
        kw.pop("timeout", None)
        return real(transport=httpx.MockTransport(
            lambda request: (sent.append((str(request.url), request.content)), httpx.Response(201))[1]))

    @contextlib.asynccontextmanager
    async def scope():
        yield session

    monkeypatch.setattr(push.httpx, "AsyncClient", client)
    monkeypatch.setattr(push, "session_scope", scope)
    monkeypatch.setattr(notify, "session_scope", scope)
    monkeypatch.setattr(notify, "AFTER_SAVE", [push.after_save])
    me = Browser()
    with tenants.use(tenants.DST):
        assert await push.subscribe(session, notify.area(""), "Ops", me.subscription()) == ""
        alerts.QUEUE.append(alerts.entry("party_needs_executive", "info",
                                         {"number": "PO-1042", "reason": "asked for a call"}))
    assert await notify.flush() == 1
    assert [url for url, _ in sent] == [me.endpoint]
    assert me.open(sent[0][1]) == {"title": "Party Orders: A party order needs an executive",
                                   "body": "Order: PO-1042 · Reason: asked for a call",
                                   "url": "/dst/admin/notifications?area=party",
                                   "tag": "party_needs_executive:PO-1042"}
    assert json.dumps(me.open(sent[0][1]))


def test_talk_to_us_reaches_the_team_bell():
    # Gallabox has no API to put a chat in an agent's inbox: the bell tells the team.
    got = alerts.entry("handed_over_to_agent", "info", {"customer_id": "c-123", "key": "main_menu"})
    assert (got["area"], got["kind"]) == ("party", "people")
    assert got["title"] == "A customer asked to talk to the team" and got["detail"] == "Step: main_menu"
    assert notify.link_for(got) == "/admin/customers"


async def test_the_handover_calls_no_gallabox_route(monkeypatch):
    from app.integrations.gallabox.client import GallaboxClient

    called = []

    async def post(self, *a, **k):
        called.append(a)
        return {}

    monkeypatch.setattr(GallaboxClient, "post", post)
    assert await GallaboxClient().handover_to_agent("15550001111", note="x") == {}
    assert called == []
