"""DST India delivers to the customer's map pin (locale.map_pin_required).

December 2026: every paid SMO India order's saved address had no pin. The
page dropped the pin as soon as the customer corrected the street, the server
then geocoded the typed text ("Ambattur, Chennai", "#14, Madha Koil Street"),
which in India comes back as the PIN code's centre, and the rider was sent
there. Now no Indian address is saved or ordered to without a pin, and the
pin is never traded for the typed text. Shero US keeps the typed address as
the truth (tests/services/test_pin_vs_address.py).
"""

from __future__ import annotations

import pytest

from app.api.routes import order_web
from app.core import locale
from app.core.config import settings
from app.integrations.geo.geocoder import GeoPoint
from app.services import addresses, delivery_address, order_link
from app.services.addresses import AddressError
from tests.services.test_out_of_area import FakeRequest

# A door in Chromepet; the centre of its PIN code 600044 about 1.3 km away;
# and where the typed street is found, 3 km off (a same-named street).
DOOR = (12.9516, 80.1462)
PIN_CENTRE = GeoPoint(12.9600, 80.1383, postal_code="600044", source="google")
TYPED = GeoPoint(12.9780, 80.1462, postal_code="600044", street="14 Madha Koil Street",
                 source="google")
# A pin dropped in Coimbatore for a Chennai PIN code: a mistake, not the door.
ELSEWHERE = (11.0168, 76.9558)
HOME = {"label": "Home", "address_line1": "#14, Madha Koil Street, Nagalkeni",
        "postal_code": "600044"}


@pytest.fixture
def india(monkeypatch):
    monkeypatch.setattr(settings, "country_code", "IN")


@pytest.fixture
def geocoder(monkeypatch):
    """The typed street is found 3 km from the door; the PIN code at its centre."""
    async def street(*args, **kwargs):
        return TYPED

    async def pin_code(*args, **kwargs):
        return PIN_CENTRE
    monkeypatch.setattr(delivery_address, "geocode_address", street)
    monkeypatch.setattr(delivery_address, "geocode_postal_code", pin_code)


def test_only_india_requires_the_pin(monkeypatch):
    monkeypatch.setattr(settings, "country_code", "US")
    assert locale.map_pin_required() is False
    monkeypatch.setattr(settings, "country_code", "in")
    assert locale.map_pin_required() is True


def test_an_indian_address_without_a_pin_is_not_saved(india):
    with pytest.raises(AddressError, match="📍"):
        addresses.clean(HOME)
    with pytest.raises(AddressError, match="📍"):
        addresses.clean({**HOME, "latitude": DOOR[0]})              # half a pin is no pin
    fields = addresses.clean({**HOME, "latitude": DOOR[0], "longitude": DOOR[1]})
    assert (fields["latitude"], fields["longitude"]) == DOOR


def test_a_us_address_without_a_pin_is_still_saved():
    assert addresses.clean({**HOME, "postal_code": "08820"})["latitude"] is None


async def _locate(pin):
    return await delivery_address.locate(street="14 Madha Koil Street", postal_code="600044",
                                         latitude=pin[0], longitude=pin[1])


async def test_the_pin_is_never_traded_for_the_typed_street(india, geocoder):
    """The typed street is found 3 km off: the door the customer pinned wins."""
    point = await _locate(DOOR)
    assert (point.source, point.latitude, point.longitude) == ("pin", *DOOR)


async def test_a_pin_in_another_town_is_still_set_aside_for_its_pin_code(india, geocoder):
    assert await _locate(ELSEWHERE) is PIN_CENTRE


async def test_in_the_us_a_pin_far_from_the_typed_street_still_gives_way(geocoder):
    assert await _locate(DOOR) is TYPED


async def test_an_old_address_without_a_pin_must_be_pinned_before_ordering(
        session, customer, india, monkeypatch):
    """Saved before pins were required: check, quote and confirm all refuse it,
    before any courier quote, so the rider is never sent to a PIN code's centre."""
    monkeypatch.setattr(settings, "admin_session_secret", "test-secret")
    monkeypatch.setattr(order_web, "_clean_cart", lambda lines: [{"retailer_id": "x"}])
    monkeypatch.setattr(settings, "country_code", "US")              # saved the old way
    old = await addresses.save(session, customer, HOME)
    monkeypatch.setattr(settings, "country_code", "IN")
    assert old.latitude is None

    token = order_link.build_token(customer.id)
    for step in ("check_address", "quote", "confirm"):
        data = await getattr(order_web, step)(
            FakeRequest({"address_id": str(old.id), "slot_id": "x"}), token, session=session)
        assert data == {"ok": False, "error": addresses.PIN_TO_ORDER}, step

    pinned = await addresses.save(session, customer, {**HOME, "latitude": DOOR[0],
                                                      "longitude": DOOR[1]},
                                  address_id=old.id)
    addresses.require_pin(pinned)                                    # no longer refused


# --- the WhatsApp chat --------------------------------------------------------------
class FakeChat:
    """Just enough of FlowContext for the location step."""

    def __init__(self, customer, *, text="", latitude=None, longitude=None, data=None):
        from types import SimpleNamespace
        self.customer, self.text, self.data = customer, text, dict(data or {})
        self.event = SimpleNamespace(latitude=latitude, longitude=longitude)
        self.asked, self.step = [], None

    def get(self, key):
        return self.data.get(key)

    def put(self, **values):
        self.data.update(values)

    async def request_location(self, body):
        self.asked.append(body)

    def goto(self, step):
        self.step = step


@pytest.fixture
def served(monkeypatch):
    """Records confirm_service instead of checking kitchens."""
    from app.services.conversation.handlers import location
    calls = []

    async def confirm(ctx):
        calls.append((ctx.customer.latitude, ctx.customer.longitude))
    monkeypatch.setattr(location, "confirm_service", confirm)
    return calls


async def test_the_chat_asks_for_a_shared_pin_not_a_typed_pin_code(customer, india, served):
    from app.services.conversation import prompts as p
    from app.services.conversation.handlers import location
    chat = FakeChat(customer, text="600044")
    await location.handle_location(chat)
    assert chat.asked == [p.ASK_EXACT_PIN] and served == []


async def test_the_chat_takes_a_shared_pin_as_the_door(customer, india, served, monkeypatch):
    from app.services import kitchen as kitchen_service
    from app.services.conversation.handlers import location

    async def resolve(latitude, longitude, postal_code=None):
        return GeoPoint(latitude, longitude, postal_code="600044", source="pin")
    monkeypatch.setattr(kitchen_service, "resolve_location", resolve)
    chat = FakeChat(customer, latitude=DOOR[0], longitude=DOOR[1])
    await location.handle_location(chat)
    assert served == [DOOR] and chat.get(location.PIN_SHARED) is True


async def test_a_pin_code_from_check_availability_is_not_reused_as_the_door(
        customer, india, served):
    from app.services.conversation import prompts as p
    from app.services.conversation.handlers import location
    customer.latitude, customer.longitude = PIN_CENTRE.latitude, PIN_CENTRE.longitude
    chat = FakeChat(customer, data={location.PIN_SHARED: False})
    await location.request_or_resume(chat)
    assert chat.asked == [p.ASK_EXACT_PIN] and served == []

    shared = FakeChat(customer, data={location.PIN_SHARED: True})
    await location.request_or_resume(shared)
    assert shared.asked == [] and len(served) == 1


async def test_in_the_us_a_zip_from_check_availability_is_still_reused(customer, served):
    from app.services.conversation.handlers import location
    customer.latitude, customer.longitude = 40.52, -74.41
    chat = FakeChat(customer)
    await location.request_or_resume(chat)
    assert chat.asked == [] and len(served) == 1


# --- carried over, and what the rider is sent ------------------------------------------
async def test_an_old_point_is_not_carried_over_as_a_pin(session, customer, india):
    """The customer's point may be a typed PIN code's centre: it is not a pin."""
    customer.address_line1, customer.postal_code = HOME["address_line1"], "600044"
    customer.latitude, customer.longitude = PIN_CENTRE.latitude, PIN_CENTRE.longitude
    [carried] = await addresses.list_for(session, customer)
    assert carried.latitude is None and carried.longitude is None
    with pytest.raises(AddressError):
        addresses.require_pin(carried)


def test_the_rider_gets_a_link_to_the_exact_pin():
    from types import SimpleNamespace
    from app.services.shiprocket_booking import pin_link
    order = SimpleNamespace(delivery_latitude=DOOR[0], delivery_longitude=DOOR[1])
    assert pin_link(order) == "Pin: https://maps.google.com/?q=12.951600,80.146200"
    assert pin_link(SimpleNamespace(delivery_latitude=None, delivery_longitude=None)) == ""


def test_the_page_knows_the_pin_is_required(india):
    """The address book keeps the pin when the street is edited, and will not
    save without one, only where the server requires it."""
    from pathlib import Path
    page = Path("app/templates/order/_address_book.html").read_text(encoding="utf-8")
    assert "const NEED_PIN = {{ locale.map_pin_required() | tojson }};" in page
    assert "if (!NEED_PIN) ['f-address', 'f-zip'].forEach" in page
    assert "maximumAge: 0" in page
    # A search only finds the street: the customer still places the pin.
    assert "pin.exact = !map;" in page and "pin.lat == null || pin.lng == null || !pin.exact" in page
    party = Path("app/templates/order/party.html").read_text(encoding="utf-8")
    assert "maximumAge: 0" in party and "pin.exact = !map;" in party
    assert "if (map && (pin.lat == null || pin.lng == null || !pin.exact))" in party
