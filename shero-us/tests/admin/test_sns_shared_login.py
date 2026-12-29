"""S&S India takes Party Orders India's sign-in (app/admin/shared_login.py):
its pages open with that app's signed cookie and no other, its own login and
logout pages hand over to that app's, and Shero US / SMO India keep their own."""

from __future__ import annotations

import time
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from itsdangerous import URLSafeTimedSerializer

from app.admin import router, shared_login
from app.admin.deps import NotAuthenticated
from app.core import tenants
from app.core.config import settings_for
from app.db.session import get_primary_session, get_session
from app.main import not_authenticated_handler

SECRET = "shared-secret-0123456789abcdef"


@pytest.fixture(autouse=True)
def sns_shared(monkeypatch):
    own = settings_for(tenants.SNS)
    monkeypatch.setattr(own, "enabled", True)
    monkeypatch.setattr(own, "database_url", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(own, "public_base_url", "http://testserver/sns")
    monkeypatch.setattr(own, "shared_login_url", "/dst/admin/login")
    monkeypatch.setattr(own, "shared_login_secret", SECRET)
    monkeypatch.setattr(settings_for(tenants.DST), "database_url", "sqlite+aiosqlite:///:memory:")


@pytest.fixture
def web(session):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.add_exception_handler(NotAuthenticated, not_authenticated_handler)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_primary_session] = lambda: session
    return TestClient(app, follow_redirects=False)


def token(secret=SECRET, email="client@india.shero.in", role="admin") -> str:
    return URLSafeTimedSerializer(secret, salt=shared_login.SALT).dumps(
        {"e": email, "n": "Client", "r": role})


def later(monkeypatch, seconds):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + seconds)


def test_signed_out_goes_to_party_orders_login_and_back(web):
    response = web.get("/sns/admin/kitchens")
    assert response.status_code == 303
    assert response.headers["location"] == "/dst/admin/login?next=%2Fsns%2Fadmin%2Fkitchens"


def test_party_orders_sign_in_opens_its_pages(web):
    web.cookies.set(shared_login.COOKIE, token())
    response = web.get("/sns/admin/")
    assert response.status_code == 200
    assert "client@india.shero.in" in response.text or "Client" in response.text


@pytest.mark.parametrize("bad", [token(secret="someone-elses-secret-000000"), "junk", ""])
def test_a_forged_or_broken_cookie_is_signed_out(web, bad):
    web.cookies.set(shared_login.COOKIE, bad)
    assert web.get("/sns/admin/").headers["location"].startswith("/dst/admin/login")


def test_after_an_hour_it_is_signed_out(web, monkeypatch):
    web.cookies.set(shared_login.COOKIE, token())
    later(monkeypatch, 3601)
    assert web.get("/sns/admin/").headers["location"].startswith("/dst/admin/login")


def test_after_half_an_hour_a_page_renews_it_but_a_form_post_still_works(web, monkeypatch):
    web.cookies.set(shared_login.COOKIE, token())
    later(monkeypatch, 1900)
    page = web.get("/sns/admin/kitchens")
    assert page.headers["location"] == "/dst/admin/login?next=%2Fsns%2Fadmin%2Fkitchens"
    post = web.post("/sns/admin/bot-replies/triggers", data={})
    assert not post.headers.get("location", "").startswith("/dst/admin/login")


def test_its_login_and_logout_pages_hand_over(web):
    form = web.get("/sns/admin/login")
    assert form.headers["location"] == "/dst/admin/login?next=%2Fsns%2Fadmin%2F"
    posted = web.post("/sns/admin/login", data={"email": "a@b.c", "password": "x"})
    assert posted.headers["location"].startswith("/dst/admin/login")
    out = web.get("/sns/admin/logout")
    assert out.headers["location"] == "/dst/admin/logout?next=%2Fsns%2Fadmin%2F"
    assert any(h.startswith(f"{shared_login.COOKIE}=") and "Path=/sns" in h
               for h in out.headers.get_list("set-cookie"))


def test_the_same_user_each_visit():
    with tenants.use(tenants.SNS):
        first, again = shared_login.read(token()), shared_login.read(token())
    assert first and again and first[0].id == again[0].id
    assert first[0].id == uuid.uuid5(uuid.NAMESPACE_URL, "shared-login:client@india.shero.in")


def test_an_executive_stays_an_executive():
    with tenants.use(tenants.SNS):
        user, _ = shared_login.read(token(role="executive"))
    assert user.is_admin is False


def test_shero_us_and_smo_india_keep_their_own_login(web):
    web.cookies.set(shared_login.COOKIE, token())
    assert web.get("/admin/").headers["location"].startswith("http://testserver/admin/login")
    assert web.get("/dst/admin/").headers["location"].startswith("http://testserver/dst/admin/login")
