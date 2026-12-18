"""What the customer reads, checked against the flow image: the name step,
the pay button ("Pay ₹X Securely"), the payment words for a plan, a one-time
order and a later cycle, the one-time shop link, the "Choose Every Cycle"
reminder, and "1st, 2nd & 3rd week"."""

from __future__ import annotations

import pytest

from app.snacks import content as c
from app.snacks import cycles, rules, subs
from tests.snacks.conftest import BOX, NUMBER, say, to_shop

pytestmark = pytest.mark.asyncio


async def test_a_greeting_is_not_a_name(session, rec, cfg, kitchen):
    await say(session, cfg, "Sweet & Snacks")
    await say(session, cfg, button="sns:sub", title="Start Subscription")
    for not_a_name in ("hi", "Hello!", "ok", "what is this?", "123"):
        assert await say(session, cfg, not_a_name) == "name_reask", not_a_name
    assert await say(session, cfg, "priya raman") == "ask_pin"
    sub = await subs.current(session, NUMBER)
    assert sub.customer_name == "Priya Raman"
    assert rec.bodies()[-1].startswith("Thanks Priya!")


def test_the_pay_button_carries_the_amount():
    assert c.pay_label("₹1,287") == "Pay ₹1,287 Securely"
    assert c.pay_label("₹1,23,456") == c.PAY_LABEL          # over WhatsApp's 20 characters
    assert c.pay_label("") == c.PAY_LABEL


def test_weeks_read_as_a_list():
    assert rules.schedule_text([1, 2, 3], 5, "Evening 6 - 9 PM").startswith("1st, 2nd & 3rd week")
    assert rules.schedule_text([1, 3], 5, None) == "1st & 3rd week, Saturday"
    assert rules.schedule_text([2], 5, None) == "2nd week, Saturday"


async def _confirmed(session, cfg, client, plan="fortnightly", box_mode="saved_edit"):
    sub = await to_shop(session, cfg, plan=plan)
    sub.box_mode = box_mode
    base = f"/dst/snacks/{sub.token}"
    client.post(base + "/box", json={"items": BOX})
    when = {"plan": plan, "weeks": [1, 3]}
    done = client.post(base + "/schedule", json={**when, "time_slot": cfg.time_slots[0],
                                                 "address": "12, 3rd Street"}).json()
    assert done["ok"], done
    assert client.post(base + "/confirm", json={}).json()["ok"]
    return sub


async def test_the_plan_payment_words_and_button(session, rec, cfg, kitchen, client):
    await _confirmed(session, cfg, client)
    body, (url, label) = [(s[1], s[2]) for s in rec.sent if s[0] == "link"][-1]
    assert body.startswith("Your plan is ready") and label.startswith("Pay ₹")
    assert label.endswith(" Securely") and url.endswith("/snacks/pay/" + url.rsplit("/", 1)[-1])


async def test_a_one_time_order_reads_as_an_order(session, rec, cfg, kitchen, client):
    sub = await to_shop(session, cfg, plan="one")
    shop = [s for s in rec.sent if s[0] == "link"][-1][1]
    assert "Review your order" in shop and "delivery date" in shop
    rec.clear()
    base = f"/dst/snacks/{sub.token}"
    client.post(base + "/box", json={"items": BOX})
    day = rules.one_time_days(cfg, subs.today(cfg))[0].isoformat()
    assert client.post(base + "/schedule", json={"plan": "one", "deliver_on": day,
                                                 "time_slot": cfg.time_slots[0],
                                                 "address": "12, 3rd Street"}).json()["ok"]
    assert client.post(base + "/confirm", json={}).json()["ok"]
    body = [s for s in rec.sent if s[0] == "link"][-1][1]
    assert body.startswith("Your order is ready")
    # Paid: the pay page gives the order number WhatsApp gives (SNS-O-...).
    client.post(f"/dst/snacks/pay/{sub.token}/test-paid")
    await session.flush()
    page = client.get(f"/dst/snacks/pay/{sub.token}").text
    order = (await subs.deliveries(session, sub))[0].number
    assert 'data-snacks-pay="paid"' in page and order.startswith("SNS-O-") and order in page
    assert "Your order" in page and "Each delivery" not in page


async def test_a_later_cycle_asks_for_this_cycle(session, rec, cfg, kitchen, client):
    sub = await _confirmed(session, cfg, client)
    client.post(f"/dst/snacks/pay/{sub.token}/test-paid")
    await session.flush()
    await cycles._start_reviews(session, cfg, sub.next_review_on)
    await say(session, cfg, button="sns:keep", title="Keep Snack Box")
    await say(session, cfg, button="sns:confirm", title="Confirm & Continue")
    body, (_, label) = [(s[1], s[2]) for s in rec.sent if s[0] == "link"][-1]
    assert body.startswith("Your snack box is confirmed") and "Total for this cycle" in body
    assert label.startswith("Pay ₹") and label.endswith(" Securely")


async def test_choose_every_cycle_asks_to_choose(session, rec, cfg, kitchen, client):
    sub = await _confirmed(session, cfg, client, box_mode="choose")
    client.post(f"/dst/snacks/pay/{sub.token}/test-paid")
    await session.flush()
    rec.clear()
    await cycles._start_reviews(session, cfg, sub.next_review_on)
    assert rec.buttons() == ["Choose Snacks", "Same as Last Time", "Change Dates"]
    assert "Last time:\n• " in rec.bodies()[-1]
    # "Choose Snacks" opens the page on the box; "Same as Last Time" keeps it.
    assert await say(session, cfg, button="sns:edit", title="Choose Snacks") == "change_link"
    assert await say(session, cfg, button="sns:keep", title="Same as Last Time") == "cycle_review"
