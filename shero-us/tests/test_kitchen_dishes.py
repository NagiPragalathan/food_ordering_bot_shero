"""One dish on or off at one kitchen only (Shero USA, 22 Dec 2026):
PUT/GET /ops/kitchens/{code}/menu[/{sku}] (app/api/routes/ops.py) and where
it counts - the order page's menu, checkout's kitchen and the cart's prices
(services/kitchen_dishes.py). Their acceptance test, steps 1 to 6, is
test_their_acceptance_test."""

from __future__ import annotations

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import ops, order_web
from app.core import tenants
from app.core.config import settings
from app.db.models import KitchenDishOff, Outlet
from app.db.session import get_session
from app.integrations.geo.geocoder import GeoPoint
from app.services import kitchen as kitchen_service
from app.services import kitchen_dishes
from app.services import menu as menu_service
from sqlalchemy import select

pytestmark = pytest.mark.asyncio
X = "chettinad-sambar-drumstick-sambar"
Y = "chettinad-rasam-tomato-rasam"
NEAR_CUSTOMER = GeoPoint(40.5200, -74.4100, postal_code="08820")


@pytest.fixture
def api(session, monkeypatch):
    monkeypatch.setattr(settings, "ops_api_key", "k")
    app = FastAPI()
    app.include_router(ops.router)
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)
    client.headers.update({"X-Ops-Key": "k"})
    return client


@pytest_asyncio.fixture
async def second(session, outlet) -> Outlet:
    """Kitchen B: a second kitchen a little further from the customer than Edison."""
    record = Outlet(code="METUCHEN", name="Shero Metuchen", address_line1="1 Main Street",
                    city="Metuchen", state="NJ", postal_code="08840", country="US",
                    latitude=40.5432, longitude=-74.3632, delivery_radius_km=12.0,
                    timezone="America/New_York", service_area_mode="radius",
                    operating_hours=outlet.operating_hours)
    session.add(record)
    await session.flush()
    return record


def _item(body: dict, sku: str) -> dict:
    return next(i for i in body["items"] if i["sku"] == sku)


async def test_their_acceptance_test(api, session, menu, outlet, second):
    a, b = "/ops/kitchens/EDISON/menu", "/ops/kitchens/METUCHEN/menu"
    # 1. Both kitchens offer X.
    assert _item(api.get(a).json(), X)["effective"] and _item(api.get(b).json(), X)["effective"]
    assert _item(api.get(a).json(), X)["kitchen_available"] is None

    # 2. X off at A only.
    off = api.put(f"{a}/{X}", json={"is_available": False})
    assert off.status_code == 200
    assert off.json() == {"kitchen": "EDISON", "sku": X, "name": "Drumstick Sambar",
                          "is_available": False, "global_available": True,
                          "effective": False, "changed": True}
    at_a, at_b = _item(api.get(a).json(), X), _item(api.get(b).json(), X)
    assert at_a == {"sku": X, "name": "Drumstick Sambar", "global_available": True,
                    "kitchen_available": False, "effective": False}
    assert at_b["effective"] is True and at_b["kitchen_available"] is None

    # 3. A cart with X goes to B, never to A (A is nearer).
    check = await kitchen_service.check_service(session, NEAR_CUSTOMER, dishes=[X])
    assert check.is_serviceable and check.kitchen.code == "METUCHEN"
    assert (await kitchen_service.check_service(session, NEAR_CUSTOMER, dishes=[Y])
            ).kitchen.code == "EDISON"
    assert X not in await menu_service.get_by_retailer_ids(session, [X], outlet=outlet)
    assert X in await menu_service.get_by_retailer_ids(session, [X], outlet=second)

    # 5. The same call again changes nothing.
    assert api.put(f"{a}/{X}", json={"is_available": False}).json()["changed"] is False

    # 4. X on again at A.
    on = api.put(f"{a}/{X}", json={"is_available": True}).json()
    assert on["changed"] and on["effective"]
    assert _item(api.get(a).json(), X)["kitchen_available"] is None
    assert (await kitchen_service.check_service(session, NEAR_CUSTOMER, dishes=[X])
            ).kitchen.code == "EDISON"
    assert api.put(f"{a}/{X}", json={"is_available": True}).json()["changed"] is False

    # 6. Global OFF wins everywhere; global ON again keeps A's own OFF.
    api.put(f"{a}/{X}", json={"is_available": False})
    api.put(f"/ops/menu/{X}", json={"is_available": False})
    assert not _item(api.get(a).json(), X)["effective"]
    assert not _item(api.get(b).json(), X)["effective"]
    kitchen_on = api.put(f"{b}/{X}", json={"is_available": True}).json()
    assert kitchen_on["effective"] is False and kitchen_on["global_available"] is False
    api.put(f"/ops/menu/{X}", json={"is_available": True})
    assert _item(api.get(b).json(), X)["effective"] is True
    assert _item(api.get(a).json(), X) == {"sku": X, "name": "Drumstick Sambar",
                                           "global_available": True,
                                           "kitchen_available": False, "effective": False}


async def test_errors(api, session, menu, outlet):
    assert api.put(f"/ops/kitchens/NOPE/menu/{X}", json={"is_available": False}).status_code == 404
    assert api.put("/ops/kitchens/EDISON/menu/no-such", json={"is_available": False}
                   ).status_code == 404
    assert api.get("/ops/kitchens/NOPE/menu").status_code == 404
    assert api.put(f"/ops/kitchens/EDISON/menu/{X}", json={}).status_code == 422
    assert api.put(f"/ops/kitchens/EDISON/menu/{X}", json={"is_available": "maybe"}
                   ).status_code == 422
    nokey = TestClient(api.app)
    assert nokey.put(f"/ops/kitchens/EDISON/menu/{X}", json={"is_available": False}
                     ).status_code == 401
    assert nokey.get("/ops/kitchens/EDISON/menu", headers={"X-Ops-Key": "bad"}).status_code == 401
    # Nothing was stored by any of them.
    assert (await session.execute(select(KitchenDishOff))).first() is None


async def test_the_bulk_call_is_all_or_nothing(api, session, menu, outlet):
    url = "/ops/kitchens/edison/menu"
    body = api.put(url, json={"items": [{"sku": X, "is_available": False},
                                        {"sku": Y.upper(), "is_available": False}]}).json()
    assert body["kitchen"] == "EDISON" and body["changed"] == 2
    assert [i["sku"] for i in body["items"]] == [X, Y]
    assert all(i["effective"] is False for i in body["items"])
    again = api.put(url, json={"items": [{"sku": X, "is_available": False},
                                         {"sku": Y, "is_available": True}]}).json()
    assert again["changed"] == 1

    unknown = api.put(url, json={"items": [{"sku": X, "is_available": True},
                                           {"sku": "no-such", "is_available": False}]})
    assert unknown.status_code == 404 and "no-such" in unknown.json()["detail"]
    assert _item(api.get(url).json(), X)["kitchen_available"] is False   # untouched
    assert api.put(url, json={"items": [{"sku": X, "is_available": True},
                                        {"sku": X.upper(), "is_available": False}]}
                   ).status_code == 422
    assert api.put(url, json={"items": []}).status_code == 422
    assert api.put(url, json={"items": [{"sku": f"s{n}", "is_available": False}
                                        for n in range(201)]}).status_code == 422


def test_smo_india_has_no_per_kitchen_switch():
    from fastapi import HTTPException
    ops._us_only()                                   # SMO US: allowed
    with tenants.use(tenants.DST), pytest.raises(HTTPException) as refused:
        ops._us_only()
    assert refused.value.status_code == 404


async def test_the_menu_hides_a_dish_off_at_every_kitchen_that_delivers(
        session, menu, outlet, second):
    both = [outlet.id, second.id]
    names = lambda items: {i.retailer_id for i in items}   # noqa: E731
    assert X in names(await menu_service.list_items(session, "chettinad", "sambar",
                                                    outlet_ids=both))
    await kitchen_dishes.set_available(session, outlet, menu[X], False)
    assert X in names(await menu_service.list_items(session, "chettinad", "sambar",
                                                    outlet_ids=both))
    assert X not in names(await menu_service.list_items(session, "chettinad", "sambar",
                                                        outlet_ids=[outlet.id]))
    await kitchen_dishes.set_available(session, second, menu[X], False)
    assert X not in names(await menu_service.list_items(session, "chettinad", "sambar",
                                                        outlet_ids=both))
    # Without kitchens (place unknown) the whole menu, as before.
    assert X in names(await menu_service.list_items(session, "chettinad", "sambar"))

    check = await kitchen_service.check_service(session, NEAR_CUSTOMER, dishes=[X, Y])
    assert not check.is_serviceable and "Drumstick Sambar" in check.reason
    assert not check.kitchen_name           # not an out-of-area answer


async def test_the_order_page_menu_follows_the_kitchens_that_deliver(
        session, menu, outlet, second, customer):
    # Nothing switched off anywhere: the page works exactly as before.
    assert await order_web._menu_area(session, customer, None) == (None, None)
    await kitchen_dishes.set_available(session, outlet, menu[X], False)
    ids, area = await order_web._menu_area(session, customer, None)
    assert set(ids) == {outlet.id, second.id} and area is None
