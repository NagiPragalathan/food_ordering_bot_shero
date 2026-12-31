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


BOTH = ("GTM-MT6FFJZV", "GTM-N6T2SV8Q")


def test_every_business_has_both_containers_by_default():
    for tenant in tenants.ALL:
        assert settings_for(tenant).gtm_id == ",".join(BOTH)


def test_head_and_body_carry_both_ids():
    assert "id='+i+dl" in gtm.head()
    for value in BOTH:
        assert f"'{value}'" in gtm.head()
        assert f"ns.html?id={value}" in gtm.body()
    assert gtm.head().count("<script>") == 2 and gtm.body().count("<noscript>") == 2


def test_one_id_still_works(monkeypatch):
    monkeypatch.setattr(settings, "gtm_id", "gtm-abc123")
    assert gtm.container_ids() == ["GTM-ABC123"]
    assert gtm.head().count("<script>") == 1 and "ns.html?id=GTM-ABC123" in gtm.body()


def test_spaces_repeats_and_empty_parts_are_ignored(monkeypatch):
    monkeypatch.setattr(settings, "gtm_id", " GTM-AAAA1 , ,gtm-aaaa1, GTM-BBBB2 ")
    assert gtm.container_ids() == ["GTM-AAAA1", "GTM-BBBB2"]


def test_a_bad_id_is_left_out_and_the_good_one_kept(monkeypatch):
    monkeypatch.setattr(settings, "gtm_id", "GTM-X');alert(1)//,GTM-GOOD12")
    assert gtm.container_ids() == ["GTM-GOOD12"]
    assert "alert" not in gtm.head() and "alert" not in gtm.body()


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
    for value in BOTH:
        assert f"ns.html?id={value}" in page.split("<body>", 1)[1]


def test_a_rendered_menu_link_page_has_it(session, monkeypatch):
    monkeypatch.setattr(settings, "admin_session_secret", "test-secret-for-signing")
    app = FastAPI()
    app.include_router(order_web.router)
    app.dependency_overrides[get_session] = lambda: session
    page = TestClient(app).get("/order/not-a-real-link").text
    for value in BOTH:
        assert f"'{value}'" in page and f"ns.html?id={value}" in page


def test_the_dashboard_does_not_load_it(admin):  # noqa: F811
    page = admin.get("/admin/").text
    assert "googletagmanager" not in page
