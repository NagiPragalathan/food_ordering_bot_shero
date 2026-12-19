"""The Party orders admin page: the list, one order and what the team can do
with it (take it, quote, updates, mark paid, close), the settings (the email
question's switch, the bulk rules) and the bot's wording."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

import pytest

from app.party import config, orders, payments
from app.party import content as c
from tests.party.conftest import NUMBER, say, to_link
from tests.party.test_web import _planned

PAGE = "/dst/admin/party"


def _settings_form(cfg, **changes) -> dict:
    form = {
        "mode": cfg.mode, "test_numbers": "\n".join(cfg.test_numbers),
        "keywords": "\n".join(cfg.keywords), "event_types": "\n".join(cfg.event_types),
        "cuisines": "", "min_lead_days": "2", "max_days_ahead": "365",
        "max_item_quantity": "5000", "bulk_item_quantity": "100", "bulk_total_quantity": "300",
        "bulk_guest_count": "100", "bulk_cart_value": "25000", "delivery_charge": "0",
        "free_delivery_above": "0", "payment_link_hours": "24", "team_numbers": "",
        "timezone": "Asia/Kolkata", "send_from_hour": "9", "send_until_hour": "21",
        "test_payments": "1", "ask_proceed": "1", "bulk_on_customisation": "1", "nudges_on": "1",
        "nudge_details": "1, 24", "escalate_details": "26",
    }
    form.update(changes)
    return {k: v for k, v in form.items() if v is not None}


@pytest.mark.parametrize("tab", ["dashboard", "menu", "orders", "offers", "loyalty", "nudges",
                                 "kitchens", "payouts", "customers", "messages", "settings"])
def test_every_tab_opens(client, tab):
    page = client.get(f"{PAGE}?tab={tab}")
    assert page.status_code == 200, page.text[:400]
    # Each is an item of Party Orders' own sidebar (the owner's ask, 16 Dec 2026), picked.
    assert "Party Orders India" in page.text and "data-side-nav" in page.text
    link = "/admin/party" + (f"?tab={tab}" if tab != "dashboard" else "")
    assert re.search(r'href="[^"]*' + re.escape(link) + r'" aria-current="page"', page.text)
    assert "Party Orders is <b>off</b>" in page.text or tab == "settings"


def test_party_orders_is_in_the_dashboards_menu(client):
    page = client.get(PAGE).text
    assert 'href="http://testserver/dst/admin/party"' in page


async def test_the_email_question_is_switched_on_and_off_on_the_settings_tab(
        session, cfg, rec, client):
    page = client.get(f"{PAGE}?tab=settings").text
    assert "Ask for their email" in page and 'name="ask_email" value="1" checked' not in page

    saved = client.post(f"{PAGE}/settings", data=_settings_form(cfg, ask_email="1"))
    assert saved.status_code == 303
    assert (await config.load(session, fresh=True)).ask_email is True
    assert 'name="ask_email" value="1" checked' in client.get(f"{PAGE}?tab=settings").text
    await say(session, await config.load(session), "party order")
    await say(session, await config.load(session), button="party:start")
    await say(session, await config.load(session), "Priya")
    assert await say(session, await config.load(session), button="party:yes") == "asked email"

    client.post(f"{PAGE}/settings", data=_settings_form(cfg))          # the box unticked
    assert (await config.load(session, fresh=True)).ask_email is False


async def test_the_settings_keep_the_bulk_rules_and_refuse_a_bad_number(session, cfg, client):
    client.post(f"{PAGE}/settings", data=_settings_form(
        cfg, bulk_guest_count="60", bulk_cart_value="₹15,000", nudge_details="2, 20",
        escalate_details="30", mode="live"))
    saved = await config.load(session, fresh=True)
    assert saved.bulk_guest_count == 60 and saved.bulk_cart_value == Decimal("15000")
    # The follow-ups are the Nudges tab's now: a Settings save leaves them be.
    assert saved.nudge_hours["details"] == [1, 24] and saved.escalate_hours["details"] == 26
    assert saved.mode == "live" and saved.nudge_hours["cart"] == [3, 24]      # untouched

    client.post(f"{PAGE}/settings", data=_settings_form(cfg, test_numbers="12345"))
    assert (await config.load(session, fresh=True)).mode == "live"            # nothing changed


async def test_the_bots_wording_can_be_changed_and_reset(session, cfg, rec, client):
    client.post(f"{PAGE}/messages", data={"text_welcome": "Vanakkam! Plan your party with us."})
    assert (await config.load(session, fresh=True)).texts == {
        "welcome": "Vanakkam! Plan your party with us."}
    await say(session, await config.load(session), "party order")
    assert rec.last()[1] == "Vanakkam! Plan your party with us."
    client.post(f"{PAGE}/messages", data={"text_welcome": ""})
    assert (await config.load(session, fresh=True)).texts == {}


async def test_the_list_shows_each_order_with_its_stage_and_tags(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client, guests=150)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    page = client.get(f"{PAGE}?tab=orders").text
    assert order.number in page and "Priya" in page and "Bulk review" in page
    assert "150 guests" in page and "Executive" in page
    assert order.number in client.get(f"{PAGE}?tab=orders&view=executive").text
    assert order.number not in client.get(f"{PAGE}?tab=orders&view=paid").text
    assert order.number in client.get(f"{PAGE}?tab=orders&q=priya").text
    assert order.number in client.get(f"{PAGE}?tab=orders&view={c.BULK_REVIEW}").text


async def test_the_list_and_csv_filter_by_event_date(session, cfg, rec, client):
    order = await to_link(session, cfg)
    order.event_date = date(2027, 1, 15)
    await session.flush()
    for query in ("from=2027-01-15&to=2027-01-15", "from=2027-01-10", "to=2027-01-20",
                  "from=2027-01-20&to=2027-01-10",       # reversed: swapped, still matches
                  "from=not-a-date"):                     # ignored, not an error
        page = client.get(f"{PAGE}?tab=orders&{query}")
        assert page.status_code == 200 and order.number in page.text, query
    for query in ("from=2027-01-16", "to=2027-01-14", "from=2027-02-01&to=2027-02-28"):
        assert order.number not in client.get(f"{PAGE}?tab=orders&{query}").text, query

    page = client.get(f"{PAGE}?tab=orders&view=all&from=2027-01-01&to=2027-01-31").text
    assert 'value="2027-01-01"' in page and 'value="2027-01-31"' in page
    assert "from=2027-01-01" in page and "data-party-day-shortcuts" in page   # kept on links
    assert ">Today<" in page and ">Tomorrow<" in page

    assert order.number in client.get(f"{PAGE}/export.csv?from=2027-01-15").text
    assert order.number not in client.get(f"{PAGE}/export.csv?to=2027-01-14").text


async def test_the_list_and_csv_can_filter_by_paid_date(session, cfg, rec, client):
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    order = await to_link(session, cfg)
    order.event_date = date(2027, 1, 15)                    # next month's party...
    order.paid_at = datetime.now(timezone.utc)              # ...paid today
    await session.flush()
    today = datetime.now(ZoneInfo(cfg.timezone)).date()
    day = f"from={today}&to={today}"
    assert order.number not in client.get(f"{PAGE}?tab=orders&{day}").text            # event date: not today
    paid = client.get(f"{PAGE}?tab=orders&{day}&by=paid").text
    assert order.number in paid
    # The Paid date choice is on, and the links and CSV keep it.
    assert re.search(r'name="by" value="paid"[^>]*checked', paid)
    assert "Paid day:" in paid and ">Tomorrow<" not in paid
    assert "by=paid" in paid.split("data-party-stages", 1)[0]
    assert order.number in client.get(f"{PAGE}/export.csv?{day}&by=paid").text
    yesterday = today - timedelta(days=1)
    assert order.number not in client.get(
        f"{PAGE}?tab=orders&from={yesterday}&to={yesterday}&by=paid").text
    # Event date is the default and keeps the URL clean.
    plain = client.get(f"{PAGE}?tab=orders").text
    assert re.search(r'name="by" value="event"[^>]*checked', plain) and "by=event" not in plain


def _card(page: str, label: str) -> str:
    found = re.search(re.escape(label) + r"</div>.*?tabular-nums[^>]*>\s*([^<]*?)\s*</div>",
                      page, re.S)
    assert found, label
    return found.group(1)


async def test_the_cards_follow_the_dates_and_leave_test_payments_out(session, cfg, rec, client):
    from datetime import datetime, timezone

    from app.party import rules

    order = await to_link(session, cfg)
    order.event_date = date(2031, 3, 7)
    await session.flush()
    inside, outside = "from=2031-03-07&to=2031-03-07", "from=2031-04-01&to=2031-04-30"
    assert _card(client.get(f"{PAGE}?{inside}").text, "Open leads") == "1"
    assert _card(client.get(f"{PAGE}?{outside}").text, "Open leads") == "0"

    # A test payment is neither a confirmed order nor revenue.
    order.paid_at, order.amount_paid, order.test_payment = (
        datetime.now(timezone.utc), Decimal("500"), True)
    await session.flush()
    page = client.get(f"{PAGE}?{inside}").text
    assert _card(page, "Confirmed orders") == "0" and _card(page, "Revenue") == rules.show(0)

    order.test_payment = False
    await session.flush()
    page = client.get(f"{PAGE}?{inside}").text
    assert _card(page, "Confirmed orders") == "1" and _card(page, "Revenue") == rules.show(500)
    page = client.get(f"{PAGE}?{outside}").text
    assert _card(page, "Confirmed orders") == "0" and _card(page, "Revenue") == rules.show(0)


async def test_settings_refuse_an_unknown_cuisine_and_a_keyword_that_takes_food_orders(
        session, cfg, client, dishes):
    for change in ({"cuisines": "Chetinad"},                 # misspelt: an empty party menu
                   {"keywords": "hi"},                        # every greeting would start one
                   {"keywords": "Hungry Now? Order Food"}):   # the food bot's own
        client.post(f"{PAGE}/settings", data=_settings_form(cfg, mode="live", **change))
        assert (await config.load(session, fresh=True)).mode != "live", change
    client.post(f"{PAGE}/settings", data=_settings_form(
        cfg, mode="live", cuisines="chettinad\nSweets", keywords="party order\ncatering"))
    saved = await config.load(session, fresh=True)
    assert saved.mode == "live" and saved.cuisines == ["chettinad", "Sweets"]
    assert saved.keywords == ["party order", "catering"]


async def test_two_presses_on_an_order_run_one_after_the_other(
        session, cfg, rec, client, monkeypatch):
    order = await to_link(session, cfg)
    asked = []
    real = orders.by_number

    async def by_number(session, number, **how):
        asked.append(how)
        return await real(session, number, **how)
    monkeypatch.setattr(orders, "by_number", by_number)
    client.post(f"{PAGE}/order/{order.number}/note", data={"note": "called"})
    assert asked == [{"lock": True}]
    assert 'data-book-once' in open("app/templates/admin/party.html", encoding="utf-8").read()


async def test_a_formula_typed_as_a_name_is_text_in_the_csv(session, cfg, rec, client):
    # A name that passes the name check but would run as a formula in a sheet.
    order = await to_link(session, cfg, name="=Asha Menon")
    sheet = client.get(f"{PAGE}/export.csv").text
    assert order.number in sheet and "'=Asha Menon" in sheet
    assert not re.search(r'(^|,)"?=Asha', sheet, re.M)


async def test_the_csv_follows_the_view_and_the_search(session, cfg, rec, client):
    order = await to_link(session, cfg)
    page = client.get(f"{PAGE}?view={order.stage}&q=priya").text
    assert re.search(rf"export.csv\?view={re.escape(order.stage)}[^\"]*q=priya", page)
    assert order.number in client.get(f"{PAGE}/export.csv?q={order.number}").text
    assert order.number not in client.get(f"{PAGE}/export.csv?q=nobody-by-this-name").text
    assert order.number not in client.get(f"{PAGE}/export.csv?view=paid").text


async def test_an_update_is_not_sent_twice_or_backwards(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "dispatched"})
    rec.clear()
    for status in ("dispatched", "preparing"):          # a double click, a mis-click
        client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": status})
        assert rec.to_customer() == [] and order.fulfilment == "dispatched", status
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "delivered"})
    assert order.fulfilment == "delivered"


async def test_an_indian_number_typed_without_its_code_gets_91(session, cfg):
    saved = await config.save(session, {**cfg.model_dump(), "team_numbers": "98765 43210, "
                                        "+91 98765 43210, 14155550123"}, "t")
    assert saved.team_numbers == ["919876543210", "14155550123"]


async def test_the_view_and_stage_chips_keep_the_search(session, cfg, rec, client):
    order = await to_link(session, cfg)
    page = client.get(f"{PAGE}?q=priya").text
    assert order.number in page
    assert re.search(r"view=paid&(amp;)?q=priya", page)
    assert re.search(rf"view={re.escape(order.stage)}&(amp;)?q=priya", page)


async def test_an_executive_takes_a_bulk_order_quotes_it_and_the_customer_pays(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client, guests=150)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    detail = client.get(f"{PAGE}?order={order.number}").text
    assert "Needs an executive" in detail and "150 guests (large event)" in detail
    assert "50" in detail and "Chicken Biryani" in detail and "data-party-quote" in detail
    assert c.BULK_REVIEW in detail and c.RT_BULK in detail             # the tags

    client.post(f"{PAGE}/order/{order.number}/assign", data={"name": "Meena"})
    assert order.executive_name == "Meena" and order.stage == c.EXECUTIVE

    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/quote",
                data={"food": "8,000", "delivery": "500", "note": "10% off for 150 guests"})
    kind, body, choices = rec.last()
    # The client's flow image, 17B: Accept Quote / Request Changes / Talk to Support.
    assert kind == "buttons" and [t for _, t in choices] == [
        "Accept Quote", "Request Changes", "Talk to Support"]
    assert "your quote is ready" in body and "₹8,900" in body and "10% off" in body
    assert (order.dish_total, order.delivery_fee, order.tax, order.total) == (
        Decimal("8000.00"), Decimal("500.00"), Decimal("400.00"), Decimal("8900.00"))
    assert order.stage == c.QUOTE_SENT and order.quoted_by == "Ops"
    assert not order.needs_executive and not order.with_team          # the bot answers again

    await say(session, cfg, button=c.B_QUOTE_OK.id, title="Accept Quote")
    kind, body, (url, label) = rec.last()
    assert kind == "link" and label == "Pay Securely" and url.endswith(f"/party/pay/{order.token}")
    assert "Proceed to payment for the approved quote" in body and "₹8,900" in body

    page = client.get(f"/dst/party/pay/{order.token}").text
    assert "Your quote" in page and "Pay ₹8,900 (test)" in page and "10% off" in page
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    assert order.is_paid and order.amount_paid == Decimal("8900.00")


async def test_kitchen_and_delivery_updates_reach_the_customer_then_feedback(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    refused = client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "preparing"})
    assert refused.status_code == 303 and order.fulfilment is None      # not paid yet
    client.post(f"/dst/party/pay/{order.token}/test-paid")

    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "allocated"})
    assert "assigned to Shero Anna Nagar" in rec.last()[1]
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "dispatched"})
    assert "on the way" in rec.last()[1]
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "delivered"})
    assert order.stage == c.DELIVERED and order.step == c.FEEDBACK
    kind, body, buttons = rec.last()
    assert "How was your party order" in body
    assert buttons[0] == (f"party:rate:great:{order.number}", "Great")

    await say(session, cfg, button=f"party:rate:great:{order.number}", title="Great")
    # The flow image, step 11: a review, then "shall we save it?", then Reorder.
    assert order.feedback_rating == "great" and order.step == c.REVIEW_TEXT
    assert rec.buttons() == ["Skip"] and "short review" in rec.last()[1]
    await say(session, cfg, "Lovely food, on time")
    assert order.feedback_text == "Lovely food, on time" and rec.buttons() == ["Yes, save it", "No, thanks"]
    await say(session, cfg, button="party:save:yes", title="Yes, save it")
    assert order.save_consent is True and order.closed_reason == "completed"
    assert rec.buttons() == ["Reorder", "Plan next event"]
    assert await orders.current(session, NUMBER) is None


async def test_poor_feedback_goes_to_an_executive(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "delivered"})
    await say(session, cfg, button=f"party:rate:poor:{order.number}", title="Poor")
    assert order.feedback_rating == "poor" and order.needs_executive
    assert "Poor feedback" in order.executive_reason and "sorry" in rec.last()[1]


async def test_an_order_paid_outside_the_bot_is_marked_paid_only_when_confirmed(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client, guests=150)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"{PAGE}/order/{order.number}/paid", data={})
    assert not order.is_paid                                            # the box was not ticked
    client.post(f"{PAGE}/order/{order.number}/paid", data={"sure": "1"})
    assert order.is_paid and order.stage == c.CONFIRMED
    assert "Payment received" in rec.last()[1]


async def test_the_page_says_so_when_an_update_could_not_reach_the_customer(
        session, cfg, rec, client, dishes, kitchen):
    """Paid days before the event: by then WhatsApp's 24 hours are over, and
    "Preparing" has no template. The page must not claim the customer was told."""
    from datetime import datetime, timedelta, timezone

    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    client.post(f"/dst/party/pay/{order.token}/test-paid")
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "allocated"})
    assert "the customer was told" in client.get(f"{PAGE}?order={order.number}").text

    order.last_inbound_at = datetime.now(timezone.utc) - timedelta(days=3)
    await session.flush()
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/fulfil", data={"status": "preparing"})
    page = client.get(f"{PAGE}?order={order.number}").text
    assert order.fulfilment == "preparing" and rec.to_customer() == []
    assert "NOT told" in page and "the customer was told." not in page


async def test_marking_paid_by_hand_closes_the_pay_link(
        session, cfg, rec, client, dishes, kitchen, monkeypatch):
    """Paid by bank transfer while Pay Now is still open: the link is closed,
    so the same order cannot be paid a second time online."""
    from app.party import payments as party_payments

    closed = []

    async def expire(link_id):
        closed.append(link_id)

    monkeypatch.setattr(party_payments.razorpay, "expire_session", expire)
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    order.payment_link_id, order.checkout_url = "plink_test_000", "https://rzp.example/l/000"
    await session.flush()
    client.post(f"{PAGE}/order/{order.number}/paid", data={"sure": "1"})
    assert order.is_paid and closed == ["plink_test_000"]
    assert order.payment_link_id is None and order.checkout_url is None


async def test_sending_the_link_again_keeps_a_quoted_order_at_its_pay_step(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert order.step == c.PAY
    client.post(f"{PAGE}/order/{order.number}/link")
    assert order.step == c.PAY
    assert await say(session, cfg, "ok") == "pay link again"


async def test_sending_hours_that_can_never_be_true_are_refused(session, cfg):
    for start, end in ((9, 9), (21, 9)):
        with pytest.raises(config.PartyConfigError, match="Sending hours"):
            await config.save(session, {**cfg.model_dump(), "send_from_hour": start,
                                        "send_until_hour": end}, "t")
    saved = await config.save(session, {**cfg.model_dump(), "send_from_hour": 8,
                                        "send_until_hour": 22}, "t")
    assert (saved.send_from_hour, saved.send_until_hour) == (8, 22)


async def test_handing_back_lets_the_bot_answer_again(session, cfg, rec, client):
    order = await to_link(session, cfg)
    await say(session, cfg, "help")
    assert order.with_team
    client.post(f"{PAGE}/order/{order.number}/handback")
    assert not order.with_team and not order.needs_executive
    assert await say(session, cfg, "ok") == "link sent"


async def test_closing_an_order_can_tell_the_customer(session, cfg, rec, client):
    order = await to_link(session, cfg)
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/close", data={"reason": "duplicate", "tell": "1"})
    assert order.closed_at is not None and order.closed_reason == "duplicate"
    assert "has been closed" in rec.last()[1]
    assert order.number in client.get(f"{PAGE}?view=closed").text
    assert '"view": "closed"' in client.get(f"/dst/party/{order.token}").text


async def test_a_note_and_the_link_again(session, cfg, rec, client):
    order = await to_link(session, cfg)
    client.post(f"{PAGE}/order/{order.number}/note", data={"note": "Prefers a call after 6"})
    assert "Prefers a call after 6" in client.get(f"{PAGE}?order={order.number}").text
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/link")
    assert rec.last()[0] == "link"


async def test_the_csv_carries_the_crm_fields(session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={"notes": "No onion"})
    rows = client.get(f"{PAGE}/export.csv").text.splitlines()
    assert rows[0].startswith("Party Order ID,Customer name,WhatsApp number")
    assert "Journey stage tag" in rows[0] and "Retargeting tag" in rows[0]
    line = rows[1]
    assert order.number in line and "Priya" in line and "Birthday" in line
    assert "50 x Chicken Biryani @ 180.00" in line and c.PAYMENT_PENDING in line
    assert "No onion" in line and "600001" in line and payments.LINK_SENT in line


def test_an_unknown_order_goes_back_to_the_list(client):
    assert client.get(f"{PAGE}?order=PO-000000-XXXXX").status_code == 303


def test_the_page_is_named_party_orders_india_with_its_whatsapp_number(client, india, monkeypatch):
    """The heading says what it is and which number it runs on."""
    monkeypatch.setattr(india, "whatsapp_business_number", "919360056005")
    page = client.get(PAGE).text
    assert "Party Orders India" in page
    number = page.split("data-party-number", 1)[1].split("</p>", 1)[0]
    assert "+91 93600 56005" in number and "https://wa.me/919360056005" in number


async def test_the_dashboard_names_party_orders_india_and_its_mode(client, session, cfg, india,
                                                                    monkeypatch):
    """The dashboard's banner: Party Orders India beside the number, with
    whether it is off, in test or live."""
    monkeypatch.setattr(india, "whatsapp_business_number", "919360056005")
    banner = client.get("/dst/admin/").text.split("data-channel", 1)[1].split("</div>", 1)[0]
    assert "+91 93600 56005" in banner
    pill = banner.split("data-party-pill", 1)[1]
    assert "Party Orders India" in pill and 'href="http://testserver/dst/admin/party"' in banner

    def mode() -> str:
        text = client.get("/dst/admin/").text.split("data-party-pill", 1)[1].split("</a>", 1)[0]
        return next(word for word in ("Test mode", "Live", "Off") if word in text)

    seen = [mode()]
    for wanted in ("test", "live", "off"):
        await config.save(session, {**cfg.model_dump(), "mode": wanted}, "test")
        seen.append(mode())
    assert seen[1:] == ["Test mode", "Live", "Off"]
