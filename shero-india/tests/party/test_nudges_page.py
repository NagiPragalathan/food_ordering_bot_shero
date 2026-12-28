"""The Party Orders Nudges tab, laid out like the other bots' Nudges page:
the on / off bar with the send hours, the sections as pills, each part saved
on its own, a stage's On switch, and the Leads, Sent messages and Report read
from the orders' timelines."""

from __future__ import annotations

import html
from datetime import timedelta

from app.party import config, nudge_views, nudges, orders
from app.party import content as c
from tests.party.conftest import approve, to_link

PAGE = "/dst/admin/party"
RNR_1 = "Hi {{1}}, just checking in — are you still planning your order with us?"


def _between(page: str, marker: str, end: str = "</div>") -> str:
    return page.split(marker, 1)[1].split(end, 1)[0] if marker in page else ""


async def test_every_section_opens_with_the_bar_and_the_pills(session, cfg, client):
    for part, marker in (("", "Stage retargeting"), ("sequence", "Updates after payment"),
                         ("messages", "Check approval now"), ("leads", "data-party-nudge-flows"),
                         ("sent", "data-party-sent-summary"), ("report", "Nudges by stage")):
        response = client.get(f"{PAGE}?tab=nudges&part={part}")
        assert response.status_code == 200, part
        page = response.text
        assert marker in page, part
        assert "data-party-nudge-settings" in page and "data-party-nudge-sections" in page
        assert all(html.escape(label) in page for label in nudge_views.SECTIONS.values())
    # Party Orders is in Test mode: the bar says who gets them.
    assert "Sending to test numbers only" in client.get(f"{PAGE}?tab=nudges").text


async def test_the_bar_saves_only_the_switch_and_the_send_hours(session, cfg, client):
    before = await config.load(session, fresh=True)
    response = client.post(f"{PAGE}/nudges", data={
        "part": "settings", "shown": "sent", "timezone": "Asia/Kolkata",
        "send_from_hour": "8", "send_until_hour": "22"})
    assert response.status_code == 303 and "part=sent" in response.headers["location"]
    saved = await config.load(session, fresh=True)
    assert not saved.nudges_on and (saved.send_from_hour, saved.send_until_hour) == (8, 22)
    assert saved.nudge_hours == before.nudge_hours
    assert saved.nudge_templates == before.nudge_templates
    assert saved.later_template == before.later_template
    assert saved.mode == "test" and saved.test_numbers == cfg.test_numbers
    assert "Off: nothing is sent" in client.get(f"{PAGE}?tab=nudges").text


async def test_a_stage_switched_off_sends_no_reminders_but_still_hands_over(
        session, cfg, client, rec):
    form = {"part": "rules", "nudge_cart": "3, 24", "escalate_cart": "30",
            **{f"on_{key}": "1" for key in c.NUDGE_RULES if key != "cart"}}
    assert client.post(f"{PAGE}/nudges", data=form).status_code == 303
    saved = await config.load(session, fresh=True)
    assert saved.nudges_off == ["cart"] and saved.nudge_hours["cart"] == [3, 24]
    assert saved.reminds("details") and not saved.reminds("cart")
    # The Later check-in and the updates are another part: untouched.
    assert saved.later_template == cfg.later_template

    order = await to_link(session, saved)
    order.stage = c.CART
    quiet = orders.now() - timedelta(hours=5)
    order.last_activity_at = quiet
    todo = nudges.plan(order, saved)
    assert todo.reminder is None and todo.escalation == quiet + timedelta(hours=30)

    rules = client.get(f"{PAGE}?tab=nudges").text
    cart = _between(rules, 'data-stage="cart"', "</tbody>")
    assert 'name="on_cart" value="1" checked' not in cart and 'name="on_cart"' in cart
    assert 'name="on_details" value="1" checked' in rules

    # Switched on again.
    client.post(f"{PAGE}/nudges", data={**form, "on_cart": "1"})
    assert (await config.load(session, fresh=True)).nudges_off == []


async def test_sent_messages_and_the_report_read_the_timelines(session, cfg, client, rec):
    order = await to_link(session, cfg)
    order.stage = c.CART
    await orders.event(session, order, "nudge", "Reminder: the cart (template dst_rnr_1)",
                       data={"what": "nudge_cart_1", "how": "template",
                             "template": "dst_rnr_1"})
    await orders.event(session, order, "not_sent",
                       "nudge_cart_2: WhatsApp's 24-hour window is closed and dst_rnr_2 is "
                       "not on this WhatsApp number",
                       data={"what": "nudge_cart_2", "template": "dst_rnr_2"})
    # A reminder of the bot's own that WhatsApp refused: one row, not two.
    await orders.event(session, order, "send_failed", "nudge_cart_2: refused",
                       data={"what": "nudge_cart_2"})
    await orders.event(session, order, "nudge", "Help to finalise (failed)",
                       data={"what": "nudge_cart_2", "how": ""})
    # Not follow-ups: a quote, and a failed update after payment.
    await orders.event(session, order, "sent", "Your quote", data={"what": "quote"})
    await orders.event(session, order, "not_sent", "packed: no template",
                       data={"what": "packed"})
    await orders.event(session, order, "said", "Yes please")
    await orders.event(session, order, "team",
                       "For an executive: No response for 48 hours: cart abandoned",
                       data={"task": True})
    await session.flush()

    rows = await nudge_views.sent(session, [])
    assert [row.status for row in rows] == ["failed", "not_sent", "template"]
    assert {row.rule for row in rows} == {"cart"}
    assert rows[-1].what == "Cart abandoned · reminder 1" and rows[-1].template == "dst_rnr_1"
    assert nudge_views.summary(rows) == {"sent": 0, "template": 1, "not_sent": 1, "failed": 1,
                                         "total": 3, "orders": 1}

    page = client.get(f"{PAGE}?tab=nudges&part=sent").text
    assert "Sent as template" in page and "dst_rnr_1" in page and "Priya" in page
    assert "Test number" in page                      # the test number's order is marked
    only = client.get(f"{PAGE}?tab=nudges&part=sent&status=not_sent").text
    listed = _between(only, "data-party-sent-list", "</section>")
    assert "Not sent" in listed and "dst_rnr_1" not in listed

    report = await nudge_views.report(session, [])
    cart = next(row for row in report.rows if row.key == "cart")
    assert (cart.sent, cart.template, cart.not_sent, cart.failed) == (1, 1, 1, 1)
    assert (cart.reached, len(cart.replied), len(cart.paid), cart.handed) == (1, 1, 0, 1)
    assert report.total.sent == 1 and report.total.handed == 1
    page = client.get(f"{PAGE}?tab=nudges&part=report").text
    assert 'data-report-stage="cart"' in page and "(100%)" in page

    sent_csv = client.get(f"{PAGE}/nudges/sent.csv")
    assert sent_csv.status_code == 200 and order.number in sent_csv.text
    assert "Sent as template" in sent_csv.text and "quote" not in sent_csv.text.lower()
    report_csv = client.get(f"{PAGE}/nudges/report.csv").text
    assert "Cart abandoned" in report_csv and "All stages" in report_csv


async def test_leads_count_the_open_orders_by_stage(session, cfg, client, rec):
    order = await to_link(session, cfg)
    order.stage = c.CART
    order.nudges_sent = {c.CART: 1}
    order.nudged_at = orders.now()
    await session.flush()
    rows = await nudge_views.leads(session)
    assert [(o.number, key) for o, key in rows] == [(order.number, "cart")]
    page = client.get(f"{PAGE}?tab=nudges&part=leads").text
    assert f'data-lead="{order.number}"' in page and "Reminder 2 at" in page
    assert f'data-lead="{order.number}"' not in client.get(
        f"{PAGE}?tab=nudges&part=leads&flow=executive").text

    order.needs_executive = True
    await session.flush()
    assert [key for _, key in await nudge_views.leads(session)] == ["executive"]


async def test_templates_the_rules_use_that_are_not_usable_are_flagged(
        session, cfg, client, templates_on_the_number):
    approve(templates_on_the_number, "dst_rnr_1", RNR_1)
    templates_on_the_number["dst_order_delivered"] = {
        "status": "pending", "body": "Your order #{{1}} has been delivered.", "usable": False,
        "problem": "not approved on WhatsApp (pending)"}
    page = client.get(f"{PAGE}?tab=nudges").text
    banner = _between(page, "data-party-nudge-blocked")
    assert "dst_rnr_2" in banner and "dst_order_delivered" in banner
    assert "dst_rnr_1," not in banner and "dst_rnr_1." not in banner
    assert "1 waiting" in _between(page, "data-party-nudge-sections", "</nav>")

    messages = client.get(f"{PAGE}?tab=nudges&part=messages").text
    first = _between(messages, 'data-party-template="dst_rnr_1"', "</li>")
    assert "Approved" in first and "Used by: Not started (quiet after Party Order) · 1st, Event details pending · 1st" in first
    assert "Later check-in" in first
    assert "Waiting for approval" in _between(messages, 'data-party-template="dst_order_delivered"',
                                              "</li>")
    assert "Not on this number" in _between(messages, 'data-party-template="dst_rnr_2"', "</li>")
