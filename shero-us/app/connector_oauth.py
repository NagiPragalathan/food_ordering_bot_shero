"""Sign-in for the MCP connector (app/connector.py), so it can be added in the
Claude app as a custom connector: OAuth 2.1 with PKCE and dynamic client
registration, as the MCP spec (2025-06-18) asks.

    /.well-known/oauth-protected-resource   which server signs people in
    /.well-known/oauth-authorization-server where its endpoints are
    /oauth/register                         a client (the Claude app) registers
    /admin/connector/authorize              a Shero admin signs in and allows it
    /oauth/token                            the code (or a refresh token) for tokens

Nothing is stored: clients, codes and tokens are signed with the admin
session secret (as the admin login is), so a deploy or restart loses nothing.
Each access token names the admin who allowed it, and is checked against
that admin on every call: switching an admin off ends their access within
the hour at most (a refresh fails at once). A code works once (remembered in
memory for its 5 minutes; this is a single process).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from typing import Any
from urllib.parse import unquote_plus, urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.auth import get_user
from app.admin.deps import render, require_admin
from app.core import guards, tenants
from app.core.config import is_unset, settings
from app.core.logging import get_logger
from app.db.models import AdminUser
from app.db.session import primary_session_scope

log = get_logger(__name__)

SCOPE = "read"
CODE_SECONDS = 5 * 60
ACCESS_SECONDS = 60 * 60
REFRESH_SECONDS = 30 * 24 * 60 * 60
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Cache-Control": "no-store"}

router = APIRouter(tags=["connector"])
admin_router = APIRouter(prefix="/connector", tags=["admin"])

_used_codes: dict[str, float] = {}


# --- signing ---------------------------------------------------------------------------
def base_url() -> str:
    with tenants.use(tenants.US):
        return settings.public_base_url.rstrip("/")


def resource_url() -> str:
    return base_url() + "/mcp"


def _secret() -> str:
    with tenants.use(tenants.US):
        secret = settings.admin_session_secret
    if is_unset(secret):
        raise RuntimeError("ADMIN_SESSION_SECRET is not set")
    return secret


def _signer(kind: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(_secret(), salt=f"mcp-oauth-{kind}")


def _read(kind: str, value: str | None, max_age: int | None = None) -> dict | None:
    if not value:
        return None
    try:
        data = _signer(kind).loads(value, max_age=max_age)
    except (BadSignature, SignatureExpired, RuntimeError):
        return None
    return data if isinstance(data, dict) else None


def _tag(client_id: str) -> str:
    """A short fingerprint of a client id, kept in its codes and tokens."""
    return hashlib.sha256(client_id.encode()).hexdigest()[:20]


def client_secret(client_id: str) -> str:
    return hmac.new(_secret().encode(), b"mcp-client|" + client_id.encode(),
                    hashlib.sha256).hexdigest()


def read_client(client_id: str | None) -> dict | None:
    return _read("client", client_id)


def pkce_ok(verifier: str, challenge: str) -> bool:
    if not (43 <= len(verifier or "") <= 128):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    return hmac.compare_digest(digest.decode(), challenge or "")


def _fresh_code(code: str) -> bool:
    """True the first time a code is used, never again."""
    now = time.monotonic()
    for stale in [k for k, at in _used_codes.items() if now - at > CODE_SECONDS * 2]:
        _used_codes.pop(stale, None)
    key = hashlib.sha256(code.encode()).hexdigest()
    if key in _used_codes:
        return False
    _used_codes[key] = now
    return True


async def user_of_token(token: str) -> AdminUser | None:
    """The active admin an access token speaks for, or None."""
    data = _read("access", token, ACCESS_SECONDS)
    if not data or not data.get("u"):
        return None
    async with primary_session_scope() as session:
        user = await get_user(session, data["u"])
    return user if user is not None and user.is_active else None


def _who(user: AdminUser) -> str:
    return (user.name or user.email or "admin")[:60]


# --- discovery -------------------------------------------------------------------------
def _json(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=CORS)


def _error(error: str, description: str, status: int = 400) -> JSONResponse:
    return _json({"error": error, "error_description": description}, status)


@router.options("/.well-known/{rest:path}", include_in_schema=False)
@router.options("/oauth/{rest:path}", include_in_schema=False)
async def preflight(rest: str) -> Response:
    return Response(status_code=204, headers=CORS)


@router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
@router.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
async def protected_resource() -> JSONResponse:
    return _json({"resource": resource_url(), "authorization_servers": [base_url()],
                  "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"],
                  "resource_name": "Shero (SMO US, SMO India and SFT, read-only)"})


@router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
@router.get("/.well-known/oauth-authorization-server/mcp", include_in_schema=False)
async def authorization_server() -> JSONResponse:
    base = base_url()
    return _json({
        "issuer": base,
        "authorization_endpoint": f"{base}/admin/connector/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(AUTH_METHODS),
        "scopes_supported": [SCOPE],
    })


# --- registration ----------------------------------------------------------------------
def _redirect_ok(uri: str) -> bool:
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.fragment or not parts.netloc:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")


@router.post("/oauth/register", include_in_schema=False)
async def register(request: Request) -> JSONResponse:
    try:
        meta = await request.json()
    except ValueError:
        return _error("invalid_client_metadata", "Send the client metadata as JSON.")
    if not isinstance(meta, dict):
        return _error("invalid_client_metadata", "Send the client metadata as JSON.")
    uris = meta.get("redirect_uris")
    if (not isinstance(uris, list) or not uris or len(uris) > 10
            or not all(isinstance(u, str) and len(u) <= 500 and _redirect_ok(u) for u in uris)):
        return _error("invalid_redirect_uri", "redirect_uris: https links (or localhost).")
    method = meta.get("token_endpoint_auth_method") or "client_secret_post"
    if method not in AUTH_METHODS:
        return _error("invalid_client_metadata", f"token_endpoint_auth_method: one of {AUTH_METHODS}.")
    name = str(meta.get("client_name") or "MCP client")[:80]
    # x: each registration its own id, even two identical ones in one second.
    client_id = _signer("client").dumps({"r": uris, "n": name, "a": method,
                                         "x": secrets.token_hex(6)})
    body = {"client_id": client_id, "client_id_issued_at": int(time.time()),
            "redirect_uris": uris, "client_name": name, "token_endpoint_auth_method": method,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "scope": SCOPE}
    if method != "none":
        body["client_secret"] = client_secret(client_id)
        body["client_secret_expires_at"] = 0
    log.info("mcp_client_registered", client=name, auth=method)
    return _json(body, 201)


# --- the admin allows it ---------------------------------------------------------------
def _back(redirect_uri: str, **params: str) -> RedirectResponse:
    joiner = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(redirect_uri + joiner + urlencode({k: v for k, v in params.items() if v}),
                            status_code=303)


def _check(client_id: str, redirect_uri: str) -> tuple[dict | None, str]:
    """The client, or None and why: shown on the page, never sent to a
    redirect_uri we have not checked."""
    client = read_client(client_id)
    if client is None:
        return None, "This app is not registered here. Remove the connector and add it again."
    if redirect_uri not in client.get("r", []):
        return None, "This app asked to return somewhere it did not register."
    return client, ""


def _refuse_page(request: Request, user: AdminUser, why: str) -> HTMLResponse:
    return render(request, "admin/connector_authorize.html",
                  {"current_user": user, "problem": why}, status_code=400)


@admin_router.get("/authorize", name="admin_connector_authorize")
async def authorize(request: Request, response_type: str = "", client_id: str = "",
                    redirect_uri: str = "", code_challenge: str = "",
                    code_challenge_method: str = "", state: str = "", scope: str = "",
                    current_user: AdminUser = Depends(require_admin)):
    client, why = _check(client_id, redirect_uri)
    if client is None:
        return _refuse_page(request, current_user, why)
    if response_type != "code":
        return _back(redirect_uri, error="unsupported_response_type", state=state)
    if code_challenge_method != "S256" or not code_challenge:
        return _back(redirect_uri, error="invalid_request", state=state,
                     error_description="PKCE with S256 is required.")
    return render(request, "admin/connector_authorize.html", {
        "current_user": current_user, "problem": "", "client_name": client.get("n", "MCP client"),
        "returns_to": urlsplit(redirect_uri).hostname or "",
        "fields": {"client_id": client_id, "redirect_uri": redirect_uri, "state": state,
                   "code_challenge": code_challenge, "scope": scope}})


@admin_router.post("/authorize", name="admin_connector_allow")
async def allow(request: Request, client_id: str = Form(""), redirect_uri: str = Form(""),
                state: str = Form(""), code_challenge: str = Form(""), decision: str = Form(""),
                current_user: AdminUser = Depends(require_admin)):
    client, why = _check(client_id, redirect_uri)
    if client is None:
        return _refuse_page(request, current_user, why)
    if decision != "allow":
        log.info("mcp_connector_denied", by=_who(current_user), client=client.get("n"))
        return _back(redirect_uri, error="access_denied", state=state)
    code = _signer("code").dumps({"u": str(current_user.id), "c": _tag(client_id),
                                  "r": redirect_uri, "p": code_challenge})
    log.info("mcp_connector_allowed", by=_who(current_user), client=client.get("n"))
    return _back(redirect_uri, code=code, state=state)


# --- tokens ----------------------------------------------------------------------------
def _tokens(user_id: str, client_id: str) -> dict:
    tag = _tag(client_id)
    return {"access_token": _signer("access").dumps({"u": user_id, "c": tag}),
            "token_type": "Bearer", "expires_in": ACCESS_SECONDS, "scope": SCOPE,
            "refresh_token": _signer("refresh").dumps({"u": user_id, "c": tag})}


def _client_from(request: Request, form) -> tuple[str, str]:
    """client_id and client_secret, from the form or HTTP Basic."""
    client_id = str(form.get("client_id") or "")
    secret = str(form.get("client_secret") or "")
    auth = request.headers.get("authorization", "")
    if auth[:6].lower() == "basic ":
        try:
            pair = base64.b64decode(auth[6:].strip()).decode()
            basic_id, _, basic_secret = pair.partition(":")
            client_id, secret = unquote_plus(basic_id), unquote_plus(basic_secret)
        except (ValueError, UnicodeDecodeError):
            pass
    return client_id, secret


@router.post("/oauth/token", include_in_schema=False)
async def token(request: Request) -> JSONResponse:
    who = "oauth|" + guards.client_of(request)
    if guards.API_KEYS.blocked(who):
        return _error("invalid_request", "Too many failed tries; wait.", 429)
    form = await request.form()
    client_id, secret = _client_from(request, form)
    client = read_client(client_id)
    if client is None or (client.get("a", "none") != "none"
                          and not hmac.compare_digest(secret.encode(),
                                                      client_secret(client_id).encode())):
        guards.API_KEYS.failed(who)
        return _error("invalid_client", "Unknown client or wrong secret.", 401)
    grant = str(form.get("grant_type") or "")

    if grant == "authorization_code":
        code = str(form.get("code") or "")
        data = _read("code", code, CODE_SECONDS)
        if (not data or data.get("c") != _tag(client_id)
                or data.get("r") != str(form.get("redirect_uri") or "")
                or not pkce_ok(str(form.get("code_verifier") or ""), data.get("p", ""))):
            guards.API_KEYS.failed(who)
            return _error("invalid_grant", "The code is wrong, used or expired.")
        if not _fresh_code(code):
            return _error("invalid_grant", "The code was used already.")
        user_id = data["u"]
    elif grant == "refresh_token":
        data = _read("refresh", str(form.get("refresh_token") or ""), REFRESH_SECONDS)
        if not data or data.get("c") != _tag(client_id):
            guards.API_KEYS.failed(who)
            return _error("invalid_grant", "The refresh token is wrong or expired.")
        user_id = data["u"]
    else:
        return _error("unsupported_grant_type", "authorization_code or refresh_token.")

    async with primary_session_scope() as session:
        user = await get_user(session, user_id)
    if user is None or not user.is_active:
        return _error("invalid_grant", "That admin can no longer sign in.")
    return _json(_tokens(user_id, client_id))
