"""DASHBOARD_ONLY=party: a dashboard that is Party Orders' alone. Only the
India business, only Party orders and the pages it needs; the rest is left
out of the menu and the dashboard's home leads to Party orders. Without the
setting, nothing changes."""

from __future__ import annotations

import pytest

from app.core import tenants
from app.core.config import settings_for
from app.party import config
from tests.party.test_admin import _settings_form

PARTY = "/dst/admin/party"
SITE = "http://testserver"


@pytest.fixture
def party_only(monkeypatch):
    for tenant in (tenants.DEFAULT, tenants.DST):
        monkeypatch.setattr(settings_for(tenant), "dashboard_only", "party")


def _links(page: str, *paths: str) -> list[bool]:
    return [f'href="{SITE}{path}"' in page for path in paths]


def test_without_the_setting_every_section_is_there(client):
    page = client.get(PARTY).text
    assert "data-business-tabs" in page and "Shero Food Training" in page
    assert all(_links(page, "/dst/admin/orders", "/dst/admin/customers", "/dst/admin/party"))
    assert client.get("/dst/admin/menu").status_code == 200


def test_only_party_orders_and_what_it_needs_are_in_the_menu(client, party_only):
    page = client.get(PARTY)
    assert page.status_code == 200, page.text[:300]
    text = page.text
    assert all(_links(text, "/dst/admin/party", "/dst/admin/menu", "/dst/admin/kitchens",
                      "/dst/admin/promotions", "/dst/admin/settings"))
    assert not any(_links(text, "/dst/admin/orders", "/dst/admin/customers",
                          "/dst/admin/bot-replies", "/dst/admin/loyalty", "/dst/admin/nudges",
                          "/dst/admin/payouts", "/dst/admin/deliveries", "/dst/admin/feedback"))


def test_the_other_business_and_food_training_have_no_tab(client, party_only):
    text = client.get(PARTY).text
    assert "data-business-tabs" not in text
    assert "Shero Food Training" not in text and "SMO US" not in text
    # The ordering bot's "Bot off" badge is not Party Orders'.
    assert "Bot off" not in text


@pytest.mark.parametrize("address", ["/dst/admin/", "/admin/", "/admin/sft", "/admin/orders",
                                     "/admin/menu"])
def test_the_home_and_the_other_business_lead_to_party_orders(client, party_only, address):
    reply = client.get(address)
    assert reply.status_code == 303, (address, reply.status_code)
    assert reply.headers["location"] == PARTY


@pytest.mark.parametrize("address", ["/dst/admin/menu", "/dst/admin/kitchens",
                                     "/dst/admin/promotions", "/dst/admin/settings",
                                     f"{PARTY}?tab=settings", "/dst/admin/login", "/admin/login"])
def test_party_orders_own_pages_and_signing_in_still_open(client, party_only, address):
    assert client.get(address).status_code == 200, address


async def test_a_form_still_saves_and_signing_out_still_signs_out(client, party_only, session, cfg):
    """Only opening a page is redirected: what a page sends goes through."""
    saved = client.post(f"{PARTY}/settings", data=_settings_form(cfg, ask_email="1"))
    assert saved.status_code == 303
    assert (await config.load(session, fresh=True)).ask_email is True
    out = client.get("/dst/admin/logout")
    assert out.status_code == 303 and out.headers["location"] != PARTY
