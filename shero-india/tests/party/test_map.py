"""The party page's map: the venue is chosen with a pin. The address at the
pin and a searched place come from the server; the pin is kept on the order
when it marks the address given, and is what a kitchen's distance is measured
from. The serving time is a 12-hour picker on the page."""

from __future__ import annotations

import json

from app.db.models import Outlet
from app.integrations.geo.geocoder import GeoPoint
from app.party import web
from app.services import delivery_address
from tests.party.conftest import to_link
from tests.party.test_web import _event

ANNA_NAGAR = (13.0850, 80.2101)            # the test kitchen
NEAR = (13.0901, 80.2170)                  # under a kilometre from it
COIMBATORE = (11.0168, 76.9558)
ADDRESS = "Lakshmi Hall, 4 Mount Road, Chennai"


def _pin(client, order, at, code="600001", address=ADDRESS):
    return client.post(f"/dst/party/{order.token}/location", json={
        "postal_code": code, "address": address, "latitude": at[0], "longitude": at[1]}).json()


def _found(monkeypatch, target, name, point):
    async def lookup(*args, **kwargs):
        return point
    monkeypatch.setattr(target, name, lookup)


# --- the two lookups the map uses ---------------------------------------------------------
async def test_the_address_at_the_pin_fills_the_form(session, cfg, rec, client, monkeypatch):
    order = await to_link(session, cfg)
    url = f"/dst/party/{order.token}/locate"
    nothing = client.get(url, params={"lat": 13.08, "lng": 80.21}).json()
    assert not nothing["ok"] and "type it" in nothing["error"]

    _found(monkeypatch, web, "reverse_geocode", GeoPoint(
        13.08, 80.21, address_line="12 Anna Salai, Teynampet, Chennai", postal_code="600018",
        city="Chennai"))
    found = client.get(url, params={"lat": 13.08, "lng": 80.21}).json()
    assert found == {"ok": True, "address": "12 Anna Salai, Teynampet, Chennai",
                     "postal_code": "600018", "city": "Chennai"}
    assert not client.get(url, params={"lat": 130, "lng": 80.21}).json()["ok"]
    assert client.get("/dst/party/not-a-link/locate", params={"lat": 1, "lng": 1}).json()["gone"]


async def test_a_searched_place_moves_the_map(session, cfg, rec, client, monkeypatch):
    order = await to_link(session, cfg)
    url = f"/dst/party/{order.token}/search"
    assert "little more" in client.get(url, params={"q": "ab"}).json()["error"]
    assert "could not find" in client.get(url, params={"q": "Nowhere Hall"}).json()["error"]

    _found(monkeypatch, web, "geocode_address", GeoPoint(
        13.0418, 80.2341, address_line="Sri Lakshmi Mahal, T. Nagar, Chennai", postal_code="600017"))
    found = client.get(url, params={"q": "Sri Lakshmi Mahal T Nagar"}).json()
    assert found == {"ok": True, "lat": 13.0418, "lng": 80.2341,
                     "address": "Sri Lakshmi Mahal, T. Nagar, Chennai", "postal_code": "600017"}


async def test_a_lookup_that_breaks_says_so_and_the_address_can_be_typed(
        session, cfg, rec, client, monkeypatch):
    order = await to_link(session, cfg)

    async def broken(*args, **kwargs):
        raise RuntimeError("the map service is down")
    monkeypatch.setattr(web, "reverse_geocode", broken)
    monkeypatch.setattr(web, "geocode_address", broken)
    assert not client.get(f"/dst/party/{order.token}/locate",
                          params={"lat": 13.08, "lng": 80.21}).json()["ok"]
    assert not client.get(f"/dst/party/{order.token}/search", params={"q": "Mount Road"}).json()["ok"]


# --- the pin and the delivery check -------------------------------------------------------
async def test_the_pin_is_kept_on_the_order(session, cfg, rec, client, kitchen):
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    saved = _pin(client, order, NEAR)
    assert saved["ok"] and saved["serviceable"]
    assert (order.latitude, order.longitude) == NEAR
    assert saved["location"]["latitude"] == NEAR[0] and saved["location"]["longitude"] == NEAR[1]
    page = client.get(f"/dst/party/{order.token}").text
    maps = json.loads(page.split('id="party-maps" type="application/json">')[1].split("</script>")[0])
    assert maps["start"] == {"lat": NEAR[0], "lng": NEAR[1], "zoom": 17}      # reopens on the pin


async def test_a_kitchen_that_delivers_by_distance_is_measured_from_the_pin(
        session, cfg, rec, client, kitchen):
    """No PIN code list: only where the pin is says whether it is in reach."""
    kitchen.service_area_mode, kitchen.service_zips = "radius", []
    await session.flush()
    order = await to_link(session, cfg)
    _event(client, order, cfg)

    near = _pin(client, order, NEAR, code="600040")
    assert near["ok"] and near["serviceable"] and order.outlet_name == "Shero Anna Nagar"
    far = _pin(client, order, COIMBATORE, code="641001")
    assert far["ok"] and not far["serviceable"] and order.outlet_id is None
    # Without a pin (and no map lookups in tests) nothing can be measured.
    typed = client.post(f"/dst/party/{order.token}/location",
                        json={"postal_code": "600040", "address": ADDRESS}).json()
    assert typed["ok"] and not typed["serviceable"] and order.latitude is None


async def test_a_pin_far_from_the_pin_code_given_is_set_aside(
        session, cfg, rec, client, kitchen, monkeypatch):
    """The pin is in Coimbatore, the PIN code typed is Chennai's: the address
    given is what counts, and the pin is not kept as the door."""
    _found(monkeypatch, delivery_address, "geocode_postal_code",
           GeoPoint(*ANNA_NAGAR, postal_code="600001"))
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    saved = _pin(client, order, COIMBATORE, code="600001")
    assert saved["ok"] and saved["serviceable"]            # by its PIN code, as typed
    assert order.latitude is None and order.longitude is None
    assert saved["location"]["latitude"] is None


async def test_a_pin_that_is_not_a_place_is_ignored(session, cfg, rec, client, kitchen):
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    for bad in ((999, 80.2), ("north", "east"), (None, 80.2)):
        saved = client.post(f"/dst/party/{order.token}/location", json={
            "postal_code": "600001", "address": ADDRESS, "latitude": bad[0], "longitude": bad[1]}).json()
        assert saved["ok"] and saved["serviceable"] and order.latitude is None


async def test_the_pin_still_counts_when_the_address_cannot_be_looked_up(
        session, cfg, rec, client, kitchen, monkeypatch):
    kitchen.service_area_mode, kitchen.service_zips = "radius", []
    await session.flush()

    async def broken(*args, **kwargs):
        raise RuntimeError("the map service is down")
    monkeypatch.setattr(delivery_address, "locate", broken)
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    saved = _pin(client, order, NEAR, code="600040")
    assert saved["ok"] and saved["serviceable"] and (order.latitude, order.longitude) == NEAR


# --- the page ---------------------------------------------------------------------------
async def test_the_page_has_the_map_and_opens_it_on_the_kitchen(session, cfg, rec, client, kitchen):
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/{order.token}").text
    assert 'id="map"' in page and 'id="locate-me"' in page and 'id="loc-search"' in page
    maps = json.loads(page.split('id="party-maps" type="application/json">')[1].split("</script>")[0])
    assert maps["start"] == {"lat": ANNA_NAGAR[0], "lng": ANNA_NAGAR[1], "zoom": 12}
    assert maps["country"] == "IN"


async def test_with_no_kitchen_the_map_opens_on_the_country(session, cfg, rec, client):
    assert (await session.execute(Outlet.__table__.select())).first() is None
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/{order.token}").text
    maps = json.loads(page.split('id="party-maps" type="application/json">')[1].split("</script>")[0])
    assert maps["start"] == {"lat": 22.5, "lng": 79.0, "zoom": 4}


async def test_the_serving_time_is_a_twelve_hour_picker(session, cfg, rec, client):
    """Not the browser's own time box, which follows the phone's clock
    setting: hour, minute and AM/PM, always."""
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/{order.token}").text
    assert 'type="time"' not in page
    # One for each meal session, drawn by the page's script.
    assert 'data-s-hour="' in page and 'data-s-minute="' in page
    assert "['AM', 'PM']" in page and 'data-s-ampm="' in page


async def test_the_team_can_open_the_pin_in_a_map(session, cfg, rec, client, kitchen):
    order = await to_link(session, cfg)
    _event(client, order, cfg)
    page = f"/dst/admin/party?order={order.number}"
    assert "data-party-pin" not in client.get(page).text
    _pin(client, order, NEAR)
    text = client.get(page).text
    assert f"https://www.google.com/maps?q={NEAR[0]},{NEAR[1]}" in text and "data-party-pin" in text
