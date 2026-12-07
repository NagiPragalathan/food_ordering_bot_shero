"""Admin hardening (audit phase 6, app/core/guards.py): a form sent from
another site is refused, and wrong passwords or API keys are limited."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import router
from app.core import guards, tenants
from app.core.config import settings
from tests.admin.test_login_return import client  # noqa: F401 - fixture


@pytest.fixture
def guarded(client):  # noqa: F811
    client.app.add_middleware(guards.CrossSiteGuard)
    return client


@pytest.mark.parametrize("headers, refused", [
    ({"origin": "https://evil.example"}, True),
    ({"referer": "https://evil.example/page"}, True),
    ({"origin": "http://testserver"}, False),                       # this site
    ({"origin": "https://other.example", "x-forwarded-host": "other.example"}, False),
    ({}, False),                                                     # a script: no browser cookie
])
def test_a_cross_site_admin_form_is_refused(guarded, headers, refused):
    answer = guarded.post("/admin/login", data={"email": "a@b.c", "password": "right"},
                          headers=headers)
    assert (answer.status_code == 403) is refused
    if not refused:
        assert answer.status_code == 303                             # signed in


def test_the_guard_leaves_everything_else_alone():
    assert guards.cross_site("GET", "/admin/orders", {"origin": "https://evil.example"}) == ""
    assert guards.cross_site("POST", "/webhooks/gallabox", {"origin": "https://evil.example"}) == ""
    assert guards.cross_site("POST", "/dst/admin/party", {"origin": "https://evil.example",
                                                          "host": "india.shero.in"}) == "evil.example"
    assert guards.cross_site("POST", "/dst/admin/party", {"origin": "https://india.shero.in",
                                                          "host": "india.shero.in"}) == ""


def test_five_wrong_passwords_then_a_wait(client):  # noqa: F811
    for _ in range(5):
        assert client.post("/admin/login", data={"email": "ops@x.test",
                                                 "password": "wrong"}).status_code == 401
    held = client.post("/admin/login", data={"email": "ops@x.test", "password": "right"})
    assert held.status_code == 429 and "Too many wrong tries" in held.text
    # Another account from the same address is not held up.
    assert client.post("/admin/login", data={"email": "boss@x.test",
                                             "password": "right"}).status_code == 303


def test_a_right_password_clears_the_count(client):  # noqa: F811
    for _ in range(4):
        client.post("/admin/login", data={"email": "ops@x.test", "password": "wrong"})
    assert client.post("/admin/login", data={"email": "ops@x.test",
                                             "password": "right"}).status_code == 303
    for _ in range(4):
        assert client.post("/admin/login", data={"email": "ops@x.test",
                                                 "password": "wrong"}).status_code == 401


def test_wrong_ops_keys_are_limited(monkeypatch):
    from app.api.routes import ops
    monkeypatch.setattr(settings, "ops_api_key", "ops-key-000000")
    app = FastAPI()
    app.include_router(ops.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    api = TestClient(app)
    for _ in range(20):
        assert api.get("/ops/orders", headers={"X-Ops-Key": "wrong"}).status_code == 401
    assert api.get("/ops/orders", headers={"X-Ops-Key": "wrong"}).status_code == 429
    # A key with a byte outside ASCII: a wrong key (429 now), never a crash.
    odd = ("ops-k" + chr(0xE9) + "y").encode("latin-1")
    assert api.get("/ops/orders", headers={"X-Ops-Key": odd}).status_code == 429


def test_a_non_ascii_ops_key_is_a_401_not_a_500(monkeypatch):
    from app.api.routes import ops
    monkeypatch.setattr(settings, "ops_api_key", "ops-key-000000")
    app = FastAPI()
    app.include_router(ops.router)
    odd = ("ops-k" + chr(0xE9) + "y").encode("latin-1")
    answer = TestClient(app, raise_server_exceptions=False).get(
        "/ops/orders", headers={"X-Ops-Key": odd})
    assert answer.status_code == 401


def test_the_window_passes():
    tries = guards.Attempts(limit=2, window_seconds=60)
    tries.failed("k", now=0)
    tries.failed("k", now=1)
    assert tries.blocked("k", now=2) > 0
    assert tries.blocked("k", now=62) == 0
