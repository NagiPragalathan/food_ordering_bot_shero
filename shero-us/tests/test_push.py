"""Browser push for the team's notifications (app/services/push.py): only the
browser it is for can read a push, only real push services are called, each
business's switch is its own, and a failed push never breaks the bell."""

from __future__ import annotations

import contextlib
import json
import os
import struct

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select

from app.core import alerts, tenants
from app.core.config import settings_for
from app.db.models.push import PushSubscription
from app.services import notify, push
from tests.sft.test_admin import admin  # noqa: F401 - the fixture

FCM = "https://fcm.googleapis.com/fcm/send/abc-123"


class Browser:
    """The receiving side, as a browser does it (RFC 8291)."""

    def __init__(self, endpoint: str = FCM):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.point = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.auth = os.urandom(16)
        self.endpoint = endpoint

    def subscription(self) -> dict:
        return {"endpoint": self.endpoint,
                "keys": {"p256dh": push.b64(self.point), "auth": push.b64(self.auth)}}

    def open(self, body: bytes) -> dict:
        salt, (size, id_len) = body[:16], struct.unpack("!IB", body[16:21])
        sender_point = body[21:21 + id_len]
        sender = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender_point)
        shared = self.key.exchange(ec.ECDH(), sender)
        ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=self.auth,
                   info=b"WebPush: info\x00" + self.point + sender_point).derive(shared)
        key = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt,
                   info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
        nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt,
                     info=b"Content-Encoding: nonce\x00").derive(ikm)
        plain = AESGCM(key).decrypt(nonce, body[21 + id_len:], None)
        assert size == 4096 and plain.endswith(b"\x02")
        return json.loads(plain[:-1])


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    public, private = push.generate_keys()
    cfg = settings_for(tenants.DEFAULT)
    monkeypatch.setattr(cfg, "vapid_public_key", public)
    monkeypatch.setattr(cfg, "vapid_private_key", private)
    monkeypatch.setattr(cfg, "vapid_subject", "mailto:ops@shero.test")
    alerts.QUEUE.clear()
    yield public
    alerts.QUEUE.clear()


@pytest.fixture
def wire(session, monkeypatch):
    """The push services, recorded: [(url, headers, body)], answering 201."""
    sent, answers = [], {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((str(request.url), dict(request.headers), request.content))
        return httpx.Response(answers.get(str(request.url), 201))

    real = httpx.AsyncClient

    def client(**kw):
        kw.pop("timeout", None)
        return real(transport=httpx.MockTransport(handler))

    @contextlib.asynccontextmanager
    async def scope():
        yield session

    monkeypatch.setattr(push.httpx, "AsyncClient", client)
    monkeypatch.setattr(push, "session_scope", scope)
    monkeypatch.setattr(notify, "session_scope", scope)
    monkeypatch.setattr(notify, "AFTER_SAVE", [push.after_save])
    return sent, answers


# --- the message -------------------------------------------------------------------------
def test_only_the_browser_it_is_for_can_read_a_push():
    mine, other = Browser(), Browser()
    body = push.encrypt(b'{"title":"Orders: Shadowfax booking failed"}',
                        push.b64(mine.point), push.b64(mine.auth))
    assert mine.open(body) == {"title": "Orders: Shadowfax booking failed"}
    with pytest.raises(Exception):
        other.open(body)
    # Never the same bytes twice (a fresh key and salt each time).
    assert body != push.encrypt(b'{"title":"Orders: Shadowfax booking failed"}',
                                push.b64(mine.point), push.b64(mine.auth))


def test_the_push_is_signed_as_this_server(keys):
    header = push.vapid_header(FCM, now=1_800_000_000)
    token, key = header.removeprefix("vapid t=").split(", k=")
    head, claims, signature = token.split(".")
    assert json.loads(push.unb64(head)) == {"typ": "JWT", "alg": "ES256"}
    assert json.loads(push.unb64(claims)) == {"aud": "https://fcm.googleapis.com",
                                              "exp": 1_800_000_000 + 12 * 3600,
                                              "sub": "mailto:ops@shero.test"}
    raw = push.unb64(signature)
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push.unb64(key)).verify(
        encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
        f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    assert key == keys


@pytest.mark.parametrize("url, ok", [
    ("https://fcm.googleapis.com/fcm/send/x", True),
    ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
    ("https://wns2-par02p.notify.windows.com/w/?token=x", True),
    ("https://web.push.apple.com/x", True),
    ("http://fcm.googleapis.com/x", False),
    ("https://fcm.googleapis.com.evil.example/x", False),
    ("https://evil.example/fcm.googleapis.com", False),
    ("https://user@fcm.googleapis.com/x", False),
    ("https://169.254.169.254/latest/meta-data", False),
    ("https://localhost:8000/admin", False),
    ("", False),
])
def test_only_the_browsers_own_push_services_are_ever_called(url, ok):
    assert push.allowed(url) is ok


async def test_a_made_up_address_is_never_kept_or_called(session, wire):
    sent, _ = wire
    bad = Browser("https://evil.example/hook").subscription()
    assert "not one we send to" in await push.subscribe(session, "smo", "Ops", bad)
    assert await push.send("https://evil.example/hook", "x", "y", {"title": "t"}) is False
    broken = Browser().subscription()
    broken["keys"]["p256dh"] = "AAAA"
    assert "could not be read" in await push.subscribe(session, "smo", "Ops", broken)
    assert sent == [] and (await session.execute(select(PushSubscription))).first() is None


# --- who gets what ----------------------------------------------------------------------
async def test_each_new_notification_is_pushed_to_that_business_s_browsers(session, wire):
    sent, _ = wire
    orders, training = Browser(FCM + "-orders"), Browser(FCM + "-sft")
    assert await push.subscribe(session, "smo", "Ops", orders.subscription()) == ""
    assert await push.subscribe(session, "sft", "Ops", training.subscription()) == ""
    alerts.QUEUE.append(alerts.entry("shadowfax_booking_failed", "error",
                                     {"order_number": "US-1", "error": "no rider"}))
    alerts.QUEUE.append(alerts.entry("sft_attention_raised", "info", {"lead_id": "abc", "key": "pay"}))
    await notify.flush()
    by_url = {url: (headers, body) for url, headers, body in sent}
    assert set(by_url) == {orders.endpoint, training.endpoint}
    headers, body = by_url[orders.endpoint]
    assert orders.open(body) == {"title": "Orders: Shadowfax booking failed",
                                 "body": "Order: US-1 · Error: no rider",
                                 "url": "/admin/notifications?area=smo",
                                 "tag": "shadowfax_booking_failed:US-1"}
    assert headers["content-encoding"] == "aes128gcm" and headers["urgency"] == "high"
    assert headers["authorization"].startswith("vapid t=") and headers["ttl"] == "43200"
    assert training.open(by_url[training.endpoint][1])["title"] == \
        "Shero Food Training: An SFT lead needs the team"

    # The same thing again while unread: counted on the bell, not pushed again.
    sent.clear()
    alerts.QUEUE.append(alerts.entry("shadowfax_booking_failed", "error",
                                     {"order_number": "US-1", "error": "no rider"}))
    await notify.flush()
    assert sent == []


async def test_urgent_only_and_a_burst_as_one(session, wire):
    sent, _ = wire
    all_of_it, urgent = Browser(FCM + "-all"), Browser(FCM + "-urgent")
    await push.subscribe(session, "smo", "Ops", all_of_it.subscription())
    await push.subscribe(session, "smo", "Lead", urgent.subscription(), urgent_only=True)
    alerts.QUEUE.append(alerts.entry("payment_success", "info", {"order_number": "US-2"}))
    await notify.flush()
    assert [url for url, _, _ in sent] == [all_of_it.endpoint]          # a new order is not urgent

    sent.clear()
    for n in range(7):
        alerts.QUEUE.append(alerts.entry("uber_delivery_failed", "error", {"order_number": f"US-9{n}"}))
    await notify.flush()
    assert sorted(url for url, _, _ in sent) == [all_of_it.endpoint, urgent.endpoint]   # one each
    burst = urgent.open(next(body for url, _, body in sent if url == urgent.endpoint))
    assert burst["title"] == "Orders: 7 new notifications" and burst["tag"] == "smo-burst"


async def test_a_browser_that_is_gone_is_forgotten_and_a_busy_one_is_kept(session, wire):
    sent, answers = wire
    gone, busy = Browser(FCM + "-gone"), Browser(FCM + "-busy")
    await push.subscribe(session, "smo", "Ops", gone.subscription())
    await push.subscribe(session, "smo", "Ops", busy.subscription())
    answers[gone.endpoint], answers[busy.endpoint] = 410, 503
    alerts.QUEUE.append(alerts.entry("uber_delivery_failed", "error", {"order_number": "US-3"}))
    assert await notify.flush() == 1                                     # the bell still saved it
    left = (await session.execute(select(PushSubscription.endpoint))).scalars().all()
    assert left == [busy.endpoint]


async def test_a_push_that_blows_up_never_breaks_the_bell(session, wire, monkeypatch):
    await push.subscribe(session, "smo", "Ops", Browser().subscription())

    async def boom(*a, **kw):
        raise RuntimeError("push is down")

    monkeypatch.setattr(notify, "AFTER_SAVE", [boom])
    alerts.QUEUE.append(alerts.entry("uber_delivery_failed", "error", {"order_number": "US-4"}))
    assert await notify.flush() == 1
    assert (await notify.unread(session, "smo"))["unread"] == 1


async def test_without_keys_push_is_off_and_nothing_is_called(session, wire, monkeypatch):
    sent, _ = wire
    await push.subscribe(session, "smo", "Ops", Browser().subscription())
    monkeypatch.setattr(settings_for(tenants.DEFAULT), "vapid_private_key", "")
    assert not push.ready()
    alerts.QUEUE.append(alerts.entry("uber_delivery_failed", "error", {"order_number": "US-5"}))
    assert await notify.flush() == 1 and sent == []


# --- the page's switch -------------------------------------------------------------------
async def test_the_switch_on_the_page(admin, session, wire, keys):  # noqa: F811
    sent, _ = wire
    page = admin.get("/admin/notifications").text
    assert "Browser alerts for Orders" in page and f'data-push-key="{keys}"' in page
    assert 'data-push-worker="/push-sw.js"' in page and 'data-push-scope="/"' in page
    india = admin.get("/dst/admin/notifications").text
    assert 'data-push-worker="/dst/push-sw.js"' in india and 'data-push-scope="/dst/"' in india

    me = Browser()
    on = admin.post("/admin/notifications/push/subscribe",
                    json={"area": "smo", "subscription": me.subscription(), "urgent_only": True})
    assert on.status_code == 200 and on.json() == {"on": True, "urgent_only": True}
    state = admin.post("/admin/notifications/push/state", json={"area": "smo", "endpoint": me.endpoint})
    assert state.json() == {"on": True, "urgent_only": True}
    # Orders' switch is not Shero Food Training's.
    assert admin.post("/admin/notifications/push/state",
                      json={"area": "sft", "endpoint": me.endpoint}).json()["on"] is False

    # No "Send a test" any more: the switch and "Urgent only" are all there is.
    assert "Send a test" not in page and "data-push-test" not in page
    assert admin.post("/admin/notifications/push/test",
                      json={"area": "smo", "endpoint": me.endpoint}).status_code in (404, 405)

    bad = admin.post("/admin/notifications/push/subscribe",
                     json={"area": "smo", "subscription": Browser("https://evil.example/x").subscription()})
    assert bad.status_code == 422

    off = admin.post("/admin/notifications/push/unsubscribe", json={"area": "smo", "endpoint": me.endpoint})
    assert off.json() == {"on": False}
    assert (await session.execute(select(PushSubscription))).first() is None


def test_the_page_says_so_when_push_is_not_set_up(admin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings_for(tenants.DEFAULT), "vapid_public_key", "")
    page = admin.get("/admin/notifications").text
    assert 'data-push-ready=""' in page
    refused = admin.post("/admin/notifications/push/subscribe",
                         json={"area": "smo", "subscription": Browser().subscription()})
    assert refused.status_code == 503


def test_the_service_worker_is_served_at_each_business_s_root():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.admin.routes import notifications

    app = FastAPI()
    app.include_router(notifications.public_router)
    app.add_middleware(tenants.TenantPathMiddleware)
    client = TestClient(app)
    for path in ("/push-sw.js", "/dst/push-sw.js"):
        got = client.get(path)
        assert got.status_code == 200 and "javascript" in got.headers["content-type"]
        assert "showNotification" in got.text and "notificationclick" in got.text


async def test_a_slow_push_service_never_holds_up_the_bell(session, wire, monkeypatch):
    import asyncio

    async def slow(tenant, fresh):
        await asyncio.sleep(5)

    monkeypatch.setattr(notify, "AFTER_SAVE", [slow])
    monkeypatch.setattr(notify, "HOOK_SECONDS", 0.05)
    alerts.QUEUE.append(alerts.entry("uber_delivery_failed", "error", {"order_number": "US-6"}))
    started = asyncio.get_event_loop().time()
    assert await notify.flush() == 1
    assert asyncio.get_event_loop().time() - started < 2
    assert (await notify.unread(session, "smo"))["unread"] == 1


async def test_switching_on_twice_is_one_subscription_with_the_new_choice(session, wire):
    me = Browser()
    assert await push.subscribe(session, "smo", "Ops", me.subscription()) == ""
    assert await push.subscribe(session, "smo", "Lead", me.subscription(), urgent_only=True) == ""
    rows = (await session.execute(select(PushSubscription.added_by, PushSubscription.urgent_only))).all()
    assert [tuple(r) for r in rows] == [("Lead", True)]
    assert await push.state(session, "smo", me.endpoint) == {"on": True, "urgent_only": True}


async def test_a_technical_error_is_never_pushed(session, wire):
    """The bot's own errors are for the developers (the connector), not a
    pop-up on the team's phones."""
    sent, _ = wire
    await push.subscribe(session, "smo", "Ops", Browser().subscription())
    alerts.QUEUE.append(alerts.entry("handover_failed", "error", {"error": "gallabox said no"}))
    alerts.QUEUE.append(alerts.entry("some_job_failed", "error", {"error": "x"}))
    assert await notify.flush() == 2 and sent == []
