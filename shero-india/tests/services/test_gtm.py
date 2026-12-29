"""Google Tag Manager is on every customer page and never on the dashboard."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import order_web
from app.api.routes.pay import _page
from app.core import tenants
from app.core.config import settings, settings_for
from app.db.session import get_session
from app.services import gtm
from app.templating import TEMPLATE_DIR
from tests.admin.test_dst_admin import admin  # noqa: F401 - the same client

CUSTOMER_PAGES = ["expired", "index", "location", "party", "party_pay", "sft", "snacks", "snacks_pay"]


def test_every_business_has_the_container_by_default():
    for tenant in tenants.ALL:
        assert settings_for(tenant).gtm_id == "GTM-MT6FFJZV"


def test_head_and_body_carry_the_id():
    assert "id='+i+dl" in gtm.head() and "'GTM-MT6FFJZV'" in gtm.head()
    assert "ns.html?id=GTM-MT6FFJZV" in gtm.body()


def test_blank_turns_it_off(monkeypatch):
    monkeypatch.setattr(settings, "gtm_id", "")
    assert gtm.head() == "" and gtm.body() == ""


@pytest.mark.parametrize("value", ["GTM-X');alert(1)//", "UA-12345", "GTM-"])
def test_anything_but_a_gtm_id_is_never_written(monkeypatch, value):
    monkeypatch.setattr(settings, "gtm_id", value)
    assert gtm.head() == "" and gtm.body() == ""


@pytest.mark.parametrize("name", CUSTOMER_PAGES)
def test_every_customer_page_has_both_parts(name):
    source = (TEMPLATE_DIR / "order" / f"{name}.html").read_text(encoding="utf-8")
    head, body = source.split("</head>", 1)
    assert "{{ gtm_head() }}" in head
    assert "{{ gtm_body() }}" in body


def test_no_dashboard_template_has_it():
    for path in Path(TEMPLATE_DIR, "admin").rglob("*.html"):
        assert "gtm_" not in path.read_text(encoding="utf-8"), path


def test_the_payment_pages_have_it():
    page = _page("Payment received", "Thank you.", "SHO-261224-ABCDE").body.decode()
    assert page.index("googletagmanager.com/gtm.js") < page.index("</head>")
    assert "ns.html?id=GTM-MT6FFJZV" in page.split("<body>", 1)[1]


def test_a_rendered_menu_link_page_has_it(session, monkeypatch):
    monkeypatch.setattr(settings, "admin_session_secret", "test-secret-for-signing")
    app = FastAPI()
    app.include_router(order_web.router)
    app.dependency_overrides[get_session] = lambda: session
    page = TestClient(app).get("/order/not-a-real-link").text
    assert "'GTM-MT6FFJZV'" in page and "ns.html?id=GTM-MT6FFJZV" in page


def test_the_dashboard_does_not_load_it(admin):  # noqa: F811
    page = admin.get("/admin/").text
    assert "googletagmanager" not in page
