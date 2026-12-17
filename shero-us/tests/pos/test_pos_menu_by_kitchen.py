"""Shero POS mode: the order page's menu shows only the dishes of the open
kitchens that deliver to the customer (order_web._menu_area, live.kitchens_for).
A closed kitchen's dishes never show. Off POS mode the menu is unchanged."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app.api.routes import order_web
from app.core import tenants
from app.core.config import settings
from app.db.models import Customer, CustomerAddress, Outlet
from app.db.models.pos import PosStore, PosStoreItem
from app.services import order_link
from tests.pos.test_pos_sync import APPAM, BEANS, DRUMSTICK, TOMATO, pos_mode  # noqa: F401

# Princeton, about 27 km from the Edison kitchen: outside each other's reach.
PRINCETON = (40.3573, -74.6672)


@pytest.fixture(autouse=True)
def _signing_secret(monkeypatch):
    monkeypatch.setattr(settings, "admin_session_secret", "test-secret")


@pytest.fixture
async def far(session) -> Outlet:
    """A second kitchen, in Princeton, 10 km radius."""
    record = Outlet(code="PRINCETON", name="Shero Princeton", address_line1="1 Nassau Street",
                    city="Princeton", state="NJ", postal_code="08540", country="US",
                    latitude=PRINCETON[0], longitude=PRINCETON[1], delivery_radius_km=10.0,
                    timezone="America/New_York", slot_capacity=2, slot_length_minutes=60,
                    service_area_mode="radius",
                    operating_hours={d: [["11:00", "21:00"]]
                                     for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})
    session.add(record)
    await session.flush()
    return record


async def _store(session, outlet, menu, code, dishes, *, open_=None) -> PosStore:
    store = PosStore(outlet_id=outlet.id, store_code=code, ordering_enabled=open_,
                     categories=[], bill_components={},
                     menu_pushed_at=datetime.now(timezone.utc))
    session.add(store)
    await session.flush()
    for dish_code, in_stock in dishes.items():
        dish = menu[dish_code]
        session.add(PosStoreItem(store_id=store.id, code=dish_code.upper(), code_key=dish_code,
                                 name=dish.name, price=Decimal("150"), in_stock=in_stock,
                                 offered=True, menu_item_id=dish.id))
    await session.flush()
    return store


@pytest.fixture
async def stores(session, outlet, far, menu):
    """Edison sells Drumstick and Tomato (Beans out of stock); Princeton sells Appam."""
    edison = await _store(session, outlet, menu, "EDISON",
                          {DRUMSTICK: True, TOMATO: True, BEANS: False})
    princeton = await _store(session, far, menu, "PRINCETON", {APPAM: True})
    return edison, princeton


async def _address(session, customer, label, point, *, default=False) -> CustomerAddress:
    record = CustomerAddress(customer_id=customer.id, label=label, address_line1=f"{label} street",
                             postal_code="08820", latitude=point[0], longitude=point[1],
                             is_default=default)
    session.add(record)
    await session.flush()
    return record


async def _menu(session, customer, address=None) -> dict:
    with tenants.use(tenants.DST):
        data = await order_web.menu_json(order_link.build_token(customer.id), address,
                                         session=session)
    assert data["ok"] is True
    return data


def _dishes(data) -> set[str]:
    return {item["id"] for c in data["cuisines"] for cat in c["categories"] for item in cat["items"]}


async def test_the_menu_shows_only_the_kitchens_that_deliver_to_the_customer(
        session, customer, stores, pos_mode):
    data = await _menu(session, customer)          # the customer's shared location, by Edison

    assert _dishes(data) == {DRUMSTICK, TOMATO}    # not Princeton's Appam, not Beans (out of stock)
    assert data["area"] == {"address_id": None, "label": "Your location", "line": "",
                            "known": True, "kitchens": 1}


async def test_the_default_address_decides_and_another_can_be_picked(
        session, customer, stores, pos_mode):
    home = await _address(session, customer, "Home", PRINCETON, default=True)
    office = await _address(session, customer, "Office", (40.5200, -74.4100))

    data = await _menu(session, customer)
    assert _dishes(data) == {APPAM}
    assert data["area"]["address_id"] == str(home.id) and data["area"]["label"] == "Home"
    assert data["area"]["line"] == "Home street, 08820"

    data = await _menu(session, customer, str(office.id))
    assert _dishes(data) == {DRUMSTICK, TOMATO}
    assert data["area"]["address_id"] == str(office.id)


async def test_someone_elses_address_is_never_used(session, customer, stores, pos_mode):
    other = Customer(whatsapp_number="919800000001", name="Other")
    session.add(other)
    await session.flush()
    theirs = await _address(session, other, "Theirs", PRINCETON, default=True)

    data = await _menu(session, customer, str(theirs.id))
    assert _dishes(data) == {DRUMSTICK, TOMATO}    # the customer's own location instead
    assert data["area"]["address_id"] is None


async def test_a_closed_kitchen_shows_nothing(session, customer, stores, pos_mode):
    edison, _ = stores
    edison.ordering_enabled = False                # the POS's store toggle: off
    await session.flush()

    data = await _menu(session, customer)
    assert _dishes(data) == set()
    assert data["area"]["known"] is True and data["area"]["kitchens"] == 0

    edison.ordering_enabled = True                 # and back on
    await session.flush()
    assert _dishes(await _menu(session, customer)) == {DRUMSTICK, TOMATO}


async def test_too_far_from_every_kitchen_shows_nothing(session, customer, stores, pos_mode):
    await _address(session, customer, "Far", (39.9526, -75.1652), default=True)   # Philadelphia

    data = await _menu(session, customer)
    assert _dishes(data) == set()
    assert data["area"]["known"] is True and data["area"]["kitchens"] == 0


async def test_an_unknown_place_shows_every_open_kitchen(session, customer, stores, pos_mode):
    customer.latitude = customer.longitude = None
    _, princeton = stores
    princeton.ordering_enabled = False             # closed: still never shown
    await session.flush()

    data = await _menu(session, customer)
    assert _dishes(data) == {DRUMSTICK, TOMATO}
    assert data["area"]["known"] is False and data["area"]["address_id"] is None


async def test_off_pos_mode_the_menu_is_our_own(session, customer, stores):
    data = await _menu(session, customer)
    assert "area" not in data
    assert {DRUMSTICK, BEANS, TOMATO, APPAM} <= _dishes(data)   # our own switched-on dishes


def test_the_page_has_the_address_bar():
    html = (Path(order_web.__file__).parents[2] / "templates/order/index.html").read_text(
        encoding="utf-8")
    assert 'id="area-bar"' in html and "onSelect: followAddress" in html
    assert "/menu?address=" in html
