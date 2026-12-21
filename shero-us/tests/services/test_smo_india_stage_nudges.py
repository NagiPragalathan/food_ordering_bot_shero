"""SMO India's stage follow-ups (smo_*, approved on its number 2026-12-02) on
its Nudges page: all of them can be added, and each one's dish, slot, payment
link, hold time or area is filled from the customer's own cart and orders when
it goes - or it is skipped for that customer, never sent with a guess."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.db.models import LeadStage, Order, OrderStage, PaymentStatus
from app.services import kitchen, payments
from app.services.customers import get_or_create_conversation
from app.services.nudges import config, messages, runner
from app.services.nudges.config import Message, NudgeSettings
from tests.admin.test_nudges_admin import admin  # noqa: F401 - fixture
from tests.services.test_dst_nudges_and_crm import (NOW, _row, dst,  # noqa: F401 - fixtures
                                                    gallabox_rows, no_zoho)
from tests.services.test_nudges import at_stage, lead_of, phone  # noqa: F401 - fixture

# As approved on SMO India's number (read from Gallabox 2026-12-02).
BODIES = {
    "smo_enquiry_nudge": "Hi {{1}}, today's home-cooked menu from Shero home kitchens near you "
                         "is ready. Reply ORDER FOOD to see it.",
    "smo_pick_cuisine": "Hi {{1}}, thanks for sharing your details. Chettinad, Kerala or Andhra "
                        "today? Reply ORDER FOOD to see what's cooking near you.",
    "smo_cuisine_nudge": "Hi {{1}}, good choice. Today's menu is ready in Shero home kitchens "
                         "near you. Reply ORDER FOOD to add it to your cart.",
    "smo_cart_reminder": "Hi {{1}}, your {{2}} is still in your cart. Reply ORDER FOOD to pick a "
                         "slot and confirm.",
    "smo_area_live": "Good news, {{1}}: Shero home kitchens now deliver to {{2}}. Reply ORDER "
                     "FOOD to see today's menu.",
    "smo_pick_slot": "Hi {{1}}, your Shero home kitchen is set. Reply ORDER FOOD to pick a "
                     "delivery slot.",
    "smo_slot_held": "Hi {{1}}, your {{2}} slot is held for you. Reply ORDER FOOD to finish your "
                     "order.",
    "smo_payment_reminder": "Hi {{1}}, your meal is one step away. Complete payment here: {{2}}. "
                            "Your slot is held until {{3}}. Thank you!",
    "smo_payment_retry": "Hi {{1}}, let's complete your order. Here's a new payment link: {{2}}. "
                         "Thank you!",
    "smo_meal_feedback": "Hi {{1}}, how was your meal from the Shero home kitchen? Reply with a "
                         "rating from 1 to 5.",
    "smo_reorder": "Hi {{1}}, this week's menu has {{2}}. Reply ORDER FOOD to order again.",
}
CATEGORY = {"smo_payment_reminder": "UTILITY"}

CART = LeadStage.CART_CREATED.value
SLOT = LeadStage.SLOT_SELECTED.value
LINK_SENT = LeadStage.PAYMENT_LINK_SENT.value
FAILED = LeadStage.PAYMENT_FAILED.value
NOT_SERVED = LeadStage.NOT_SERVICEABLE.value


def _rows() -> list[dict]:
    return [_row(name, body, CATEGORY.get(name, "MARKETING")) for name, body in BODIES.items()]


# --- the list --------------------------------------------------------------------------
async def test_all_eleven_can_be_added_on_smo_india(dst, gallabox_rows):
    gallabox_rows += _rows()
    found = {m["name"]: m for m in await messages.addable(set())}
    assert sorted(found) == sorted(BODIES)
    assert found["smo_enquiry_nudge"]["text"].startswith("Hi {name}, today's home-cooked menu")
    assert found["smo_cart_reminder"]["text"] == (
        "Hi {name}, your {dish} is still in your cart. Reply ORDER FOOD to pick a slot and confirm.")
    assert found["smo_area_live"]["text"].startswith("Good news, {name}: Shero home kitchens now "
                                                     "deliver to {area}.")
    # Saved as messages, each goes back to WhatsApp exactly as it was approved.
    for name, row in found.items():
        spec = messages.spec(Message(**row))
        assert spec.sample_body == BODIES[name], name
    assert messages.spec(Message(**found["smo_payment_reminder"])).params == (
        "customer_name", "link", "time")


async def test_values_are_never_guessed(dst, gallabox_rows):
    gallabox_rows += [
        # Not one whose values are known.
        _row("smo_mystery", "Hi {{1}}, your {{2}} is waiting for you."),
        # A known name, but not the shape it was approved with.
        _row("smo_cart_reminder", "Hi {{1}}, your {{2}} and {{3}} are still in your cart."),
        # Utility, and needs a quotation link: not a nudge.
        _row("dst_quotation_party", "Hi {{1}}, your quotation is ready: {{2}}", "UTILITY"),
    ]
    assert await messages.addable(set()) == []


async def test_shero_us_list_is_unchanged(gallabox_rows):
    gallabox_rows += [_row("smo_cart_reminder", BODIES["smo_cart_reminder"]),
                      _row("smo_payment_reminder", BODIES["smo_payment_reminder"], "UTILITY")]
    assert await messages.addable(set()) == []


def test_a_message_written_on_the_page_holds_only_the_name():
    with pytest.raises(ValueError, match="only placeholder"):
        Message(name="dst_nudge_cart", text="Hi {name}, your {dish} is waiting for you today.")
    message = Message(name="smo_cart_reminder", source="whatsapp", buttons=[],
                      text="Hi {name}, your {dish} is still in your cart. Reply ORDER FOOD.")
    assert message.fields == ("name", "dish")
    assert messages.preview(message) == ("Hi Asha, your Chettinad Chicken Curry is still in your "
                                         "cart. Reply ORDER FOOD.")


# --- filling the values when they go -------------------------------------------------------
async def rule_on(session, stage: str, name: str) -> None:
    text = messages.from_template(_row(name, BODIES[name], CATEGORY.get(name, "MARKETING")))
    assert text is not None
    data = NudgeSettings(messages=[Message(**text)]).model_dump()
    data["enabled"] = True
    for rule in data["rules"]:
        if rule["stage"] == stage:
            rule.update(active=True, message=name, wait_hours=1, no_response_hours=24)
    await config.save(session, data, "test")


def _order(customer, **fields) -> Order:
    return Order(order_number="DST-261202-PAY01", customer_id=customer.id, items=[],
                 currency="INR", stage=OrderStage.PENDING_PAYMENT, **fields)


async def test_the_cart_reminder_names_a_dish_in_their_cart(session, customer, menu, phone, dst,
                                                            no_zoho):  # noqa: F811
    await rule_on(session, CART, "smo_cart_reminder")
    dish = next(iter(menu.values()))
    conversation = await get_or_create_conversation(session, customer)
    conversation.set(cart=[{"retailer_id": dish.retailer_id, "name": "an old name",
                            "quantity": 2, "unit_price": "250"}])
    at_stage(customer, CART, hours_ago=2, now=NOW)

    await runner.run(session, NOW)
    assert phone.nudges() == ["smo_cart_reminder"]
    assert phone.sent[-1].payload["values"] == ["Asha", dish.name]       # the menu's name now


async def test_no_dish_on_the_menu_skips_it_and_they_still_move_on(session, customer, menu, phone,
                                                                    dst, no_zoho):  # noqa: F811
    await rule_on(session, CART, "smo_cart_reminder")
    dish = next(iter(menu.values()))
    dish.is_available = False
    conversation = await get_or_create_conversation(session, customer)
    conversation.set(cart=[{"retailer_id": dish.retailer_id, "name": dish.name, "quantity": 1,
                            "unit_price": "250"}])
    at_stage(customer, CART, hours_ago=2, now=NOW)

    counts = await runner.run(session, NOW)
    assert counts["skipped"] == 1 and counts["sent"] == 0 and phone.nudges() == []
    lead = await lead_of(session, customer)
    assert lead.waiting == ("Skipped smo_cart_reminder: no dish from their cart or last order is "
                            "on the menu now")
    await runner.run(session, NOW + timedelta(minutes=5))
    assert phone.nudges() == []                                         # skipped once, not retried
    # As after a send: no answer for a day, into No response.
    await runner.run(session, NOW + timedelta(hours=25))
    assert (await lead_of(session, customer)).bucket == "no_response"


async def test_the_payment_reminder_sends_their_open_link_and_hold_time(session, customer, phone,
                                                                         dst, no_zoho):  # noqa: F811
    await rule_on(session, LINK_SENT, "smo_payment_reminder")
    order = _order(customer, payment_status=PaymentStatus.LINK_SENT,
                   payment_link_expires_at=NOW + timedelta(minutes=20))
    session.add(order)
    at_stage(customer, LINK_SENT, hours_ago=2, now=NOW)

    await runner.run(session, NOW)
    # 06:20 UTC is 11:50 in Kolkata.
    assert phone.sent[-1].payload["values"] == [
        "Asha", payments.payment_short_url("DST-261202-PAY01"), "11:50 AM"]


async def test_a_run_out_link_skips_the_payment_reminder(session, customer, phone, dst,
                                                         no_zoho):  # noqa: F811
    await rule_on(session, LINK_SENT, "smo_payment_reminder")
    session.add(_order(customer, payment_status=PaymentStatus.LINK_SENT,
                       payment_link_expires_at=NOW - timedelta(minutes=1)))
    at_stage(customer, LINK_SENT, hours_ago=2, now=NOW)

    await runner.run(session, NOW)
    assert phone.nudges() == []
    assert (await lead_of(session, customer)).waiting == (
        "Skipped smo_payment_reminder: their slot hold and payment link have run out")


async def test_the_payment_retry_link_is_their_ordering_page_once_the_link_ran_out(
        session, customer, phone, dst, no_zoho):  # noqa: F811
    await rule_on(session, FAILED, "smo_payment_retry")
    session.add(_order(customer, payment_status=PaymentStatus.EXPIRED,
                       payment_link_expires_at=NOW - timedelta(hours=1)))
    at_stage(customer, FAILED, hours_ago=2, now=NOW)

    await runner.run(session, NOW)
    name, link = phone.sent[-1].payload["values"]
    assert name == "Asha" and link.startswith(f"{dst.public_base_url.rstrip('/')}/order/")


@pytest.mark.parametrize(("hours_ahead", "sent"), [(6, True), (-1, False)])
async def test_the_slot_held_message_needs_a_slot_still_to_come(session, customer, phone, dst,
                                                                 no_zoho, hours_ahead,
                                                                 sent):  # noqa: F811
    await rule_on(session, SLOT, "smo_slot_held")
    conversation = await get_or_create_conversation(session, customer)
    conversation.set(slot_label="Today 7:00 PM - 8:00 PM",
                     slot_starts_at=(NOW + timedelta(hours=hours_ahead)).isoformat())
    at_stage(customer, SLOT, hours_ago=2, now=NOW)

    await runner.run(session, NOW)
    if sent:
        assert phone.sent[-1].payload["values"] == ["Asha", "Today 7:00 PM - 8:00 PM"]
    else:
        assert phone.nudges() == []
        assert (await lead_of(session, customer)).waiting.startswith("Skipped smo_slot_held")


@pytest.mark.parametrize("served", [True, False])
async def test_area_live_goes_only_once_a_kitchen_serves_their_pin(session, customer, phone, dst,
                                                                    no_zoho, monkeypatch,
                                                                    served):  # noqa: F811
    async def check(session, point, **_):
        assert point.postal_code == "600042"
        return SimpleNamespace(is_serviceable=served)

    monkeypatch.setattr(kitchen, "check_service", check)
    await rule_on(session, NOT_SERVED, "smo_area_live")
    customer.postal_code = "600042"
    at_stage(customer, NOT_SERVED, hours_ago=2, now=NOW)

    await runner.run(session, NOW)
    if served:
        assert phone.sent[-1].payload["values"] == ["Asha", "600042"]
    else:
        assert phone.nudges() == []
        assert (await lead_of(session, customer)).waiting == (
            "Skipped smo_area_live: no kitchen delivers to their saved location yet")


# --- the page ------------------------------------------------------------------------------
async def test_the_page_says_what_each_one_fills_in(admin, session, monkeypatch):  # noqa: F811
    # The page is the same for every business; this is what SMO India's list holds.
    row = {"name": "smo_cart_reminder", "buttons": [], "source": "whatsapp",
           "text": "Hi {name}, your {dish} is still in your cart. Reply ORDER FOOD to pick a slot "
                   "and confirm."}

    async def addable(taken):
        return [row] if row["name"] not in taken else []

    monkeypatch.setattr(messages, "addable", addable)
    page = admin.get("/admin/nudges?tab=messages").text
    assert "1 approved message already on WhatsApp" in page
    assert "Fills in a dish from their cart or last order for each customer" in page

    admin.post("/admin/nudges/messages/from-whatsapp", data={"all": "on"})
    cfg = await config.load(session)
    assert [m.name for m in cfg.messages] == ["smo_cart_reminder"]
    page = admin.get("/admin/nudges?tab=messages").text
    assert "Hi Asha, your Chettinad Chicken Curry is still in your cart." in page
    assert "smo_cart_reminder" in admin.get("/admin/nudges?tab=rules").text
