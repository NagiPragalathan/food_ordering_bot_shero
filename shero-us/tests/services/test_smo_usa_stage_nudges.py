"""SMO USA's stage follow-ups (smo_us_*, SMO USA.pdf, submitted on Shero US's
number 2026-12-02) on its Nudges page: once approved, all five can be added
and chosen in the stage rules. The payment ones fill in the customer's own
payment link when they go, or their ordering page once it has run out."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.config import settings
from app.db.models import LeadStage, Order, OrderStage, PaymentStatus
from app.integrations.gallabox import template_admin
from app.integrations.gallabox.templates import TemplateSpec
from app.services import payments
from app.services.nudges import config, messages, runner
from app.services.nudges.config import Message, NudgeSettings
from tests.services.test_dst_nudges_and_crm import _row, gallabox_rows  # noqa: F401 - fixture
from tests.services.test_nudges import NOW, at_stage, lead_of, phone  # noqa: F401 - fixture

# As submitted: the PDF's words, {name} as {{1}} and {link} as {{2}}. The
# payment ones end "Thank you!", as SMO India's do: Meta refuses a body that
# ends on a variable.
BODIES = {
    "smo_us_cart_reminder": "Hi {{1}}, your Shero Home Food cart is saved. Send ORDER FOOD to "
                            "pick a delivery slot and confirm your order.",
    "smo_us_pick_slot": "Hi {{1}}, your Shero kitchen is selected. Send ORDER FOOD to choose a "
                        "delivery slot that suits you.",
    "smo_us_slot_held": "Hi {{1}}, your delivery slot is held for you. Send ORDER FOOD to "
                        "complete your order.",
    "smo_us_payment_reminder": "Hi {{1}}, your Shero Home Food order is one step away. Complete "
                               "your payment here: {{2}}. Thank you!",
    "smo_us_payment_retry": "Hi {{1}}, let's complete your order. Here's a new payment link: "
                            "{{2}}. Thank you!",
    "smo_us_party_intro": "Hi {{1}}, Shero Home Food now takes party orders. Hosting a pooja, "
                          "birthday, housewarming or get-together at home? Our Indian home cooks "
                          "can prepare South Indian meals and snack platters for 10 to 30 guests, "
                          "made fresh for your event. Share your date and guest count and we will "
                          "plan the menu with you.",
    "smo_us_party_reminder": "Hi {{1}}, a quick reminder: Shero Home Food takes party orders for "
                             "10 to 30 guests. Book a few days ahead so our cooks can plan your "
                             "menu.",
}
CATEGORY = {"smo_us_payment_reminder": "UTILITY", "smo_us_payment_retry": "UTILITY"}
BUTTONS = {
    "smo_us_party_intro": ("Plan my party order", "Not now"),
    "smo_us_party_reminder": ("Book a party order",),
}


def _rows() -> list[dict]:
    rows = []
    for name, body in BODIES.items():
        row = _row(name, body, CATEGORY.get(name, "MARKETING"))
        if name in BUTTONS:
            row["components"].append({
                "type": "BUTTONS",
                "buttons": [{"type": "QUICK_REPLY", "text": label} for label in BUTTONS[name]],
            })
        rows.append(row)
    return rows


# --- the list --------------------------------------------------------------------------
@pytest.mark.parametrize("name", sorted(BODIES))
def test_each_body_passes_meta_s_rules(name):
    params = ("customer_name",) + (("link",) if "{{2}}" in BODIES[name] else ())
    btns = BUTTONS.get(name, ())
    template_admin.check_body(TemplateSpec(
        name=name, category="MARKETING", trigger="nudge",
        params=params, sample_body=BODIES[name],
        button_kind="quick_reply" if btns else "none", quick_replies=btns))


async def test_all_five_can_be_added_on_smo_usa(gallabox_rows):
    gallabox_rows += _rows() + [
        # One of the 54 SMO follow-ups: still there.
        _row("smo_m1_04", "Rice, dosa, idli or chapati, what you eat it with is up to you. "
                          "Send ORDER FOOD to see the options."),
        # A variable nobody named: still not a nudge.
        _row("smo_us_mystery", "Hi {{1}}, your {{2}} is waiting."),
    ]
    found = {m["name"]: m for m in await messages.addable(set())}
    assert sorted(found) == sorted([*BODIES, "smo_m1_04"])
    assert found["smo_us_cart_reminder"]["text"] == (
        "Hi {name}, your Shero Home Food cart is saved. Send ORDER FOOD to pick a delivery slot "
        "and confirm your order.")
    assert found["smo_us_payment_retry"]["text"].endswith("new payment link: {link}. Thank you!")
    # Saved as messages, each goes back to WhatsApp exactly as it was approved.
    for name in BODIES:
        assert messages.spec(Message(**found[name])).sample_body == BODIES[name], name
    assert messages.spec(Message(**found["smo_us_payment_reminder"])).params == (
        "customer_name", "link")


# --- sending them ----------------------------------------------------------------------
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
    return Order(order_number="SHO-261202-PAY01", customer_id=customer.id, items=[],
                 currency="USD", stage=OrderStage.PENDING_PAYMENT, **fields)


@pytest.mark.parametrize(("stage", "name"), [
    (LeadStage.CART_CREATED.value, "smo_us_cart_reminder"),
    (LeadStage.OUTLET_SELECTED.value, "smo_us_pick_slot"),
    (LeadStage.SLOT_SELECTED.value, "smo_us_slot_held"),
    (LeadStage.NEW_ENQUIRY.value, "smo_us_party_intro"),
    (LeadStage.DETAILS_CAPTURED.value, "smo_us_party_reminder"),
])
async def test_the_stage_messages_send_the_first_name(session, customer, phone, stage,
                                                      name):  # noqa: F811
    await rule_on(session, stage, name)
    at_stage(customer, stage, hours_ago=2)

    await runner.run(session, NOW)
    assert phone.nudges() == [name] and phone.sent[-1].payload["values"] == ["Asha"]


@pytest.mark.parametrize("stage", [LeadStage.PAYMENT_LINK_SENT.value,
                                   LeadStage.PAYMENT_ABANDONED.value])
async def test_the_payment_reminder_sends_their_open_link(session, customer, phone,
                                                          stage):  # noqa: F811
    await rule_on(session, stage, "smo_us_payment_reminder")
    session.add(_order(customer, payment_status=PaymentStatus.LINK_SENT,
                       payment_link_expires_at=NOW + timedelta(minutes=20)))
    at_stage(customer, stage, hours_ago=2)

    await runner.run(session, NOW)
    assert phone.sent[-1].payload["values"] == [
        "Asha", payments.payment_short_url("SHO-261202-PAY01")]


async def test_the_payment_retry_sends_their_ordering_page_once_the_link_ran_out(
        session, customer, phone):  # noqa: F811
    await rule_on(session, LeadStage.PAYMENT_FAILED.value, "smo_us_payment_retry")
    session.add(_order(customer, payment_status=PaymentStatus.EXPIRED,
                       payment_link_expires_at=NOW - timedelta(hours=1)))
    at_stage(customer, LeadStage.PAYMENT_FAILED.value, hours_ago=2)

    await runner.run(session, NOW)
    name, link = phone.sent[-1].payload["values"]
    assert name == "Asha" and link.startswith(f"{settings.public_base_url.rstrip('/')}/order/")


async def test_no_order_to_pay_for_skips_the_payment_retry(session, customer, phone):  # noqa: F811
    await rule_on(session, LeadStage.PAYMENT_FAILED.value, "smo_us_payment_retry")
    at_stage(customer, LeadStage.PAYMENT_FAILED.value, hours_ago=2)

    await runner.run(session, NOW)
    assert phone.nudges() == []
    assert (await lead_of(session, customer)).waiting == (
        "Skipped smo_us_payment_retry: they have no cart or unpaid order to pay for")
