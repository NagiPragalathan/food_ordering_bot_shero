"""Signing in to the MCP connector from the Claude app (app/connector_oauth.py):
register, an admin allows it, the code (with PKCE) for tokens, refresh, and
/mcp answers that token - and nothing works without the admin."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import connector, connector_oauth
from app.admin import router as admin_pages
from app.admin.deps import NotAuthenticated, require_admin
from app.admin.routes import auth
from app.api.routes import integration
from app.core import tenants
from app.core.config import settings_for
from app.db.models import AdminUser
from app.db.session import get_session
from app.main import not_authenticated_handler

BACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def ops():
    return AdminUser(id=uuid.uuid4(), email="ops@shero.test", name="Ops", password_hash="x",
                     is_active=True)


@pytest.fixture
def web(session, monkeypatch, ops):
    us = settings_for(tenants.US)
    monkeypatch.setattr(us, "public_base_url", "https://smo.example")
    monkeypatch.setattr(us, "admin_session_secret", "test-secret-" + "0" * 40)
    monkeypatch.setattr(us, "integration_api_key", "shk_us_key")
    monkeypatch.setattr(us, "mcp_tokens", "")

    async def get_user(_session, user_id):
        return ops if user_id == str(ops.id) else None

    @contextlib.asynccontextmanager
    async def primary():
        yield None

    monkeypatch.setattr(connector_oauth, "get_user", get_user)
    monkeypatch.setattr(connector_oauth, "primary_session_scope", primary)

    api = FastAPI()
    api.include_router(integration.router)
    api.add_middleware(tenants.TenantPathMiddleware)
    api.dependency_overrides[get_session] = lambda: session
    monkeypatch.setattr(connector, "target_app", api)

    server = connector.Server()

    @contextlib.asynccontextmanager
    async def lifespan(_):
        async with server.running():
            yield

    app = FastAPI(lifespan=lifespan)
    app.include_router(admin_pages)              # the layout links to the other pages
    app.include_router(connector_oauth.router)
    app.include_router(connector_oauth.admin_router, prefix="/admin")
    app.add_exception_handler(NotAuthenticated, not_authenticated_handler)
    app.dependency_overrides[require_admin] = lambda: ops
    app.add_middleware(connector.Connector, server=server)
    app.add_middleware(tenants.TenantPathMiddleware)
    with TestClient(app, follow_redirects=False) as client:
        yield client


def register(web, method="none"):
    answer = web.post("/oauth/register", json={"redirect_uris": [BACK], "client_name": "Claude",
                                                "token_endpoint_auth_method": method})
    assert answer.status_code == 201, answer.text
    return answer.json()


def allow(web, client_id, decision="allow"):
    page = web.get("/admin/connector/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": BACK,
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "s1",
        "scope": "read", "resource": "https://smo.example/mcp"})
    assert page.status_code == 200 and "Allow" in page.text and "Claude" in page.text
    back = web.post("/admin/connector/authorize", data={
        "client_id": client_id, "redirect_uri": BACK, "state": "s1",
        "code_challenge": CHALLENGE, "decision": decision})
    assert back.status_code == 303
    location = back.headers["location"]
    assert location.startswith(BACK + "?")
    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


def tokens(web, client_id, code, verifier=VERIFIER, **extra):
    return web.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                          "redirect_uri": BACK, "client_id": client_id,
                                          "code_verifier": verifier, **extra})


def tools(web, token):
    return web.post("/mcp", headers={**ACCEPT, "Authorization": f"Bearer {token}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})


def test_the_claude_app_finds_how_to_sign_in(web):
    resource = web.get("/.well-known/oauth-protected-resource").json()
    assert resource["resource"] == "https://smo.example/mcp"
    assert resource["authorization_servers"] == ["https://smo.example"]
    server = web.get("/.well-known/oauth-authorization-server").json()
    assert server["authorization_endpoint"] == "https://smo.example/admin/connector/authorize"
    assert server["token_endpoint"] == "https://smo.example/oauth/token"
    assert server["registration_endpoint"] == "https://smo.example/oauth/register"
    assert server["code_challenge_methods_supported"] == ["S256"]
    refused = tools(web, "nope")
    assert refused.status_code == 401
    assert 'resource_metadata="https://smo.example/.well-known/oauth-protected-resource"' in \
        refused.headers["www-authenticate"]


def test_sign_in_end_to_end(web):
    client_id = register(web)["client_id"]
    back = allow(web, client_id)
    assert back["state"] == "s1" and back["code"]
    # The wrong verifier (PKCE) gets nothing; the right one, tokens.
    assert tokens(web, client_id, back["code"], verifier="w" * 64).json()["error"] == "invalid_grant"
    got = tokens(web, client_id, back["code"]).json()
    assert got["token_type"] == "Bearer" and got["expires_in"] == 3600
    # A code works once.
    assert tokens(web, client_id, back["code"]).json()["error"] == "invalid_grant"
    # The token opens /mcp.
    assert tools(web, got["access_token"]).status_code == 200
    # A refresh gives new tokens that work too.
    again = web.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                           "refresh_token": got["refresh_token"]}).json()
    assert tools(web, again["access_token"]).status_code == 200


def test_an_admin_switched_off_loses_access(web, ops):
    client_id = register(web)["client_id"]
    got = tokens(web, client_id, allow(web, client_id)["code"]).json()
    ops.is_active = False
    assert tools(web, got["access_token"]).status_code == 401
    refresh = web.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                             "refresh_token": got["refresh_token"]})
    assert refresh.json()["error"] == "invalid_grant"


def test_cancel_returns_a_refusal(web):
    client_id = register(web)["client_id"]
    back = allow(web, client_id, decision="deny")
    assert back["error"] == "access_denied" and "code" not in back


def test_a_client_with_a_secret_must_send_it(web):
    client = register(web, method="client_secret_post")
    code = allow(web, client["client_id"])["code"]
    assert tokens(web, client["client_id"], code, client_secret="wrong").status_code == 401
    code = allow(web, client["client_id"])["code"]
    ok = tokens(web, client["client_id"], code, client_secret=client["client_secret"])
    assert ok.status_code == 200 and ok.json()["access_token"]


def test_tokens_are_not_interchangeable(web):
    one = register(web)["client_id"]
    two = register(web, method="none")
    # Another client cannot use this client's code.
    code = allow(web, one)["code"]
    other = web.post("/oauth/register", json={"redirect_uris": [BACK], "client_name": "Other",
                                              "token_endpoint_auth_method": "none"}).json()
    assert tokens(web, other["client_id"], code).json()["error"] == "invalid_grant"
    # A refresh token is not an access token, nor a code.
    got = tokens(web, one, allow(web, one)["code"]).json()
    assert tools(web, got["refresh_token"]).status_code == 401
    assert tokens(web, one, got["access_token"]).json()["error"] == "invalid_grant"
    assert two["client_id"] != one


@pytest.mark.parametrize("uris", [["http://evil.example/cb"], [], ["notaurl"],
                                  ["https://ok.example/cb#frag"]])
def test_only_safe_return_links_register(web, uris):
    answer = web.post("/oauth/register", json={"redirect_uris": uris})
    assert answer.status_code == 400


def test_a_link_it_did_not_register_is_never_followed(web):
    client_id = register(web)["client_id"]
    page = web.get("/admin/connector/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": "https://evil.example/cb",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256"})
    assert page.status_code == 400 and "location" not in page.headers
    forged = web.get("/admin/connector/authorize", params={
        "response_type": "code", "client_id": "made-up", "redirect_uri": BACK,
        "code_challenge": CHALLENGE, "code_challenge_method": "S256"})
    assert forged.status_code == 400 and "not registered" in forged.text
    no_pkce = web.get("/admin/connector/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": BACK})
    assert no_pkce.status_code == 303 and "error=invalid_request" in no_pkce.headers["location"]


def test_a_long_sign_in_link_survives_the_login():
    long = "/admin/connector/authorize?client_id=" + "x" * 1500 + "&state=s"
    assert auth.safe_next(long) == long
