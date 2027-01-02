"""DASHBOARD_ONLY: one dashboard per country. With "dst" this server's
dashboard is SMO India's alone - all of its pages (Party orders among them),
no SMO US tab and no Shero Food Training tab - and the other business's
addresses open SMO India's. Without the setting, nothing changes."""

from __future__ import annotations

import re

import pytest

from app.core import tenants
from app.core.config import settings_for
from app.party import config
from tests.party.test_admin import _settings_form

PARTY = "/dst/admin/party"
SITE = "http://testserver"
EVERY_PAGE = ("/dst/admin/", "/dst/admin/menu", "/dst/admin/orders", "/dst/admin/party",
              "/dst/admin/promotions", "/dst/admin/loyalty", "/dst/admin/nudges",
              "/dst/admin/kitchens", "/dst/admin/payouts", "/dst/admin/deliveries",
              "/dst/admin/customers", "/dst/admin/bot-replies", "/dst/admin/settings",
              "/dst/admin/feedback")


def _only(monkeypatch, key: str) -> None:
    for tenant in (tenants.DEFAULT, tenants.DST):
        monkeypatch.setattr(settings_for(tenant), "dashboard_only", key)


@pytest.fixture
def india_only(monkeypatch):
    _only(monkeypatch, "dst")


def _links(page: str, *paths: str) -> list[bool]:
    return [f'href="{SITE}{path}"' in page for path in paths]


def test_without_the_setting_every_business_has_its_tab(client):
    page = client.get(PARTY).text
    assert "data-business-tabs" in page
    assert "SMO US" in page and "Shero Food Training" in page
    assert all(_links(client.get("/dst/admin/menu").text, *EVERY_PAGE))
    assert client.get("/admin/menu").status_code == 200


def test_indias_dashboard_keeps_every_one_of_its_pages(client, india_only):
    assert client.get(PARTY).status_code == 200
    page = client.get("/dst/admin/menu")
    assert page.status_code == 200, page.text[:300]
    assert all(_links(page.text, *EVERY_PAGE))


# --- DASHBOARD_PARTY_ONLY: the dashboard is Party Orders alone (india.shero.in) -----------------
# SMO India's list without Party orders and the Delivery queue (the owner, 16 Dec 2026:
# Offers, Loyalty, Kitchens, Payouts and Customers are needed too, with party data).
PARTY_SIDEBAR = ["Dashboard", "Menu", "Orders", "Offers", "Loyalty", "Nudges", "Conversations", "Kitchens",
                 "Payouts", "Customers", "Bot replies", "Settings"]


def _sidebar(html: str) -> list[str]:
    nav = html.split("<nav", 1)[1].split("Review", 1)[0]
    return re.findall(r'</svg>\s*([A-Z][A-Za-z ]+?)\s*(?:<span|</a>)', nav)


@pytest.fixture
def party_only(monkeypatch, india_only):
    for tenant in (tenants.DEFAULT, tenants.DST):
        monkeypatch.setattr(settings_for(tenant), "dashboard_party_only", True)


def test_party_orders_has_its_own_sidebar_with_only_its_pages(client):
    """Party Orders is a dashboard of its own (the owner's ask, 16 Dec 2026),
    with the setting or without it."""
    page = client.get(PARTY).text
    assert _sidebar(page) == PARTY_SIDEBAR
    assert "Party Orders India dashboard" in page
    assert "Delivery queue" not in _sidebar(page)
    for key in ("offers", "loyalty", "kitchens", "payouts", "customers"):
        assert client.get(f"{PARTY}?tab={key}").status_code == 200, key


@pytest.mark.parametrize("address", ["/dst/admin/", "/admin/", "/admin/sft", "/dst/admin/sft"])
def test_a_party_only_dashboard_opens_on_party_orders(client, party_only, address):
    reply = client.get(address)
    assert reply.status_code == 303, (address, reply.status_code)
    assert reply.headers["location"] == "/dst/admin/party"


@pytest.mark.parametrize("address", ["/dst/admin/menu", "/dst/admin/kitchens",
                                     "/dst/admin/promotions", PARTY, f"{PARTY}?tab=settings"])
def test_every_page_of_a_party_only_dashboard_has_party_orders_sidebar(
        client, party_only, address):
    page = client.get(address)
    assert page.status_code == 200, address
    assert _sidebar(page.text) == PARTY_SIDEBAR, address
    assert "Party Orders India dashboard" in page.text
    # SMO's bot badges are the ordering bot's, never shown here.
    assert "Keywords only" not in page.text


def test_signing_in_and_saving_are_left_alone_on_a_party_only_dashboard(client, party_only):
    assert client.get("/dst/admin/login").status_code == 200
    assert client.get("/admin/login").status_code == 200


def test_the_us_business_and_food_training_have_no_tab(client, india_only):
    text = client.get(PARTY).text
    assert "data-business-tabs" not in text
    assert "Shero Food Training" not in text and "SMO US" not in text


@pytest.mark.parametrize("address, opens", [
    ("/admin/", "/dst/admin/"),
    ("/admin/orders", "/dst/admin/orders"),
    ("/admin/menu", "/dst/admin/menu"),
    ("/admin/party", "/dst/admin/party"),
    ("/admin/sft", "/dst/admin/"),
    ("/dst/admin/sft", "/dst/admin/"),
])
def test_the_other_business_opens_indias_same_page(client, india_only, address, opens):
    reply = client.get(address)
    assert reply.status_code == 303, (address, reply.status_code)
    assert reply.headers["location"] == opens


@pytest.mark.parametrize("address", ["/dst/admin/", "/dst/admin/menu", "/dst/admin/orders",
                                     "/dst/admin/kitchens", "/dst/admin/promotions",
                                     "/dst/admin/customers", f"{PARTY}?tab=settings",
                                     "/dst/admin/login", "/admin/login"])
def test_indias_pages_and_signing_in_open_as_before(client, india_only, address):
    assert client.get(address).status_code == 200, address


async def test_a_form_still_saves_and_signing_out_still_signs_out(client, india_only, session, cfg):
    """Only opening a page is redirected: what a page sends goes through."""
    saved = client.post(f"{PARTY}/settings", data=_settings_form(cfg, ask_email="1"))
    assert saved.status_code == 303
    assert (await config.load(session, fresh=True)).ask_email is True
    out = client.get("/dst/admin/logout")
    assert out.status_code == 303 and "login" in out.headers["location"]


def test_a_us_only_dashboard_keeps_food_training_and_drops_india(client, monkeypatch):
    """The same setting the other way round, for the US server."""
    _only(monkeypatch, "us")
    with tenants.use(tenants.DEFAULT):
        page = client.get("/admin/menu")
    assert page.status_code == 200
    assert "Shero Food Training" in page.text and "SMO India" not in page.text
    moved = client.get("/dst/admin/orders")
    assert moved.status_code == 303 and moved.headers["location"] == "/admin/orders"
    assert client.get("/admin/sft").status_code == 200


def test_sweet_and_snacks_has_no_tab_unless_it_is_switched_on(client, party_only, monkeypatch):
    """The owner, 18 Dec 2026: no Sweet & Snacks tab on india.shero.in for now
    (DASHBOARD_SNACKS_TAB off), so the dashboard looks as it did before. Its
    pages still open at their own address."""
    page = client.get(PARTY).text
    assert "data-business-tabs" not in page
    assert "/dst/admin/snacks" not in page
    assert client.get("/dst/admin/snacks").status_code == 200
    for tenant in (tenants.DEFAULT, tenants.DST):
        monkeypatch.setattr(settings_for(tenant), "dashboard_snacks_tab", True)
    page = client.get(PARTY).text
    assert "data-business-tabs" in page and "/dst/admin/snacks" in page


def test_the_s_and_s_tab_can_open_s_and_s_india_s_own_admin(client, party_only, monkeypatch):
    """The owner, 28 Dec 2026: on india.shero.in only Party Orders and S&S,
    switching between them; S&S India's admin is the Shero US app's, on this
    same site (SNACKS_TAB_URL=/sns/admin/)."""
    for tenant in (tenants.DEFAULT, tenants.DST):
        monkeypatch.setattr(settings_for(tenant), "snacks_tab_url", "/sns/admin/")
    page = client.get(PARTY).text
    bar = page.split("data-business-tabs", 1)[1].split("</nav>", 1)[0]
    links = re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', bar)
    assert [(href, name.strip()) for href, name in links] == \
        [("/dst/admin/party", "Party Orders"), ("/sns/admin/", "S&amp;S India")]
    assert 'aria-current="page"' in bar.split("/sns/admin/", 1)[0]       # Party Orders is open
    assert "/dst/admin/snacks" not in bar


@pytest.mark.parametrize("snacks", ["", "/sns/admin/"])
def test_party_orders_us_has_a_tab_once_its_address_is_set(client, party_only, monkeypatch, snacks):
    """Asked 2 Jan 2027. A link to the US site's own party dashboard."""
    us = "https://smo.shero.us/admin/party"
    for tenant in (tenants.DEFAULT, tenants.DST):
        monkeypatch.setattr(settings_for(tenant), "snacks_tab_url", snacks)
    assert "Party Orders US" not in client.get(PARTY).text
    for tenant in (tenants.DEFAULT, tenants.DST):
        monkeypatch.setattr(settings_for(tenant), "party_us_tab_url", us)
    bar = client.get(PARTY).text.split("data-business-tabs", 1)[1].split("</nav>", 1)[0]
    assert [(href, name.strip()) for href, name in
            re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', bar)] == [
        ("/dst/admin/party", "Party Orders India"), (us, "Party Orders US"),
        *([("/sns/admin/", "S&amp;S India")] if snacks else [])]
    assert bar.count('aria-current="page"') == 1
    assert 'aria-current="page"' in bar.split(us, 1)[0]                  # India's is open
