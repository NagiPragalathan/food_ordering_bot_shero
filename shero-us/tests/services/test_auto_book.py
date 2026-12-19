"""SMO India's rider booking switches and a rider booked outside (owner, 19 Dec
2026, from Maniraj: "as it is not working i need a button to switch on and off
... And we will be able to book manually")."""

from __future__ import annotations

from app.db.models import AdminUser, OrderStage
from app.services import order_updates, outside_rider, rider_tracking, shiprocket_booking
from tests.services.test_shadowfax_ready import FakeShadowfax, both  # noqa: F401 - fixtures
from tests.services.test_shiprocket_ready import (  # noqa: F401 - fixtures
    FakeShiprocket, _admin, _order, connected, kitchen,
)


async def test_with_the_switch_off_food_ready_books_nobody(session, customer, kitchen, connected,
                                                            monkeypatch):
    fake = FakeShiprocket(monkeypatch)
    monkeypatch.setattr(connected, "shiprocket_auto_book", False)
    order = await _order(session, customer, kitchen)
    # The kitchen's POS Food ready, or the Ops API: no button named.
    result = await order_updates.mark_ready(session, order)
    assert result.ok and "Automatic rider booking is off" in result.message
    assert fake.created == [] and not shiprocket_booking.booked(order)
    assert order.ready_at is not None and order.stage == OrderStage.SENT_TO_KITCHEN
    # The team's button still books: manual booking.
    booked = await order_updates.mark_ready(session, order, "shiprocket")
    assert booked.ok and order.courier["assigned"] and len(fake.created) == 1


async def test_on_by_default_and_one_switch_per_partner(session, customer, kitchen, both,
                                                         monkeypatch):
    sr, sf = FakeShiprocket(monkeypatch), FakeShadowfax(monkeypatch)
    assert both.shiprocket_auto_book and both.shadowfax_auto_book      # today's behaviour kept
    # Shiprocket off, Shadowfax on: Food ready books Shadowfax.
    monkeypatch.setattr(both, "shiprocket_auto_book", False)
    order = await _order(session, customer, kitchen)
    kitchen.phone = "4426260000"                                      # Shadowfax needs it
    result = await order_updates.mark_ready(session, order)
    assert result.ok and sr.created == [] and len(sf.created) == 1 and order.courier["provider"] == "shadowfax"


async def test_the_orders_page_has_the_switches_and_an_admin_flips_them(session, customer, kitchen,
                                                                         connected, monkeypatch):
    saved = {}

    async def fake_save(_session, values, **kw):
        saved.update(values)
    monkeypatch.setattr("app.admin.routes.orders.save_many", fake_save)
    client = _admin(session)
    page = client.get("/dst/admin/orders").text
    assert 'data-auto-book-switch="shiprocket"' in page and "Shiprocket: On" in page
    res = client.post("/dst/admin/orders/auto-book", data={"partner": "shiprocket", "on": "0"},
                      follow_redirects=False)
    assert res.status_code in (302, 303) and saved == {"SHIPROCKET_AUTO_BOOK": "off"}
    assert client.post("/dst/admin/orders/auto-book", data={"partner": "uber", "on": "1"},
                       follow_redirects=False).status_code in (302, 303)
    assert saved == {"SHIPROCKET_AUTO_BOOK": "off"}                    # nothing else saved
    # An executive sees the state but cannot switch it.
    from app.admin.deps import require_admin
    client.app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="exec@shero.test", name="Exec", password_hash="x", is_active=True, role="executive")
    saved.clear()
    page = client.get("/dst/admin/orders").text
    assert 'data-auto-book-state="shiprocket"' in page and "data-auto-book-switch" not in page
    client.post("/dst/admin/orders/auto-book", data={"partner": "shiprocket", "on": "1"},
                follow_redirects=False)
    assert saved == {}


async def test_a_rider_booked_outside_is_kept_and_no_partner_touches_it(session, customer, kitchen,
                                                                         connected, monkeypatch):
    fake = FakeShiprocket(monkeypatch)
    monkeypatch.setattr(connected, "shiprocket_auto_book", False)
    order = await _order(session, customer, kitchen)
    await order_updates.mark_ready(session, order)                     # the kitchen's Food ready
    client = _admin(session)
    page = client.get("/dst/admin/orders").text
    assert "Book a rider" in page and "data-rider-outside-form" in page
    res = client.post(f"/dst/admin/orders/{order.order_number}/rider-outside",
                      data={"name": "Ravi (Dunzo)", "phone": "+91 98400 55555"}, follow_redirects=False)
    assert res.status_code in (302, 303)
    assert order.courier["outside"] and order.courier["rider"] == "Ravi (Dunzo) · +91 98400 55555"
    assert order.edits[-1]["what"].startswith("Rider booked outside")
    # Not a Shiprocket booking: no tracking, no cancel, no Mark ready; Out for delivery is next.
    assert not shiprocket_booking.booked(order) and not shiprocket_booking.can_cancel(order)
    assert not order_updates.awaits_ready(order)
    # The 5-minute tracking job picks bookings that are "assigned"; Track rider has nothing.
    assert not order.courier.get("assigned") and not rider_tracking.has_booking(order)
    page = client.get("/dst/admin/orders").text
    assert 'data-rider-partner="outside"' in page and "Ravi (Dunzo)" in page
    # A second booking by the bot is refused while it stands; removing it frees the order.
    again = await order_updates.mark_ready(session, order, "shiprocket")
    assert not again.ok and "booked outside" in again.message and fake.created == []
    assert not (await order_updates.mark_ready(session, order)).ok         # nor Food ready
    client.post(f"/dst/admin/orders/{order.order_number}/rider-outside", data={"remove": "1"},
                follow_redirects=False)
    assert not outside_rider.booked_outside(order) and order.courier["cancelled"][-1]["provider"] == "outside"
    assert order_updates.awaits_ready(order)


async def test_an_outside_rider_needs_a_name_or_phone_and_a_live_order(session, customer, kitchen,
                                                                        connected):
    order = await _order(session, customer, kitchen)
    assert not outside_rider.book(order, " ", "", "ops").ok
    order.stage = OrderStage.DELIVERED
    assert not outside_rider.book(order, "Ravi", "", "ops").ok


async def test_one_button_turns_both_partners_off_and_on(session, customer, kitchen, both,
                                                          monkeypatch):
    # Owner, 19 Dec 2026: "add a toggle to turn off both partners".
    saved = {}

    async def fake_save(_session, values, **kw):
        saved.update(values)
    monkeypatch.setattr("app.admin.routes.orders.save_many", fake_save)
    client = _admin(session)
    page = client.get("/dst/admin/orders").text
    assert 'data-auto-book-all="off"' in page and "Turn off both" in page
    res = client.post("/dst/admin/orders/auto-book", data={"partner": "all", "on": "0"},
                      follow_redirects=False)
    assert res.status_code in (302, 303)
    assert saved == {"SHIPROCKET_AUTO_BOOK": "off", "SHADOWFAX_AUTO_BOOK": "off"}
    # Both off: the button turns them back on, and Food ready books nobody.
    monkeypatch.setattr(both, "shiprocket_auto_book", False)
    monkeypatch.setattr(both, "shadowfax_auto_book", False)
    page = client.get("/dst/admin/orders").text
    assert 'data-auto-book-all="on"' in page and "Turn on both" in page
    sr, sf = FakeShiprocket(monkeypatch), FakeShadowfax(monkeypatch)
    order = await _order(session, customer, kitchen)
    result = await order_updates.mark_ready(session, order)
    assert result.ok and sr.created == [] and sf.created == []
    client.post("/dst/admin/orders/auto-book", data={"partner": "all", "on": "1"},
                follow_redirects=False)
    assert saved == {"SHIPROCKET_AUTO_BOOK": "on", "SHADOWFAX_AUTO_BOOK": "on"}


async def test_the_both_button_needs_both_partners_and_an_admin(session, customer, kitchen,
                                                                 connected):
    client = _admin(session)
    assert "data-auto-book-all" not in client.get("/dst/admin/orders").text   # Shiprocket only


async def test_settings_has_the_delivery_partner_switches(session, customer, kitchen, both,
                                                           monkeypatch):
    # Owner, 19 Dec 2026: "where is the toggle ... to turn off the delivery partners in settings".
    saved = {}

    async def fake_save(_session, values, **kw):
        saved.update(values)
    monkeypatch.setattr("app.admin.routes.orders.save_many", fake_save)
    client = _admin(session)
    page = client.get("/dst/admin/settings").text
    assert "data-riders-card" in page
    assert 'data-riders-switch="shiprocket"' in page and 'data-riders-switch="shadowfax"' in page
    assert 'data-riders-all="off"' in page
    res = client.post("/dst/admin/orders/auto-book",
                      data={"partner": "all", "on": "0",
                            "back": "http://testserver/dst/admin/settings#delivery-partners"},
                      follow_redirects=False)
    assert saved == {"SHIPROCKET_AUTO_BOOK": "off", "SHADOWFAX_AUTO_BOOK": "off"}
    assert "/dst/admin/settings" in res.headers["location"]          # back to Settings
    monkeypatch.setattr(both, "shiprocket_auto_book", False)
    monkeypatch.setattr(both, "shadowfax_auto_book", False)
    page = client.get("/dst/admin/settings").text
    assert 'data-riders-all="on"' in page and "all off: book by hand" in page


async def test_no_delivery_partner_card_without_a_partner(session):
    res = _admin(session).get("/admin/settings")
    assert res.status_code == 200 and "Settings" in res.text and "data-riders-card" not in res.text
