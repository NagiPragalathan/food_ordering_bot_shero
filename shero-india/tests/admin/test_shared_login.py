"""One sign-in with S&S India (app/admin/shared_login.py): signing in here also
signs in on S&S India's pages, a signed-in visit to the login page renews that
without a form, and signing out signs out of both."""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from itsdangerous import URLSafeTimedSerializer

from app.admin import router, shared_login
from app.admin.deps import NotAuthenticated
from app.admin.routes import auth
from app.core import tenants
from app.core.config import settings
from app.db.models import AdminUser
from app.db.session import get_primary_session, get_session
from app.main import not_authenticated_handler

SECRET = "shared-secret-0123456789abcdef"
OPS = AdminUser(id=uuid.uuid4(), email="Client@India.Shero.in", name="Client",
                password_hash="x", is_active=True, role="admin")


@pytest.fixture
def client(session, monkeypatch):
    async def check(_session, email, password):
        return OPS if password == "right" else None

    async def lookup(_session, user_id):
        return OPS if user_id == str(OPS.id) else None

    monkeypatch.setattr(auth, "authenticate", check)
    monkeypatch.setattr(auth, "get_user", lookup)
    monkeypatch.setattr(settings, "admin_session_secret", "session-secret-0123456789")
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.add_exception_handler(NotAuthenticated, not_authenticated_handler)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_primary_session] = lambda: session
    return TestClient(app, follow_redirects=False)


def _shared(response) -> list[str]:
    return [h for h in response.headers.get_list("set-cookie")
            if h.startswith(f"{shared_login.COOKIE}=")]


def _sign_in(client, next_page="/sns/admin/"):
    return client.post("/admin/login", data={"email": "client@india.shero.in",
                                             "password": "right", "next": next_page})


def test_off_without_a_secret(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_login_secret", "")
    response = _sign_in(client)
    assert response.status_code == 303 and not _shared(response)


def test_signing_in_signs_in_on_sns_too(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_login_secret", SECRET)
    response = _sign_in(client)
    assert response.status_code == 303 and response.headers["location"] == "/sns/admin/"
    [cookie] = _shared(response)
    assert "Path=/sns" in cookie and "HttpOnly" in cookie and "Max-Age=3600" in cookie
    token = cookie.split(";", 1)[0].split("=", 1)[1].strip('"')
    payload = URLSafeTimedSerializer(SECRET, salt=shared_login.SALT).loads(token)
    assert payload == {"e": "client@india.shero.in", "n": "Client", "r": "admin"}


def test_a_signed_in_visit_to_the_login_page_renews_it(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_login_secret", SECRET)
    client.cookies.set(auth.SESSION_COOKIE, auth.issue_session(OPS))
    response = client.get("/admin/login?next=/sns/admin/kitchens")
    assert response.status_code == 303
    assert response.headers["location"] == "/sns/admin/kitchens"
    assert _shared(response)


def test_signed_out_visit_shows_the_form(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_login_secret", SECRET)
    response = client.get("/admin/login?next=/sns/admin/")
    assert response.status_code == 200 and not _shared(response)


def test_a_switched_off_account_gets_the_form(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_login_secret", SECRET)
    client.cookies.set(auth.SESSION_COOKIE, auth.issue_session(OPS))
    monkeypatch.setattr(OPS, "is_active", False)
    response = client.get("/admin/login?next=/sns/admin/")
    assert response.status_code == 200 and not _shared(response)


def test_signing_out_signs_out_of_sns_too(client, monkeypatch):
    monkeypatch.setattr(settings, "shared_login_secret", SECRET)
    response = client.get("/admin/logout?next=/sns/admin/")
    [cookie] = _shared(response)
    assert "Path=/sns" in cookie and ("Max-Age=0" in cookie or "expires=" in cookie.lower())
