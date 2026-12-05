"""Party Orders' follow-ups after WhatsApp's 24-hour window, like the other
bots' Nudges: the approved template chosen on the Nudges tab goes instead of
the bot's own message - a stage's reminders, the Later check-in, and the
updates after payment - filled per order."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.integrations.gallabox import template_admin, template_status
from app.party import config, nudges, orders, wa_templates
from app.party import content as c
from app.party.wa_templates import live as real_live
from tests.party.conftest import approve, to_link
from tests.party.test_web import _planned

PAGE = "/dst/admin/party"
# A weekday noon in India, inside the sending hours.
NOON = datetime(2026, 12, 2, 6, 30, tzinfo=timezone.utc)
RNR_1 = "Hi {{1}}, just checking in — are you still planning your order with us?"
RNR_2 = "Hi {{1}}, we'd love to help with your catering — let us know a good time to call."


async def _quiet_since(order, when):
    order.last_activity_at = when
    order.last_inbound_at = when


async def test_after_24_hours_the_stage_reminder_goes_as_its_template(
        session, cfg, rec, templates_on_the_number):
    approve(templates_on_the_number, "dst_rnr_2", RNR_2)
    order = await to_link(session, cfg)
    order.nudges_sent = {c.LINK_SENT: 1}
    await _quiet_since(order, NOON - timedelta(hours=24, minutes=30))
    rec.clear()
    assert await nudges.run(session, at=NOON) == 1
    assert rec.last() == ("template", "dst_rnr_2", ("Priya",))
    assert order.nudges_sent[c.LINK_SENT] == 2
    details = [e.detail for e in await orders.timeline(session, order)]
    assert any("[template dst_rnr_2] Hi Priya, we'd love to help" in d for d in details)


async def test_a_payment_reminder_after_24_hours_carries_the_pay_link(
        session, cfg, rec, templates_on_the_number):
    approve(templates_on_the_number, "smo_payment_retry",
            "Hi {{1}}, let's complete your order. Here's a new payment link: {{2}}. Thank you!")
    order = await to_link(session, cfg)
    order.stage = c.PAYMENT_PENDING
    await _quiet_since(order, NOON - timedelta(hours=25))
    rec.clear()
    assert await nudges.run(session, at=NOON) == 1
    kind, name, values = rec.last()
    assert (kind, name) == ("template", "smo_payment_retry")
    assert values == ("Priya", f"https://bot.example/dst/party/pay/{order.token}")


async def test_a_template_that_is_not_approved_sends_nothing_and_says_why(session, cfg, rec):
    order = await to_link(session, cfg)
    order.nudges_sent = {c.LINK_SENT: 1}
    await _quiet_since(order, NOON - timedelta(hours=24, minutes=30))
    rec.clear()
    await nudges.run(session, at=NOON)
    assert rec.to_customer() == []
    details = [e.detail for e in await orders.timeline(session, order) if e.kind == "not_sent"]
    assert any("dst_rnr_2 is not on this WhatsApp number" in d for d in details)


async def test_the_later_check_in_after_24_hours_goes_as_its_template(
        session, cfg, rec, templates_on_the_number):
    approve(templates_on_the_number, "dst_rnr_1", RNR_1)
    order = await to_link(session, cfg)
    order.followup_at = NOON - timedelta(minutes=5)
    await _quiet_since(order, NOON - timedelta(days=3))
    rec.clear()
    assert await nudges.run(session, at=NOON) == 1
    assert rec.last() == ("template", "dst_rnr_1", ("Priya",))
    # Their reply brings back "Shall we plan your event?"; nobody has to call.
    assert order.step == c.PROCEED and not order.needs_executive


async def test_with_no_usable_template_the_later_check_in_goes_to_an_executive(
        session, cfg, rec):
    order = await to_link(session, cfg)
    order.followup_at = NOON - timedelta(minutes=5)
    await _quiet_since(order, NOON - timedelta(days=3))
    rec.clear()
    await nudges.run(session, at=NOON)
    assert rec.to_customer() == [] and order.needs_executive


async def test_an_update_after_24_hours_goes_as_its_template(
        session, cfg, rec, client, dishes, kitchen, templates_on_the_number):
    approve(templates_on_the_number, "dst_order_out_for_delivery", "Your order #{{1}} is on its way!")
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    order.last_inbound_at = orders.now() - timedelta(days=2)
    # Preparing has no template unless one is chosen: nothing goes then.
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "preparing"})
    assert rec.to_customer() == [] and order.fulfilment == "preparing"
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "dispatched"})
    assert rec.last() == ("template", "dst_order_out_for_delivery", (order.number,))


async def test_inside_24_hours_the_bots_own_messages_go_as_before(
        session, cfg, rec, client, dishes, kitchen, templates_on_the_number):
    approve(templates_on_the_number, "dst_order_out_for_delivery", "Your order #{{1}} is on its way!")
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "dispatched"})
    kind, body, _ = rec.last()
    assert kind == "text" and "on the way" in body


async def test_the_nudges_tab_saves_hours_templates_and_the_hand_over(
        session, cfg, client, templates_on_the_number):
    approve(templates_on_the_number, "dst_rnr_1", RNR_1)
    page = client.get(f"{PAGE}?tab=nudges").text
    assert "Later check-in" in page and "dst_quotation_party" in page
    assert "Approved" in page and "Not on this number" in page
    form = {"nudges_on": "1", "timezone": "Asia/Kolkata", "send_from_hour": "9",
            "send_until_hour": "21", "nudge_details": "2, 20", "escalate_details": "30",
            "template_details_1": "dst_rnr_final", "template_details_2": "",
            "template_payment_1": "", "template_payment_2": "smo_payment_retry",
            "later_template": "", "update_packed": ""}
    assert client.post(f"{PAGE}/nudges", data=form).status_code == 303
    saved = await config.load(session, fresh=True)
    assert saved.nudge_hours["details"] == [2, 20] and saved.escalate_hours["details"] == 30
    assert saved.nudge_templates["details"] == ["dst_rnr_final"]
    assert saved.template_for("details", 2) == "dst_rnr_final"        # the first repeats
    assert saved.nudge_templates["payment"] == [] and saved.template_for("payment", 1) == ""
    assert saved.nudge_templates["quote"] == ["dst_quotation_party", "dst_quotation_followup"]
    assert saved.later_template == "" and saved.update_templates["packed"] == ""
    assert saved.update_templates["delivered"] == "dst_order_delivered"      # kept
    assert saved.mode == "test" and saved.test_numbers == cfg.test_numbers  # Settings untouched

    # A template that is not for that stage is refused, and nothing changes.
    client.post(f"{PAGE}/nudges", data={**form, "template_details_1": "smo_payment_retry"})
    assert (await config.load(session, fresh=True)).nudge_templates["details"] == ["dst_rnr_final"]


async def test_only_a_template_whose_approved_text_has_the_known_values_is_used(monkeypatch):
    def row(name, text, status="APPROVED"):
        return {"name": name, "status": status, "category": "MARKETING",
                "statusUpdatedAt": "2026-10-01T00:00:00Z",
                "components": [{"type": "BODY", "text": text}]}

    rows = [row("dst_rnr_1", RNR_1),
            row("smo_payment_retry", "Hi {{1}}, please pay soon."),        # lost its link
            row("dst_order_delivered", "Your order #{{1}} has been delivered.", "PENDING"),
            row("someone_elses", "Hello {{1}}")]

    async def listed(*, channel_id=None):
        return rows

    async def clock():
        return datetime(2026, 12, 3, tzinfo=timezone.utc)

    monkeypatch.setattr(template_admin, "list_templates", listed)
    monkeypatch.setattr(template_status, "gallabox_now", clock)
    monkeypatch.setattr(wa_templates, "live", real_live)
    wa_templates.clear_cache()
    found = await wa_templates.live(fresh=True)
    assert found["dst_rnr_1"]["usable"]
    assert not found["smo_payment_retry"]["usable"]
    assert "values" in found["smo_payment_retry"]["problem"]
    assert "not approved" in found["dst_order_delivered"]["problem"]
    assert "someone_elses" not in found
    assert (await wa_templates.ready("dst_rnr_1")) == (RNR_1, "")
    assert (await wa_templates.ready("smo_payment_retry"))[1]
    assert "not on this WhatsApp number" in (await wa_templates.ready("dst_rnr_2"))[1]
    wa_templates.clear_cache()
