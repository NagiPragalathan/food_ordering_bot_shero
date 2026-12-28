"""The Party Orders Kitchens tab, laid out like SMO's Kitchens page (the
owner, 18 Dec 2026): numbers, a search and a Show filter, a card per kitchen
with its state, area, hours and phone, the party orders each has had, Edit /
Pause / Make default that come back to the tab, the map, an address check
that answers as the party page does, and "View party orders" that filters
the Orders tab to that kitchen."""

from __future__ import annotations

from urllib.parse import quote

from app.admin.deps import require_admin
from app.db.models import AdminUser, Outlet
from app.integrations.geo.geocoder import GeoPoint
from app.party import kitchen_views, orders
from tests.party.test_more_tabs import _paid, _with_ppp

PAGE = "/dst/admin/party"
BACK = "/dst/admin/party?tab=kitchens"


def _as(client, role: str) -> None:
    client.app.dependency_overrides[require_admin] = lambda: AdminUser(
        email=f"{role}@shero.test", name=role, password_hash="x", is_active=True, role=role)


async def _paused(session) -> Outlet:
    """A second kitchen, paused, that has had no party order."""
    record = Outlet(
        code="CHN2", name="Shero Velachery", address_line1="5 Bypass Road", city="Chennai",
        state="TN", postal_code="600042", country="IN", latitude=12.9791, longitude=80.2209,
        delivery_radius_km=6.0, cuisines=[], timezone="Asia/Kolkata", slot_capacity=5,
        slot_length_minutes=60, is_primary=False, is_active=False, service_area_mode="radius",
        service_zips=[], operating_hours={})
    session.add(record)
    await session.flush()
    return record


def _card(page: str, code: str) -> str:
    """One kitchen's card on the tab."""
    start = page.index(f'data-party-kitchen="{code}"')
    return page[start:page.index("</article>", start)]


async def test_each_kitchen_is_a_card_with_its_party_orders_like_the_kitchens_page(
        session, cfg, rec, client, dishes, kitchen):
    other = await _paused(session)
    order = await _paid(session, cfg, client)
    order.test_payment = False                                    # a real payment, for the sums
    await _with_ppp(session, order)                               # 50 x ₹120
    page = client.get(f"{PAGE}?tab=kitchens").text

    # The Kitchens page's numbers, and the party ones.
    assert "data-party-kitchen-stats" in page
    for label in ("Taking orders", "Open right now", "Paused", "Party orders", "Party sales"):
        assert label in page
    assert "of 2 kitchens" in page and "PPP owed ₹6,000" in page

    # The default kitchen first; the paused one after it.
    assert page.index('data-party-kitchen="CHN1"') < page.index('data-party-kitchen="CHN2"')
    busy = _card(page, "CHN1")
    assert "Default" in busy and ("Open now" in busy or "Closed now" in busy)
    assert "2 PIN codes" in busy and "data-party-kitchen-figures" in busy
    assert "₹6,000" in busy and f"kitchen={kitchen.id}" in busy
    assert "View party orders (0 open)" in busy
    # Edit opens the Kitchens page's form, which comes back here.
    assert f"/dst/admin/kitchens/{kitchen.id}?back={quote(BACK, safe='/')}" in busy
    assert "data-party-kitchen-edit" in busy and "Make default" not in busy

    idle = _card(page, "CHN2")
    assert "Paused" in idle and "No party orders yet" in idle and "Resume" in idle
    assert "No opening hours" in idle and "data-party-kitchen-figures" not in idle
    assert "View party orders" not in idle

    # The header's Add kitchen, the map and the address check.
    assert f"/dst/admin/kitchens/new?back={quote(BACK, safe='/')}" in page
    assert 'id="kitchen-map"' in page and "data-party-kitchen-check" in page
    drawn = page.split("__kitchenMapData =")[1].split("</script>")[0]
    assert "Shero Anna Nagar" in drawn and other.name not in drawn      # taking orders only


async def test_the_search_and_the_show_filter(session, cfg, rec, client, dishes, kitchen):
    await _paused(session)
    await _paid(session, cfg, client)

    def codes(query: str) -> list[str]:
        page = client.get(f"{PAGE}?tab=kitchens&{query}").text
        return [code for code in ("CHN1", "CHN2") if f'data-party-kitchen="{code}"' in page]

    assert codes("") == ["CHN1", "CHN2"]
    assert codes("find=velachery") == ["CHN2"]
    assert codes("find=anna+nagar") == ["CHN1"]
    assert codes("find=600042") == ["CHN2"]
    assert codes("status=paused") == ["CHN2"]
    assert codes("status=active") == ["CHN1"]
    assert codes("status=party") == ["CHN1"]
    assert codes("status=nonsense") == ["CHN1", "CHN2"]
    assert "No kitchens match." in client.get(f"{PAGE}?tab=kitchens&find=madurai").text


async def test_view_party_orders_shows_that_kitchens_orders_on_the_orders_tab(
        session, cfg, rec, client, dishes, kitchen):
    mine = await _paid(session, cfg, client)
    lost = await orders.create(session, "919876500077", profile_name="Ravi")
    lost.customer_name = "Ravi Kumar"
    await session.flush()

    # The orders with no kitchen are a card of their own.
    page = client.get(f"{PAGE}?tab=kitchens").text
    none = page[page.index("data-party-kitchen-none"):]
    assert "No kitchen yet" in none and "kitchen=none" in none

    listed = client.get(f"{PAGE}?tab=orders&view=all&kitchen={kitchen.id}").text
    assert mine.number in listed and lost.number not in listed
    assert "data-party-kitchen-filter" in listed and "Kitchen: Shero Anna Nagar" in listed
    # The view links, the search and the CSV keep the kitchen.
    assert f'name="kitchen" value="{kitchen.id}"' in listed
    assert f"view=paid&amp;kitchen={kitchen.id}" in listed
    csv = client.get(f"{PAGE}/export.csv?view=all&kitchen={kitchen.id}").text
    assert mine.number in csv and lost.number not in csv

    unplaced = client.get(f"{PAGE}?tab=orders&view=all&kitchen=none").text
    assert lost.number in unplaced and mine.number not in unplaced
    # Its stage chips count only that kitchen's open orders: the new lead.
    chips = unplaced[unplaced.index("data-party-stages"):].split("</div>")[0]
    assert "New lead <b>1</b>" in chips
    assert "Kitchen: No kitchen yet" in unplaced
    # Nonsense is no filter at all.
    both = client.get(f"{PAGE}?tab=orders&view=all&kitchen=xyz").text
    assert mine.number in both and lost.number in both and "data-party-kitchen-filter" not in both


async def test_pause_resume_make_default_and_edit_come_back_to_the_tab(
        session, cfg, rec, client, dishes, kitchen):
    other = await _paused(session)
    resumed = client.post(f"/dst/admin/kitchens/{other.id}/active",
                          data={"active": "1", "back": BACK})
    assert resumed.status_code == 303 and resumed.headers["location"] == BACK
    assert other.is_active

    made = client.post(f"/dst/admin/kitchens/{other.id}/primary", data={"back": BACK})
    assert made.headers["location"] == BACK and other.is_primary and not kitchen.is_primary

    paused = client.post(f"/dst/admin/kitchens/{other.id}/active",
                         data={"active": "0", "back": BACK})
    assert paused.headers["location"] == BACK and not other.is_active
    page = client.get(f"{PAGE}?tab=kitchens").text
    assert "Pause Shero Anna Nagar? It is shared with SMO" in page

    # Another site, or no back at all: the Kitchens page, as before.
    elsewhere = client.post(f"/dst/admin/kitchens/{other.id}/active",
                            data={"active": "1", "back": "https://example.com/x"})
    assert elsewhere.headers["location"].endswith("/dst/admin/kitchens")
    assert client.post(f"/dst/admin/kitchens/{other.id}/active",
                       data={"active": "1"}).headers["location"].endswith("/dst/admin/kitchens")

    form = client.get(f"/dst/admin/kitchens/{kitchen.id}?back={quote(BACK, safe='/')}").text
    assert f'name="back" value="{BACK}"' in form and f'href="{BACK}"' in form
    plain = client.get(f"/dst/admin/kitchens/{kitchen.id}").text
    assert 'name="back"' not in plain


async def test_check_an_address_answers_as_the_party_page_does(
        session, cfg, rec, client, dishes, kitchen, monkeypatch):
    async def found(text, country=None):
        return GeoPoint(latitude=13.08, longitude=80.21, postal_code="600001",
                        formatted_address="Anna Nagar, Chennai 600001")

    monkeypatch.setattr(kitchen_views, "geocode_address", found)
    page = client.get(f"{PAGE}?tab=kitchens&q=Anna+Nagar").text
    answer = page[page.index("data-party-kitchen-answer"):]
    assert "Goes to</b> Shero Anna Nagar" in answer and "Covers it" in answer
    assert "Anna Nagar, Chennai 600001" in answer

    async def outside(text, country=None):
        return GeoPoint(latitude=12.0, longitude=79.0, postal_code="605001")

    monkeypatch.setattr(kitchen_views, "geocode_address", outside)
    page = client.get(f"{PAGE}?tab=kitchens&q=Pondicherry").text
    assert "a party order here would need review" in page and "Out of area" in page

    async def nothing(text, country=None):
        return None

    monkeypatch.setattr(kitchen_views, "geocode_address", nothing)
    assert "Could not find that address" in client.get(f"{PAGE}?tab=kitchens&q=zzz").text


async def test_executives_see_the_kitchens_without_the_ppp(
        session, cfg, rec, client, dishes, kitchen):
    order = await _paid(session, cfg, client)
    order.test_payment = False
    await _with_ppp(session, order)
    _as(client, "executive")
    page = client.get(f"{PAGE}?tab=kitchens").text
    assert 'data-party-kitchen="CHN1"' in page and "Party sales" in page
    assert "PPP owed" not in page and "paid orders, tests left out" in page
