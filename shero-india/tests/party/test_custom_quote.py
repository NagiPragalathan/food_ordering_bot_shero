"""The customised quote, as in the client's flow image: the party page's four
questions (suggested or custom items, items and quantities, dietary and cuisine
preference with special requests, Submit Quote Request), and the team's quote
on WhatsApp with Accept Quote / Request Changes / Talk to Support (17B)."""

from __future__ import annotations

from datetime import timedelta

from app.party import orders, rules
from app.party import content as c
from tests.party.conftest import say, to_link
from tests.party.test_admin import PAGE
from tests.party.test_editing import _details, _post
from tests.party.test_food_sessions import _one, _sessions
from tests.party.test_web import _location, _planned

QUOTE = {"customisation": True, "custom": {
    "items": [{"name": "Masala Dosa", "quantity": 50}, {"name": "Veg Biryani", "quantity": "30"}],
    "note": "No onion, less spicy", "diet": ["jain", "veg", "halal?"],
    "cuisines": ["South Indian", " south indian ", "Indo-Chinese"], "source": "suggested"}}


async def _quote_request(session, cfg, client):
    """A custom-only order sent from the page for a quote."""
    order = await to_link(session, cfg)
    assert _sessions(client, order, [_one(cfg)])["ok"]
    assert _location(client, order)["ok"]
    seen = client.post(f"/dst/party/{order.token}/analyse", json=QUOTE).json()
    assert seen["ok"] and seen["kind"] == rules.BULK
    sent = client.post(f"/dst/party/{order.token}/confirm", json=QUOTE).json()
    assert sent["ok"] and order.stage == c.BULK_REVIEW
    return order


async def _quoted(session, cfg, client, rec):
    """A planned order the team has quoted."""
    order = await _planned(session, cfg, client, guests=150)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/quote", data={"food": "8,000", "delivery": "500"})
    assert rec.last()[0] == "buttons"
    return order


# --- the party page -----------------------------------------------------------------------
async def test_the_page_asks_the_images_customised_quote_questions(session, cfg, rec, client):
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/{order.token}").text
    assert "Need a Customised Quote?" in page and "data-ask-quote" in page
    # At the front: the event step's first question, not in the menu.
    assert "How would you like to order?" in page and 'data-order-mode="quote"' in page
    assert page.index("How would you like to order?") < page.index("What&#39;s the occasion?") \
        if "What&#39;s the occasion?" in page else page.index("What's the occasion?")
    assert 'id="ask-custom"' not in page
    # India: quantity-based, not tray-based (the owner's flow image, 19 Dec).
    assert "the size and how many" in page and "the tray size and how many" not in page
    assert "Tray size" not in page and 'var SIZE_WORD = "size"' in page
    # Only the trays (Small, Medium, Large), not the packs of pieces (Anand, 18 Dec);
    # on India's menu the trays are its 1000/2000/3000 ml containers.
    assert "/tray/i.test(label)" in page and "'Not sure'" not in page
    assert "VOLUME.test(label)" in page and "volume(a) - volume(b)" in page
    assert "data-custom-quote" in page and "What would you like for your event?" in page
    assert "Select from suggested items" in page and "Enter custom items" in page
    assert "Add items &amp; quantities" in page and "+ Add another item" in page
    assert "Additional details" in page and "Dietary preference" in page
    assert "'jain', 'Jain'" in page and "Cuisine preference" in page
    assert "Special requests" in page and "Submit Quote Request" in page
    assert "We&#39;ve received your quote request" in page \
        or "We've received your quote request" in page


async def test_the_quote_request_keeps_every_answer_for_the_team(session, cfg, rec, client):
    order = await _quote_request(session, cfg, client)
    assert order.custom_request == {
        "items": [{"name": "Masala Dosa", "quantity": 50}, {"name": "Veg Biryani", "quantity": 30}],
        "note": "No onion, less spicy", "diet": ["veg", "jain"],          # unknown ones dropped
        "cuisines": ["South Indian", "Indo-Chinese"], "source": "suggested"}
    assert orders.custom_line(order) == ("Masala Dosa x 50, Veg Biryani x 30; Diet: Veg, Jain; "
                                         "Cuisines: South Indian, Indo-Chinese; No onion, less spicy")

    page = client.get(f"{PAGE}?order={order.number}").text
    assert "Customised quote: what they asked for" in page
    assert "Dietary preference:</span> Veg, Jain" in page
    assert "Cuisine preference:</span> South Indian, Indo-Chinese" in page
    assert "Special requests:</span> No onion, less spicy" in page
    assert "Picked from suggested items" in page


async def test_preferences_alone_are_not_a_request(session, cfg, rec, client):
    order = await to_link(session, cfg)
    assert _sessions(client, order, [_one(cfg)])["ok"]
    assert _location(client, order)["ok"]
    seen = client.post(f"/dst/party/{order.token}/analyse", json={"customisation": True, "custom": {
        "items": [], "note": "", "diet": ["veg"], "cuisines": ["South Indian"]}}).json()
    assert not seen["ok"] and "items and quantities" in seen["error"]


async def test_the_team_editing_the_items_keeps_the_customers_preferences(
        session, cfg, rec, client, dishes, kitchen):
    order = await _quote_request(session, cfg, client)
    order.customer_name = "Priya"
    form = _details(order, customisation="1", custom_items="Masala Dosa x 60\nVeg Biryani x 30",
                    custom_note="No onion, less spicy")
    said = _post(client, order, "details", form)
    assert "custom menu: Masala Dosa x 60" in said
    assert order.custom_request["diet"] == ["veg", "jain"]
    assert order.custom_request["cuisines"] == ["South Indian", "Indo-Chinese"]
    # Saved again as it is: nothing changed, the preferences included.
    assert _post(client, order, "details", form) == "Nothing changed."


# --- the quote on WhatsApp (17B) ---------------------------------------------------------
async def test_accept_quote_sends_the_payment_link(session, cfg, rec, client, dishes, kitchen):
    order = await _quoted(session, cfg, client, rec)
    kind, body, choices = rec.last()
    assert choices == [("party:quote_ok", "Accept Quote"), ("party:quote_change", "Request Changes"),
                       ("party:team", "Talk to Support")]
    assert "*Total Amount: ₹8,900*" in body

    assert await say(session, cfg, button="party:quote_ok", title="Accept Quote") == "quote accepted"
    kind, body, (url, label) = rec.last()
    assert kind == "link" and label == "Pay Securely" and url.endswith(f"/party/pay/{order.token}")
    assert "Accepted the quote (₹8,900)" in "\n".join(
        row.detail for row in await orders.timeline(session, order))
    # Typed instead of tapped works too.
    assert await say(session, cfg, "Accept") == "quote accepted"


async def test_request_changes_hands_the_chat_to_the_team_until_a_new_quote(
        session, cfg, rec, client, dishes, kitchen):
    order = await _quoted(session, cfg, client, rec)
    assert await say(session, cfg, button="party:quote_change", title="Request Changes") \
        == "quote changes"
    assert "type what you'd like to change" in rec.last()[1]
    assert order.with_team and order.needs_executive
    timeline = "\n".join(row.detail for row in await orders.timeline(session, order))
    assert "Asked for changes to the quote" in timeline
    # What they type is for the team: the bot stays quiet, the timeline keeps it.
    rec.clear()
    assert await say(session, cfg, "Make it 120 guests and add 20 gulab jamun") == "with team"
    assert rec.to_customer() == []
    assert "120 guests" in "\n".join(row.detail for row in await orders.timeline(session, order))

    # The team's new quote: the buttons again, and the bot answers again.
    client.post(f"{PAGE}/order/{order.number}/quote", data={"food": "9,000", "delivery": "500"})
    assert rec.last()[0] == "buttons" and not order.with_team


async def test_talk_to_support_hands_the_chat_over(session, cfg, rec, client, dishes, kitchen):
    order = await _quoted(session, cfg, client, rec)
    assert await say(session, cfg, button="party:team", title="Talk to Support") == "to team"
    assert order.with_team and "An executive will reply here shortly" in rec.last()[1]


async def test_accepting_after_the_link_lapsed_goes_to_the_team(
        session, cfg, rec, client, dishes, kitchen):
    order = await _quoted(session, cfg, client, rec)
    order.payment_link_expires_at = orders.now() - timedelta(minutes=1)
    assert await say(session, cfg, button="party:quote_ok", title="Accept Quote") == "to team"
    assert order.with_team


async def test_a_standard_order_typing_accept_gets_its_link_again(
        session, cfg, rec, client, dishes, kitchen):
    order = await _planned(session, cfg, client)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    assert order.step == c.PAY and order.quoted_at is None
    assert await say(session, cfg, "accept") == "pay link again"


async def test_outside_whatsapps_24_hours_no_buttons_are_sent(
        session, cfg, rec, client, dishes, kitchen):
    """WhatsApp allows only an approved template then (sending.pay_request):
    the quote's buttons go out only inside the 24 hours."""
    order = await _planned(session, cfg, client, guests=150)
    client.post(f"/dst/party/{order.token}/confirm", json={})
    order.last_inbound_at = orders.now() - timedelta(hours=30)
    rec.clear()
    client.post(f"{PAGE}/order/{order.number}/quote", data={"food": "8,000", "delivery": "500"})
    assert "buttons" not in [kind for kind, *_ in rec.to_customer()]


# --- at the front, tray sizes, and a meal for each item ---------------------------------------
async def test_the_first_step_chooses_menu_or_quote(session, cfg, rec, client):
    from tests.party.test_food_sessions import _day
    order = await to_link(session, cfg)
    sent = {"type": "Birthday", "food": "veg", "sessions": [_one(cfg)]}
    assert client.post(f"/dst/party/{order.token}/event", json={**sent, "quote": True}).json()["ok"]
    assert order.customisation is True
    page = client.get(f"/dst/party/{order.token}").text
    assert '"customisation": true' in page
    assert client.post(f"/dst/party/{order.token}/event", json={**sent, "quote": False}).json()["ok"]
    assert order.customisation is False
    timeline = "\n".join(row.detail for row in await orders.timeline(session, order))
    assert "Chose: a customised quote" in timeline and "Chose: order from the menu" in timeline
    # An older page that does not send the choice leaves it alone.
    order.customisation = True
    assert client.post(f"/dst/party/{order.token}/event", json=sent).json()["ok"]
    assert order.customisation is True


async def test_quote_items_have_a_tray_size_and_their_meal(session, cfg, rec, client, dishes,
                                                           kitchen):
    from tests.party.test_dishes_per_meal import _keys, _planned as _three_meals
    order = await _three_meals(session, cfg, client)
    breakfast, lunch, dinner = _keys(order)
    quote = {"customisation": True, "custom": {"items": [
        {"name": "Idli", "quantity": 5, "size": "  10   pcs ", "session": breakfast},
        {"name": "Masala Dosa", "quantity": 50, "size": "Large Tray", "session": "2026-01-01|Gone"},
        {"name": "Veg Biryani", "quantity": 3, "size": "Medium Tray", "session": dinner}],
        "note": "", "diet": ["veg"], "cuisines": [], "source": "custom"}}
    assert client.post(f"/dst/party/{order.token}/analyse", json=quote).json()["ok"]
    items = order.custom_request["items"]
    assert items == [
        {"name": "Idli", "quantity": 5, "size": "10 pcs", "session": breakfast},
        {"name": "Masala Dosa", "quantity": 50, "size": "Large Tray", "session": breakfast},
        {"name": "Veg Biryani", "quantity": 3, "size": "Medium Tray", "session": dinner}]
    line = orders.custom_line(order)
    assert line.startswith(f"{orders.meal_short(breakfast)}: Idli (10 pcs) x 5, "
                           "Masala Dosa (Large Tray) x 50; ")
    assert f"{orders.meal_short(dinner)}: Veg Biryani (Medium Tray) x 3" in line
    assert orders.meal_short(dinner).startswith("Dinner, ")

    page = client.get(f"{PAGE}?order={order.number}").text
    assert "(Large Tray)" in page and f"· {orders.meal_short(dinner)}" in page

    # The team edits the items as text: sizes and meals stay with their names.
    from tests.party.test_editing import _details, _post
    form = _details(order, customisation="1",
                    custom_items="Idli x 6\nMasala Dosa x 50\nVeg Biryani x 3\nVada x 20",
                    custom_note="")
    said = _post(client, order, "details", form)
    assert "Idli (10 pcs) x 6" in said and "Vada x 20" in said
    kept = {i["name"]: (i.get("size"), i.get("session")) for i in order.custom_request["items"]}
    assert kept["Veg Biryani"] == ("Medium Tray", dinner) and kept["Vada"] == (None, breakfast)


async def test_one_meal_quote_items_have_no_meal(session, cfg, rec, client):
    order = await to_link(session, cfg)
    assert _sessions(client, order, [_one(cfg)])["ok"]
    assert _location(client, order)["ok"]
    quote = {"customisation": True, "custom": {"items": [
        {"name": "Idli", "quantity": 5, "size": "10 pcs", "session": "2026-01-01|Lunch"}],
        "note": ""}}
    assert client.post(f"/dst/party/{order.token}/analyse", json=quote).json()["ok"]
    assert order.custom_request["items"] == [{"name": "Idli", "quantity": 5, "size": "10 pcs"}]
    assert orders.custom_line(order) == "Idli (10 pcs) x 5"
