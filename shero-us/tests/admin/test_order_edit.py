"""Editing an order from the admin (owner, 16 Dec 2026): delivery details,
status and slot, dishes and amounts, the test mark, and the history.

The owner's choices: the customer is never messaged about an edit; a refund
sends the usual refund message; dishes added to a paid order send a payment
link for the difference, after a confirm naming the amount.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.admin import router
from app.admin.deps import require_admin
from app.core.config import settings
from app.db.models import (AdminUser, DeliverySlot, Order, OrderStage, PaymentStatus, SlotHold,
                           SlotHoldStatus)
from app.db.session import get_session
from app.services import order_edit, payments

pytestmark = pytest.mark.asyncio

NUMBER = "SHO-261216-EDIT1"
SAMBAR = "chettinad-sambar-drumstick-sambar"
RASAM = "chettinad-rasam-tomato-rasam"


class Sender:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send_template(self, to, spec, *values, button_value=None):
        self.sent.append((spec.name, values, button_value))

    async def send_text(self, *a, **kw):
        self.sent.append(("text", a))


@pytest.fixture
def sender(monkeypatch):
    sender = Sender()
    from app.integrations.gallabox import sender as sender_module
    monkeypatch.setattr(sender_module, "current_sender", lambda: sender)
    monkeypatch.setattr(payments, "current_sender", lambda: sender)
    monkeypatch.setattr(settings, "admin_session_secret", "s")
    return sender


def _client(session, monkeypatch, role="admin"):
    async def nothing(*_a, **_kw):
        return None
    from app.services import crm_sync
    monkeypatch.setattr(crm_sync, "push_order_stage", nothing)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True, role=role)
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def admin(session, monkeypatch, sender):
    return _client(session, monkeypatch)


async def _slot(session, outlet, hours: int, capacity=2, reserved=0) -> DeliverySlot:
    start = (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(minute=0, second=0,
                                                                        microsecond=0)
    slot = DeliverySlot(outlet_id=outlet.id, starts_at=start, ends_at=start + timedelta(hours=1),
                        capacity=capacity, reserved_count=reserved, is_active=True)
    session.add(slot)
    await session.flush()
    return slot


async def _order(session, customer, outlet, *, paid=True, slot=None) -> Order:
    """Two Drumstick Sambar at 12.50 and one Tomato Rasam at 9.50; paid on
    the test payment page, so a refund moves no real money."""
    items = [{"retailer_id": SAMBAR, "name": "Drumstick Sambar", "quantity": 2,
              "unit_price": "12.50", "line_total": "25.00"},
             {"retailer_id": RASAM, "name": "Tomato Rasam", "quantity": 1,
              "unit_price": "9.50", "line_total": "9.50"}]
    tax = order_edit.money(Decimal("34.50") * Decimal(str(settings.tax_percent)) / 100)
    order = Order(order_number=NUMBER, customer_id=customer.id, outlet_id=outlet.id,
                  items=items, item_count=3, dish_total=Decimal("34.50"), tax=tax,
                  delivery_fee=Decimal("5.00"), total=Decimal("39.50") + tax,
                  payment_status=PaymentStatus.PAID if paid else PaymentStatus.LINK_SENT,
                  stage=OrderStage.PAID_SLOT_BOOKED if paid else OrderStage.PENDING_PAYMENT,
                  paid_at=datetime.now(timezone.utc) if paid else None,
                  stripe_session_id="mock_" + NUMBER,
                  delivery_address="12 Maple Street", postal_code="08820",
                  slot_label="Old slot")
    if slot is not None:
        order.slot_id, order.slot_starts_at, order.slot_ends_at = slot.id, slot.starts_at, slot.ends_at
    session.add(order)
    await session.flush()
    if slot is not None:
        slot.reserved_count += 1
        session.add(SlotHold(slot_id=slot.id, order_id=order.id, status=SlotHoldStatus.BOOKED,
                             expires_at=datetime.now(timezone.utc)))
        await session.flush()
    return order


async def test_every_tab_renders(admin, session, customer, outlet, menu):
    await _order(session, customer, outlet)
    for tab in ("details", "status", "dishes", "test", "history"):
        page = admin.get(f"/admin/orders/{NUMBER}/edit?tab={tab}")
        assert page.status_code == 200, tab
        assert f"Edit order {NUMBER}" in page.text
    assert "data-edit-dishes" in admin.get(f"/admin/orders/{NUMBER}/edit?tab=dishes").text


async def test_the_orders_page_links_to_edit(admin, session, customer, outlet):
    await _order(session, customer, outlet)
    page = admin.get("/admin/orders")
    assert f"/admin/orders/{NUMBER}/edit" in page.text


async def test_details_saved_with_history_and_no_message(admin, session, customer, outlet, sender):
    order = await _order(session, customer, outlet)
    got = admin.post(f"/admin/orders/{NUMBER}/edit/details", data={
        "customer_name": "Asha M", "contact_number": "17325550199",
        "delivery_address": "14 Maple Street", "apartment_unit": "2B", "postal_code": "08820",
        "delivery_instructions": "Ring twice"})
    assert got.status_code == 303
    await session.refresh(order)
    await session.refresh(customer)
    assert (order.delivery_address, order.apartment_unit, order.delivery_instructions) == (
        "14 Maple Street", "2B", "Ring twice")
    assert customer.name == "Asha M"
    assert "Address: 12 Maple Street -> 14 Maple Street" in order.edits[-1]["what"]
    assert order.edits[-1]["by"] == "ops@shero.test"
    assert sender.sent == []
    assert "14 Maple Street" in admin.get(f"/admin/orders/{NUMBER}/edit?tab=history").text


async def test_status_by_hand_never_messages(admin, session, customer, outlet, sender):
    unpaid = await _order(session, customer, outlet, paid=False)
    admin.post(f"/admin/orders/{NUMBER}/edit/status", data={"stage": "Delivered"})
    await session.refresh(unpaid)
    assert unpaid.stage == str(OrderStage.PENDING_PAYMENT)       # never paid: refused
    admin.post(f"/admin/orders/{NUMBER}/edit/status", data={"stage": "Cancelled"})
    await session.refresh(unpaid)
    assert unpaid.stage == str(OrderStage.CANCELLED)
    assert sender.sent == []


async def test_cancelling_a_paid_order_says_it_was_not_refunded(admin, session, customer, outlet,
                                                              sender):
    order = await _order(session, customer, outlet)
    admin.post(f"/admin/orders/{NUMBER}/edit/status", data={"stage": "Cancelled"})
    await session.refresh(order)
    assert order.stage == str(OrderStage.CANCELLED) and order.refund_amount in (None, 0)
    notes = await order_edit.set_status(session, order, "Cancelled", "x")
    assert notes == ["The order is already at that status."]
    assert sender.sent == []


async def test_slot_move_gives_the_old_place_back(admin, session, customer, outlet):
    old = await _slot(session, outlet, 30)
    new = await _slot(session, outlet, 54)
    full = await _slot(session, outlet, 78, capacity=1, reserved=1)
    order = await _order(session, customer, outlet, slot=old)
    admin.post(f"/admin/orders/{NUMBER}/edit/slot", data={"slot_id": str(full.id)})
    await session.refresh(order)
    assert order.slot_id == old.id                                # full: refused
    admin.post(f"/admin/orders/{NUMBER}/edit/slot", data={"slot_id": str(new.id)})
    for row in (order, old, new):
        await session.refresh(row)
    assert order.slot_id == new.id and order.slot_starts_at == new.starts_at
    assert (old.reserved_count, new.reserved_count) == (0, 1)
    holds = (await session.execute(select(SlotHold).where(SlotHold.order_id == order.id,
                                                          SlotHold.released_at.is_(None)))).scalars().all()
    assert [h.slot_id for h in holds] == [new.id]
    admin.post(f"/admin/orders/{NUMBER}/edit/slot", data={"slot_id": str(full.id), "overbook": "1"})
    await session.refresh(full)
    await session.refresh(order)
    assert order.slot_id == full.id and full.reserved_count == 2



async def test_any_delivery_date_and_time_can_be_set(admin, session, customer, outlet):
    # Owner, 19 Dec 2026: "make the delivery date editable" - any date, past or future.
    from zoneinfo import ZoneInfo
    old = await _slot(session, outlet, 30)
    order = await _order(session, customer, outlet, slot=old)
    zone = ZoneInfo(outlet.timezone or settings.default_timezone)
    page = admin.get(f"/admin/orders/{NUMBER}/edit?tab=status").text
    assert "data-edit-window" in page
    shown = order_edit.window_values(order, outlet)
    assert shown["day"] == old.starts_at.astimezone(zone).strftime("%Y-%m-%d")
    # A time no slot has: a slot made for this order alone, never offered to customers.
    day = (datetime.now(zone) + timedelta(days=3)).strftime("%Y-%m-%d")
    res = admin.post(f"/admin/orders/{NUMBER}/edit/window",
                     data={"day": day, "start": "18:30", "end": "19:15"})
    assert res.status_code in (302, 303)
    for row in (order, old):
        await session.refresh(row)
    own = await session.get(DeliverySlot, order.slot_id)
    assert own.id != old.id and own.is_active is False and own.capacity == 0
    start = order.slot_starts_at if order.slot_starts_at.tzinfo else order.slot_starts_at.replace(tzinfo=timezone.utc)
    assert start.astimezone(zone).strftime("%Y-%m-%d %H:%M") == f"{day} 18:30"
    assert old.reserved_count == 0 and own.reserved_count == 1
    assert order.kitchen_notify_at is not None
    assert any("a time set by hand" in e.get("what", "") or "a time set by hand" in str(e)
               for e in order.edits)
    # A time the kitchen has a slot for: the order goes into that slot.
    other = await _slot(session, outlet, 54)
    there = other.starts_at.astimezone(zone)
    admin.post(f"/admin/orders/{NUMBER}/edit/window",
               data={"day": there.strftime("%Y-%m-%d"), "start": there.strftime("%H:%M"),
                     "end": (there + timedelta(hours=1)).strftime("%H:%M")})
    await session.refresh(order)
    assert order.slot_id == other.id
    # A past date: the date moves, no kitchen alert or courier is set off.
    order.kitchen_notify_at = None
    past = (datetime.now(zone) - timedelta(days=5)).strftime("%Y-%m-%d")
    admin.post(f"/admin/orders/{NUMBER}/edit/window",
               data={"day": past, "start": "12:00", "end": "13:00"})
    await session.refresh(order)
    start = order.slot_starts_at if order.slot_starts_at.tzinfo else order.slot_starts_at.replace(tzinfo=timezone.utc)
    assert start.astimezone(zone).strftime("%Y-%m-%d") == past and order.kitchen_notify_at is None


async def test_a_bad_delivery_window_is_refused(admin, session, customer, outlet):
    old = await _slot(session, outlet, 30)
    order = await _order(session, customer, outlet, slot=old)
    for data in ({"day": "", "start": "10:00", "end": "11:00"},
                 {"day": "2026-12-20", "start": "11:00", "end": "10:00"},
                 {"day": "2026-12-20", "start": "", "end": "11:00"},
                 {"day": "2031-01-01", "start": "10:00", "end": "11:00"}):
        admin.post(f"/admin/orders/{NUMBER}/edit/window", data=data)
        await session.refresh(order)
        assert order.slot_id == old.id, data


# --- the Delivery time card (owner, 21 Dec 2026) ------------------------------------------

def test_a_cancelled_or_failed_booking_is_not_a_rider_booked():
    """"A rider is already booked" stayed after Cancel booking: the cancel
    leaves status "Cancelled on Shiprocket", and any status counted."""
    o = Order(order_number="X", courier={"status": "Cancelled on Shiprocket", "cancelled": [{}]})
    assert not order_edit.rider_booked(o)
    o.courier = {"provider": "shiprocket", "error": "no courier", "failed_at": "x"}
    assert not order_edit.rider_booked(o)
    for live in ({"awb": "123", "courier_name": "Ekart"}, {"order_id": "9"},
                 {"outside": True, "rider": "Ravi"}):
        o.courier = live
        assert order_edit.rider_booked(o), live
    o.courier, o.stage = {"awb": "123"}, str(OrderStage.DELIVERED)
    assert order_edit.rider_booked(o) and not order_edit.rider_in_the_way(o)   # history


async def test_a_live_rider_booking_blocks_moving_the_delivery(admin, session, customer, outlet):
    old = await _slot(session, outlet, 30)
    new = await _slot(session, outlet, 54)
    order = await _order(session, customer, outlet, slot=old)
    order.courier = {"provider": "shiprocket", "order_id": "77", "awb": "AWB1", "courier_name": "Ekart"}
    await session.flush()
    page = admin.get(f"/admin/orders/{NUMBER}/edit?tab=status").text
    assert "data-rider-in-the-way" in page and "Ekart · AWB AWB1" in page
    assert "data-cancel-rider" in page and "/rider/cancel" in page
    assert "confirm(" not in page.split("data-rider-in-the-way")[1].split("data-edit-slot")[0]
    assert re.search(r"<button[^>]*disabled[^>]*>Move to this slot", page)
    assert re.search(r"<button[^>]*disabled[^>]*>Save delivery time", page)
    day = old.starts_at.strftime("%Y-%m-%d")
    for path, data in (("slot", {"slot_id": str(new.id)}),
                       ("window", {"day": day, "start": "18:30", "end": "19:15"})):
        res = admin.post(f"/admin/orders/{NUMBER}/edit/{path}", data=data, follow_redirects=True)
        await session.refresh(order)
        assert order.slot_id == old.id, path                     # refused: nothing moved
        assert "cancel the booking first" in res.text, path
    # Cancelled booking: the warning goes and the move works.
    order.courier = {"status": "Cancelled on Shiprocket", "cancelled": [{"awb": "AWB1"}]}
    await session.flush()
    page = admin.get(f"/admin/orders/{NUMBER}/edit?tab=status").text
    assert "data-rider-in-the-way" not in page
    admin.post(f"/admin/orders/{NUMBER}/edit/slot", data={"slot_id": str(new.id)})
    await session.refresh(order)
    assert order.slot_id == new.id


async def test_a_delivered_order_s_date_moves_with_its_rider_on_record(admin, session, customer,
                                                                       outlet):
    old = await _slot(session, outlet, 30)
    order = await _order(session, customer, outlet, slot=old)
    order.stage, order.courier = str(OrderStage.DELIVERED), {"awb": "AWB1", "courier_name": "Ekart"}
    await session.flush()
    assert "data-rider-in-the-way" not in admin.get(f"/admin/orders/{NUMBER}/edit?tab=status").text
    past = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    admin.post(f"/admin/orders/{NUMBER}/edit/window", data={"day": past, "start": "12:00", "end": "13:00"})
    await session.refresh(order)
    assert order.slot_id != old.id and order.courier["awb"] == "AWB1"


async def test_the_slot_list_never_preselects_a_slot_the_order_is_not_in(admin, session, customer,
                                                                         outlet):
    """The order's slot had passed, so the list (coming slots only) showed the
    next one as if it were the order's: Move would have put it there."""
    await _slot(session, outlet, 30)
    order = await _order(session, customer, outlet)               # no coming slot of its own
    page = admin.get(f"/admin/orders/{NUMBER}/edit?tab=status").text
    select_html = page.split('name="slot_id"')[1].split("</select>")[0]
    assert '<option value="" selected disabled>Choose a slot</option>' in select_html
    assert select_html.count("selected") == 1
    assert "data-delivery-now" in page and order.slot_label in page
    res = admin.post(f"/admin/orders/{NUMBER}/edit/slot", data={"slot_id": ""}, follow_redirects=True)
    assert "Choose one of this kitchen" in res.text


async def test_a_delivery_time_is_refused_for_an_unpaid_or_cancelled_order(admin, session, customer,
                                                                           outlet):
    order = await _order(session, customer, outlet, paid=False)
    order.created_at = datetime.now(timezone.utc) - timedelta(hours=5)
    await session.flush()
    from zoneinfo import ZoneInfo
    two_h = (datetime.now(timezone.utc) - timedelta(hours=2)).astimezone(
        ZoneInfo(settings.default_timezone)).strftime("%Y-%m-%dT%H:%M")
    for stage in (OrderStage.PENDING_PAYMENT, OrderStage.CANCELLED):
        order.stage = str(stage)
        await session.flush()
        admin.post(f"/admin/orders/{NUMBER}/edit/times", data={"delivered_at": two_h})
        await session.refresh(order)
        assert order.stage == str(stage) and order.delivered_at is None, stage


async def test_taking_a_dish_off_a_paid_order_refunds_after_confirm(admin, session, customer,
                                                                   outlet, menu, sender):
    order = await _order(session, customer, outlet)
    paid = order.total
    form = {f"qty_{SAMBAR}": "2", f"qty_{RASAM}": "0", "add_id": "", "add_qty": "1"}
    check = admin.post(f"/admin/orders/{NUMBER}/edit/dishes", data=form)
    assert check.status_code == 200 and "data-dishes-quote" in check.text
    await session.refresh(order)
    assert order.refund_amount in (None, 0) and len(order.items) == 2     # nothing saved yet
    bill = await order_edit.quote_dishes(session, order, {SAMBAR: 2, RASAM: 0}, [])
    assert bill.difference < 0
    assert f"Confirm and refund" in check.text
    got = admin.post(f"/admin/orders/{NUMBER}/edit/dishes",
                     data={**form, "confirm": "1", "expect": str(bill.difference)})
    assert got.status_code == 303
    await session.refresh(order)
    assert [line["retailer_id"] for line in order.items] == [SAMBAR]
    assert order.total == paid                                           # what was charged
    assert order_edit.money(order.total - order.refund_amount) == bill.total
    assert order.stage == str(OrderStage.PAID_SLOT_BOOKED)               # part refund
    # A part refund before delivery sends the usual refund message (owner's
    # rule above; it once went to the gateway alone, 17 Dec 2026), and no other.
    assert [s[0] for s in sender.sent] == ["refund_processed"]
    assert sender.sent[0][1][0] == f"{-bill.difference:.2f}"


async def test_a_stale_confirm_is_refused(admin, session, customer, outlet, menu):
    order = await _order(session, customer, outlet)
    admin.post(f"/admin/orders/{NUMBER}/edit/dishes",
               data={f"qty_{SAMBAR}": "1", f"qty_{RASAM}": "1", "confirm": "1", "expect": "-1.00"})
    await session.refresh(order)
    assert order.items[0]["quantity"] == 2 and not order.refund_amount


async def test_adding_a_dish_sends_a_payment_link_and_the_webhook_settles_it(
        admin, session, customer, outlet, menu, sender, monkeypatch):
    order = await _order(session, customer, outlet)
    charged = order.total
    form = {f"qty_{SAMBAR}": "2", f"qty_{RASAM}": "1", "add_id": "kerala-sambar-appam",
            "add_qty": "2"}
    check = admin.post(f"/admin/orders/{NUMBER}/edit/dishes", data=form)
    bill = await order_edit.quote_dishes(session, order, {}, [("kerala-sambar-appam", 2)])
    assert bill.difference > 0
    assert "Confirm and send link for" in check.text
    assert sender.sent == []
    admin.post(f"/admin/orders/{NUMBER}/edit/dishes",
               data={**form, "confirm": "1", "expect": str(bill.difference)})
    await session.refresh(order)
    assert order.total == charged and order.item_count == 5
    entry = order.top_ups[0]
    assert entry["number"] == f"{NUMBER}-T1" and entry["status"] == "sent"
    assert Decimal(entry["amount"]) == bill.difference
    name, values, button = sender.sent[-1]
    assert name == "shero_payment_link_v2" and button == f"{NUMBER}-T1"
    assert values[1] == f"{NUMBER}-T1" and values[2] == entry["amount"]

    # The short link opens the top-up's checkout.
    from app.api.routes import pay
    web = FastAPI()
    web.include_router(pay.router)
    web.dependency_overrides[get_session] = lambda: session
    link = TestClient(web, follow_redirects=False).get(f"/pay/{NUMBER}-T1")
    assert link.status_code == 302 and link.headers["location"] == entry["url"]

    # Paid: the order's charged total grows; the order's own paid flow never runs.
    from app.api.routes import webhooks_stripe
    called = []

    async def never(*a, **kw):
        called.append(a)
    monkeypatch.setattr(payments, "handle_payment_success", never)
    event = {"type": "checkout.session.completed", "id": "evt",
             "data": {"object": {"metadata": {"order_id": str(order.id),
                                              "order_number": f"{NUMBER}-T1"},
                                 "payment_status": "paid", "payment_intent": "pi_top",
                                 "amount_total": int(bill.difference * 100)}}}
    monkeypatch.setattr(webhooks_stripe, "verify_webhook", lambda p, s: event)

    class FakeRequest:
        async def body(self):
            return b"{}"

    for _ in range(2):                                     # Stripe delivers twice
        result = await webhooks_stripe.stripe_webhook(FakeRequest(), session=session,
                                                      stripe_signature="sig")
        assert result["top_up"] == f"{NUMBER}-T1"
    assert called == []
    assert order.total == charged + bill.difference
    assert order.top_ups[0]["status"] == "paid"
    paid_page = TestClient(web, follow_redirects=False).get(f"/pay/{NUMBER}-T1")
    assert paid_page.status_code == 200 and "Already paid" in paid_page.text


async def test_an_unpaid_order_gets_a_new_total_and_its_old_link_closed(admin, session, customer,
                                                                       outlet, menu, monkeypatch):
    from app.integrations.stripe_gw import checkout
    closed = []

    async def expire(session_id):
        closed.append(session_id)
    monkeypatch.setattr(checkout, "expire_session", expire)
    order = await _order(session, customer, outlet, paid=False)
    form = {f"qty_{SAMBAR}": "1", f"qty_{RASAM}": "1"}
    bill = await order_edit.quote_dishes(session, order, {SAMBAR: 1}, [])
    admin.post(f"/admin/orders/{NUMBER}/edit/dishes",
               data={**form, "confirm": "1", "expect": str(bill.difference)})
    await session.refresh(order)
    assert order.total == bill.total and order.payment_status == str(PaymentStatus.EXPIRED)
    assert closed == ["mock_" + NUMBER]


async def test_refund_needs_a_confirm_naming_the_amount(admin, session, customer, outlet, sender):
    order = await _order(session, customer, outlet)
    first = admin.post(f"/admin/orders/{NUMBER}/edit/refund",
                       data={"amount": "5", "reason": "Late delivery"})
    assert first.status_code == 200 and "Confirm refund of" in first.text
    await session.refresh(order)
    assert not order.refund_amount
    admin.post(f"/admin/orders/{NUMBER}/edit/refund",
               data={"amount": "5", "reason": "Late delivery", "confirm": "1"})
    await session.refresh(order)
    assert order.refund_amount == Decimal("5.00")
    assert "Refunded 5.00: Late delivery" in order.edits[-1]["what"]


async def test_an_executive_cannot_move_money(session, customer, outlet, monkeypatch, sender):
    order = await _order(session, customer, outlet)
    exec_client = _client(session, monkeypatch, role="executive")
    exec_client.post(f"/admin/orders/{NUMBER}/edit/refund",
                     data={"amount": "5", "reason": "x", "confirm": "1"})
    await session.refresh(order)
    assert not order.refund_amount


async def test_mark_as_test_and_back(admin, session, customer, outlet):
    order = await _order(session, customer, outlet)
    admin.post(f"/admin/orders/{NUMBER}/edit/test", data={"marked_test": "1"})
    await session.refresh(order)
    assert order.marked_test is True
    admin.post(f"/admin/orders/{NUMBER}/edit/test", data={"marked_test": "0"})
    await session.refresh(order)
    assert order.marked_test is False and len(order.edits) == 2


async def test_the_migration_adds_both_columns():
    text = (Path(__file__).resolve().parents[2] / "alembic" / "versions"
            / "0038_order_edits.py").read_text(encoding="utf-8")
    assert 'down_revision = "0037_order_marked_test"' in text
    assert '"edits"' in text and '"top_ups"' in text


async def test_a_goodwill_refund_is_not_taken_back_by_a_dish_change(session, customer, outlet,
                                                                    menu):
    """The difference is new bill - bill as it stands, not - what was charged."""
    order = await _order(session, customer, outlet)
    order.refund_amount = Decimal("5.00")
    bill = await order_edit.quote_dishes(session, order, {RASAM: 0}, [])
    rasam_tax = order_edit.money(Decimal("9.50") * Decimal(str(settings.tax_percent)) / 100)
    assert bill.difference == -(Decimal("9.50") + rasam_tax)


async def test_the_bill_follows_checkout_for_loyalty_and_free_delivery(session, customer, outlet,
                                                                      menu, monkeypatch):
    monkeypatch.setattr(settings, "tax_percent", 10)
    order = await _order(session, customer, outlet)
    # Free delivery ($5 off) and $2 of loyalty points; an order's discount holds
    # both (orders.create), so each is taken off once. Checkout taxes the dishes
    # less the points only: free delivery is not a dish discount.
    order.discount, order.loyalty_discount = Decimal("7.00"), Decimal("2.00")
    order.tax = Decimal("3.25")                                   # (34.50 - 2.00) x 10%
    unchanged = await order_edit.quote_dishes(session, order, {SAMBAR: 2}, [])
    assert unchanged.charged == Decimal("34.50") + 5 + Decimal("3.25") - 5 - 2
    assert unchanged.difference == 0


async def test_an_order_priced_another_way_is_refused(session, customer, outlet, menu):
    order = await _order(session, customer, outlet)
    order.tax = Decimal("1.11")                     # per-dish GST: not the usual rule
    with pytest.raises(order_edit.EditError):
        await order_edit.quote_dishes(session, order, {RASAM: 0}, [])


# --- Out of stock (owner, 17 Dec 2026): a dish the kitchen cannot make comes
# off the paid order and only that dish's share is refunded.

async def _coupon_order(session, customer, outlet, menu, percent="30"):
    """SHERO30 on a paid order: two Drumstick Sambar (25.00) and a Tomato
    Rasam (9.50); the coupon took 30% of the dishes."""
    from app.db.models.promotion import DiscountType, Promotion
    promo = Promotion(title="30% off", code="SHERO30", discount_type=DiscountType.PERCENT,
                      discount_value=Decimal(percent))
    session.add(promo)
    await session.flush()
    order = await _order(session, customer, outlet)
    coupon = order_edit.money(Decimal("34.50") * Decimal(percent) / 100)
    tax = order_edit.money((Decimal("34.50") - coupon) * Decimal(str(settings.tax_percent)) / 100)
    order.promotion_id, order.promo_code = promo.id, "SHERO30"
    order.discount, order.tax = coupon, tax
    order.total = Decimal("34.50") + Decimal("5.00") + tax - coupon
    await session.flush()
    return order


async def test_a_percentage_coupon_follows_the_dishes_so_the_refund_is_what_was_paid(
        session, customer, outlet, menu):
    order = await _coupon_order(session, customer, outlet, menu)
    bill = await order_edit.quote_dishes(session, order, {RASAM: 0}, [])
    # The rasam cost the customer 9.50 - 30% plus tax on that, never 9.50 + its tax.
    paid_for_it = order_edit.money(Decimal("9.50") * Decimal("0.70"))
    tax_on_it = order_edit.money(order.tax) - bill.tax
    assert -bill.difference == paid_for_it + tax_on_it
    assert -bill.difference < Decimal("9.50")


async def _available(session, rid):
    from app.db.models import MenuItem
    dish = (await session.execute(select(MenuItem).where(MenuItem.retailer_id == rid))).scalar_one()
    await session.refresh(dish)
    return dish.is_available


async def test_remove_and_refund_defaults_to_not_delivered_and_never_blocks_the_menu(
        admin, session, customer, outlet, menu, sender):
    """Owner, 17 Dec 2026: the dish was not delivered, not out of stock, and
    marking it so blocked its orders. The button is Remove & refund; the
    reason is picked on the confirm screen; the menu box starts unticked and
    works only with "Out of stock"."""
    order = await _coupon_order(session, customer, outlet, menu)
    check = admin.post(f"/admin/orders/{NUMBER}/edit/dishes", data={"remove": RASAM})
    assert check.status_code == 200 and "data-removal-options" in check.text
    assert '<option value="not_delivered" selected>Not delivered</option>' in check.text
    assert "Kitchen not making it today" in check.text
    assert re.search(r'name="mark_menu" value="1" class="mt-0.5"', check.text)    # not checked
    await session.refresh(order)
    assert len(order.items) == 2                                          # nothing saved yet
    bill = await order_edit.quote_dishes(session, order, {RASAM: 0}, [])
    # Even with the menu box ticked, "Not delivered" leaves the dish on the menu.
    got = admin.post(f"/admin/orders/{NUMBER}/edit/dishes",
                     data={"remove": RASAM, "reason": "not_delivered", "confirm": "1",
                           "expect": str(bill.difference), "mark_menu": "1", "tell": "1"})
    assert got.status_code == 303
    await session.refresh(order)
    assert [line["retailer_id"] for line in order.items] == [SAMBAR]
    assert order.refunds[-1]["reason"] == "Not delivered: Tomato Rasam"
    assert any(e["what"] == "Reason: Not delivered: Tomato Rasam" for e in order.edits or [])
    assert await _available(session, RASAM) is True
    assert [s[0] for s in sender.sent] == ["refund_processed", "text"]
    assert "Tomato Rasam was missing from your order" in sender.sent[1][1][1]


async def test_kitchen_not_making_it_today_says_so_and_keeps_the_menu(
        admin, session, customer, outlet, menu, sender):
    order = await _coupon_order(session, customer, outlet, menu)
    bill = await order_edit.quote_dishes(session, order, {RASAM: 0}, [])
    admin.post(f"/admin/orders/{NUMBER}/edit/dishes",
               data={"remove": RASAM, "reason": "kitchen", "confirm": "1",
                     "expect": str(bill.difference), "tell": "1"})
    await session.refresh(order)
    assert order.refunds[-1]["reason"] == "Kitchen not making it today: Tomato Rasam"
    assert "the kitchen is not making Tomato Rasam today" in sender.sent[-1][1][1]
    assert await _available(session, RASAM) is True


async def test_out_of_stock_turns_the_dish_off_only_when_ticked(
        admin, session, customer, outlet, menu, sender):
    order = await _coupon_order(session, customer, outlet, menu)
    bill = await order_edit.quote_dishes(session, order, {RASAM: 0}, [])
    admin.post(f"/admin/orders/{NUMBER}/edit/dishes",
               data={"remove": RASAM, "reason": "out_of_stock", "confirm": "1",
                     "expect": str(bill.difference), "mark_menu": "1"})
    assert await _available(session, RASAM) is False
    assert [s[0] for s in sender.sent] == ["refund_processed"]            # note not ticked


async def test_without_the_boxes_nothing_but_the_refund_message_goes(
        admin, session, customer, outlet, menu, sender):
    order = await _coupon_order(session, customer, outlet, menu)
    bill = await order_edit.quote_dishes(session, order, {RASAM: 0}, [])
    admin.post(f"/admin/orders/{NUMBER}/edit/dishes",
               data={"remove": RASAM, "reason": "out_of_stock", "confirm": "1",
                     "expect": str(bill.difference)})
    assert [s[0] for s in sender.sent] == ["refund_processed"]
    assert await _available(session, RASAM) is True


async def test_the_confirm_screen_explains_every_rupee_of_the_refund(
        admin, session, customer, outlet, menu, sender):
    """Both bills line by line and the dish taken off as list price - its
    coupon share + tax = its refund (owner, 17 Dec 2026: "explain all these
    things fully in this screen")."""
    order = await _coupon_order(session, customer, outlet, menu)
    bill = await order_edit.quote_dishes(session, order, {RASAM: 0}, [])
    d = bill.removed[0]
    assert (d["name"], d["price"], d["coupon"], d["paid"]) == (
        "Tomato Rasam", Decimal("9.50"), Decimal("2.85"), Decimal("6.65"))
    assert d["refund"] == -bill.difference                       # adds up to the refund
    assert bill.now.total == order.total and bill.now.coupon == order.discount
    page = admin.post(f"/admin/orders/{NUMBER}/edit/dishes", data={"remove": RASAM}).text
    assert "data-bill-compare" in page and "data-refund-explained" in page
    assert "Coupon SHERO30 (30% of the dishes)" in page
    assert "its 30% coupon share" in page and "Delivery" in page


async def test_a_late_hand_set_delivered_asks_no_feedback(admin, session, customer, outlet):
    """17 Dec 2026: seven SMO India orders set Delivered by hand days after their
    slot each got "how was your food?" 30 minutes later. An order closed out
    more than COURIER_MESSAGE_HOURS after it was due asks for no feedback."""
    from app.services import order_updates
    from app.services import orders as order_service

    slot_old = await _slot(session, outlet, 1)
    late = await _order(session, customer, outlet, slot=slot_old)
    # Its slot was three days ago, and it was never marked delivered.
    late.slot_starts_at = late.slot_ends_at = datetime.now(timezone.utc) - timedelta(days=3)
    await session.flush()
    notes = await order_edit.set_status(session, late, "Delivered", "ops@shero.test")
    assert late.feedback_requested_at is not None and "not be asked for feedback" in notes[0]
    assert "No feedback request" in late.edits[-1]["what"]
    # The feedback job finds nothing to ask, even once its delay has passed.
    due = await order_service.find_orders_for_feedback(
        session, now=datetime.now(timezone.utc) + timedelta(hours=2))
    assert late not in due

    # Delivered on time: the request still goes out as before.
    assert order_updates.late_delivered(late) is True
    late.slot_starts_at = late.slot_ends_at = datetime.now(timezone.utc) - timedelta(hours=1)
    assert order_updates.late_delivered(late) is False


async def test_the_team_sets_when_each_step_happened(admin, session, customer, outlet, sender):
    """Owner, 19 Dec 2026: "delivery date option not available": an order pressed
    Delivered late keeps the press as its delivery time unless the team can set
    it. Times are typed in the business's zone; nobody is messaged."""
    from zoneinfo import ZoneInfo
    order = await _order(session, customer, outlet)
    page = admin.get(f"/admin/orders/{NUMBER}/edit?tab=status").text
    assert "data-edit-times" in page and 'name="delivered_at"' in page
    # Owner, 21 Dec 2026: the box was locked behind "Set the status to Delivered
    # first". It is open; a time saved there also sets the order Delivered.
    assert not re.search(r'name="delivered_at"[^>]*disabled', page)
    assert "data-sets-delivered" in page and "Set the status to Delivered first" not in page
    zone = ZoneInfo(settings.default_timezone)
    order.paid_at = datetime.now(timezone.utc) - timedelta(hours=5)
    order.created_at = order.paid_at
    await session.flush()
    four_h = (datetime.now(timezone.utc) - timedelta(hours=4)).astimezone(zone).strftime("%Y-%m-%dT%H:%M")
    two_h = (datetime.now(timezone.utc) - timedelta(hours=2)).astimezone(zone).strftime("%Y-%m-%dT%H:%M")
    res = admin.post(f"/admin/orders/{NUMBER}/edit/times", data={"delivered_at": four_h})
    assert res.status_code == 303
    await session.refresh(order)
    assert order.stage == str(OrderStage.DELIVERED)
    assert order.delivered_at.replace(tzinfo=order.delivered_at.tzinfo or timezone.utc).astimezone(zone).strftime("%Y-%m-%dT%H:%M") == four_h
    assert any(e["what"].endswith("-> Delivered") for e in order.edits)
    assert sender.sent == []                                           # nobody messaged
    assert "data-sets-delivered" not in admin.get(f"/admin/orders/{NUMBER}/edit?tab=status").text
    pressed = order.delivered_at
    three_h = (datetime.now(timezone.utc) - timedelta(hours=3)).astimezone(zone).strftime("%Y-%m-%dT%H:%M")
    res = admin.post(f"/admin/orders/{NUMBER}/edit/times",
                     data={"sent_to_kitchen_at": three_h, "delivered_at": two_h})
    assert res.status_code == 303
    await session.refresh(order)
    assert order.delivered_at != pressed
    assert order.delivered_at.replace(tzinfo=order.delivered_at.tzinfo or timezone.utc).astimezone(zone).strftime("%Y-%m-%dT%H:%M") == two_h
    assert any("Delivered time:" in e["what"] for e in order.edits)
    assert sender.sent == []
    # Out of order, in the future, or a Delivered order with no time: refused, nothing saved.
    later = (datetime.now(timezone.utc) + timedelta(hours=2)).astimezone(zone).strftime("%Y-%m-%dT%H:%M")
    for bad in ({"sent_to_kitchen_at": two_h, "delivered_at": three_h},
                {"delivered_at": later}, {"delivered_at": ""}):
        admin.post(f"/admin/orders/{NUMBER}/edit/times", data=bad)
        await session.refresh(order)
        assert order.delivered_at.replace(tzinfo=order.delivered_at.tzinfo or timezone.utc).astimezone(zone).strftime("%Y-%m-%dT%H:%M") == two_h, bad


async def test_an_old_delivery_time_never_sends_a_late_feedback_request(session, customer, outlet):
    order = await _order(session, customer, outlet)
    order.stage = str(OrderStage.DELIVERED)
    order.created_at = datetime.now(timezone.utc) - timedelta(days=3)
    order.paid_at = order.created_at
    order.delivered_at = None
    order.feedback_requested_at = None
    await session.flush()
    from zoneinfo import ZoneInfo
    zone = settings.default_timezone
    two_days = (datetime.now(timezone.utc) - timedelta(days=2)).astimezone(ZoneInfo(zone)).strftime("%Y-%m-%dT%H:%M")
    notes = order_edit.set_times(order, {"delivered_at": two_days}, zone, "ops@shero.test")
    assert order.feedback_requested_at is not None and any("not be asked for feedback" in n for n in notes)
    # A recent one leaves the feedback request to go as usual.
    fresh = await _order_number(session, customer, outlet, "SHO-TIMES-2")
    fresh.stage, fresh.feedback_requested_at = str(OrderStage.DELIVERED), None
    fresh.created_at = fresh.paid_at = datetime.now(timezone.utc) - timedelta(hours=2)
    hour = (datetime.now(timezone.utc) - timedelta(hours=1)).astimezone(ZoneInfo(zone)).strftime("%Y-%m-%dT%H:%M")
    order_edit.set_times(fresh, {"delivered_at": hour}, zone, "ops@shero.test")
    assert fresh.feedback_requested_at is None


async def _order_number(session, customer, outlet, number):
    order = Order(order_number=number, customer_id=customer.id, outlet_id=outlet.id, items=[],
                  item_count=0, total=Decimal("10"), payment_status=PaymentStatus.PAID,
                  stage=OrderStage.PAID_SLOT_BOOKED, paid_at=datetime.now(timezone.utc))
    session.add(order)
    await session.flush()
    return order


async def test_a_cancelled_order_says_why(admin, session, customer, outlet):
    """Owner, 19 Dec 2026: "why refunded this" - the reason sits by the badges."""
    order = await _order(session, customer, outlet)
    order.stage = str(OrderStage.REFUNDED)
    order.cancel_reason = "Cancelled by the kitchen (POS): This is a test order"
    await session.flush()
    page = admin.get(f"/admin/orders/{NUMBER}/edit").text
    block = page.split("data-cancel-reason", 1)[1].split("</span>\n", 1)[0]
    assert "Why:" in block and "Cancelled by the kitchen (POS): This is a test order" in block
    order.stage = str(OrderStage.PAID_SLOT_BOOKED)
    await session.flush()
    assert "data-cancel-reason" not in admin.get(f"/admin/orders/{NUMBER}/edit").text


async def test_the_dishes_tab_shows_the_bill_summary(admin, session, customer, outlet, menu):
    """Owner, 21 Dec 2026: "where can I see the bill summary?" (SMO India had
    none): dishes, delivery fee, tax, coupon, total billed, refunded and kept."""
    import re
    order = await _order(session, customer, outlet)
    order.discount, order.promo_code, order.total = Decimal("4.00"), "SAVE4", order.total - Decimal("4.00")
    order.refund_amount = Decimal("9.50")
    order.payment_method = "apple_pay"
    await session.flush()
    page = admin.get(f"/admin/orders/{NUMBER}/edit?tab=dishes").text
    assert "Paid by <b data-bill-method>Apple Pay</b>" in page
    bill = page.split("data-bill-summary", 1)[1].split("</table>", 1)[0]
    got = dict(re.findall(r'data-bill="([a-z]+)">([^<]+)<', bill))
    assert got["dishes"].endswith("34.50") and got["delivery"].endswith("5.00")
    assert got["tax"].endswith(f"{order.tax:.2f}") and got["coupon"].startswith("−") and got["coupon"].endswith("4.00")
    assert got["total"].endswith(f"{order.total:.2f}") and got["refunded"].endswith("9.50")
    assert got["kept"].endswith(f"{order.total - Decimal('9.50'):.2f}") and "SAVE4" in bill
