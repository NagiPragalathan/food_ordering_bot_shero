"""S&S India's admin: SMO India's pages under /sns/admin, every link staying
inside S&S India, without the Shero POS; its tab opens it on its own site."""

from __future__ import annotations

import re

import pytest

from app.core import tenants
from app.core.config import settings_for
from tests.admin.test_dst_admin import admin, tabs  # noqa: F401 - the same client


@pytest.fixture(autouse=True)
def sns_on(monkeypatch):
    own = settings_for(tenants.SNS)
    monkeypatch.setattr(own, "enabled", True)
    monkeypatch.setattr(own, "database_url", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(own, "public_base_url", "http://testserver/sns")
    # SMO India too (a test's shared database is in memory: no file beside it).
    monkeypatch.setattr(settings_for(tenants.DST), "database_url", "sqlite+aiosqlite:///:memory:")


def sidebar(html: str) -> list[str]:
    return re.findall(r'</svg>\s*([A-Z][A-Za-z ]+?)\s*(?:<span|</a>)', html.split("<nav", 2)[1])


@pytest.mark.parametrize("section", ["", "menu", "orders", "promotions", "loyalty", "nudges",
                                     "kitchens", "payouts", "deliveries", "customers",
                                     "bot-replies", "settings"])
def test_every_smo_india_page_exists_for_sns(admin, section):  # noqa: F811
    assert admin.get(f"/sns/admin/{section}").status_code == 200


def test_its_sidebar_is_smo_indias_without_the_pos(admin):  # noqa: F811
    dst, sns = sidebar(admin.get("/dst/admin/").text), sidebar(admin.get("/sns/admin/").text)
    # Conversations is on SMO US, SMO India, SFT and Party Orders only.
    assert [x for x in dst if x not in sns] == ["Conversations", "Shero POS"]
    assert [x for x in sns if x not in dst] == []


def test_every_link_on_an_sns_page_stays_in_sns(admin):  # noqa: F811
    page = admin.get("/sns/admin/menu").text
    links = re.findall(r'href="(?:https?://[^/"]+)?(/(?!(?:sns/)?static/)[^"]*admin[^"]*)"',
                       page.split("data-business-tabs")[0])
    assert len(links) > 10 and all(link.startswith("/sns/admin") for link in links)
    assert "S&amp;S India Admin" in page or "S&S India Admin" in page


def test_its_admin_shows_only_its_own_site_and_the_pos_pages_are_not_its(admin):  # noqa: F811
    """Owner, 28 Dec 2026: on india.shero.in only S&S and Party Orders India
    (the Shero India app's page on the same site) - no SMO US, SMO India,
    Shero Food Training or Party Orders (US) tabs."""
    page = admin.get("/sns/admin/orders").text
    got = [(href, name.replace("&amp;", "&"), active) for href, name, active in tabs(page)]
    assert got == [("/sns/admin/orders", tenants.SNS.name, True),
                   ("/dst/admin/party", "Party Orders India", False)]
    for other in (">SMO US<", ">SMO India<", ">Shero Food Training<", ">Party Orders<"):
        assert other not in page, other
    assert admin.get("/sns/admin/pos").status_code in (303, 404)
    settings_page = admin.get("/sns/admin/settings").text
    assert "data-pos-card" not in settings_page


def test_its_tab_names_its_own_site_from_another(admin, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings_for(tenants.SNS), "public_base_url", "https://india.shero.in/sns")
    monkeypatch.setattr(settings_for(tenants.US), "public_base_url", "https://smo.shero.us")
    from_dst = dict((name, href) for href, name, _ in tabs(admin.get("/dst/admin/orders").text))
    sns_tab = from_dst.get("S&amp;S India") or from_dst.get("S&S India")
    assert sns_tab == "https://india.shero.in/sns/admin/orders"
    assert from_dst["SMO US"] == "/admin/orders"                       # as before
    # From S&S's own admin, only S&S and Party Orders India (28 Dec 2026, above).
    assert [n for _, n, _ in tabs(admin.get("/sns/admin/orders").text)][1:] == ["Party Orders India"]


def test_its_sign_in_has_a_cookie_of_its_own():
    from app.admin.auth import session_cookie

    with tenants.use(tenants.SNS):
        assert session_cookie() == "shero_admin_sns"
    with tenants.use(tenants.DST):
        assert session_cookie() == "shero_admin"                       # one sign-in, as before


def test_the_kitchen_map_falls_back_to_the_free_map(admin, monkeypatch):  # noqa: F811
    """28 Dec 2026: on india.shero.in Google refused the map key ("Oops!
    Something went wrong"); the kitchen form then draws the free OpenStreetMap
    map instead, and with no key at all it uses it straight away."""
    from app.core.config import settings_for
    monkeypatch.setattr(settings_for(tenants.SNS), "google_maps_browser_key", "AIza-test")
    page = admin.get("/sns/admin/kitchens/new").text
    assert "gm_authFailure = () => { swapping = true; useFreeMap(); }" in page
    assert "tile.openstreetmap.org" in page and "leaflet/1.9.4/leaflet.min.js" in page
    assert '{"lat": 13.0827, "lng": 80.2707}' in page                  # starts on Chennai
    monkeypatch.setattr(settings_for(tenants.SNS), "google_maps_browser_key", "")
    page = admin.get("/sns/admin/kitchens/new").text
    assert "if (!key) { useFreeMap(); return; }" in page and "map needs GOOGLE_MAPS_BROWSER_KEY" not in page
