"""The party page's first steps as the client's flow has them: Veg / Non-veg /
Both (and a menu that lists only that), one or several meal sessions with
their notice period, the fewest guests, the cuisines, the custom menu, and
Track Existing Order on WhatsApp. Also the team's side: the settings for all
of it and the order page's edit."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from app.party import config, orders, rules
from app.party import content as c
from app.party import menu as party_menu
from app.party import sessions as meal_sessions
from tests.party.conftest import say, to_link
from tests.party.test_admin import PAGE, _settings_form
from tests.party.test_editing import _dish
from tests.party.test_web import _cart, _day, _location


def _sessions(client, order, sessions, *, food="both", kind="Birthday"):
    return client.post(f"/dst/party/{order.token}/event", json={
        "type": kind, "food": food, "sessions": sessions}).json()


def _one(cfg, *, meal="Lunch", days=10, time="12:30", guests=40):
    return {"meal": meal, "date": _day(cfg, days), "time": time, "guests": guests}


# --- the sessions, checked --------------------------------------------------------------
async def test_sessions_are_checked_for_guests_notice_and_twins(session, cfg):
    cfg = await config.save(session, {**cfg.model_dump(), "notice_hours_day": 8,
                                      "notice_hours_night": 12}, "test@shero")
    now = datetime(2026, 12, 20, 9, 0, tzinfo=cfg.tz)
    day = date(2026, 12, 20)

    def check(*items):
        return meal_sessions.clean(cfg, list(items), now=now)

    made, problem = check({"meal": "Dinner", "date": "2026-12-21", "time": "19:30", "guests": 60},
                          {"meal": "Lunch", "date": "2026-12-21", "time": "12:30", "guests": 40})
    assert problem == "" and [s["meal"] for s in made] == ["Lunch", "Dinner"]   # in time order

    # Fewer guests than the fewest: the popup's own words.
    assert check({"meal": "Lunch", "date": "2026-12-21", "time": "12:30",
                  "guests": 9})[1] == cfg.min_guests_text()
    # Daytime: 8 hours' notice. 16:30 today is 7.5 hours away; 17:00 is 8.
    soon = check({"meal": "Snacks", "date": day.isoformat(), "time": "16:30", "guests": 20})[1]
    assert "too soon" in soon and "8 hours" in soon and "daytime" in soon
    assert check({"meal": "Snacks", "date": day.isoformat(), "time": "17:00",
                  "guests": 20})[1] == ""
    # Night (9 PM to 6 AM): 12 hours. 21:30 is 12.5 hours away; 05:00 tomorrow is 20.
    assert check({"meal": "Dinner", "date": day.isoformat(), "time": "21:30",
                  "guests": 20})[1] == ""
    late = check({"meal": "Dinner", "date": day.isoformat(), "time": "20:00", "guests": 20})[1]
    assert late == ""                                    # 20:00 is daytime: 11 hours is enough
    night = meal_sessions.clean(cfg, [{"meal": "Dinner", "date": day.isoformat(),
                                       "time": "22:00", "guests": 20}],
                                now=datetime(2026, 12, 20, 12, 0, tzinfo=cfg.tz))[1]
    assert "12 hours" in night and "9:00 PM" in night
    # Two sessions at the same time, and a session with no meal.
    twin = {"meal": "Lunch", "date": "2026-12-22", "time": "12:30", "guests": 20}
    assert "Two sessions" in check(twin, {**twin, "meal": "Dinner"})[1]
    assert "choose the meal" in check({**twin, "meal": ""})[1]
    assert "6 sessions" in check(*[{**twin, "time": f"1{i}:00"} for i in range(7)])[1]
    assert "notice for daytime" in meal_sessions.notice_text(cfg)


async def test_the_fewest_guests_and_its_message_are_the_teams(session, cfg):
    cfg = await config.save(session, {**cfg.model_dump(), "min_guests": 25,
                                      "min_guests_note": "Sorry, {min}+ only!"}, "test@shero")
    assert cfg.min_guests_text() == "Sorry, 25+ only!"
    cfg = await config.save(session, {**cfg.model_dump(), "min_guests_note": ""}, "test@shero")
    assert "25 guests or more" in cfg.min_guests_text()


# --- the page: Veg / Non-veg / Both and the sessions -------------------------------------
async def test_the_event_needs_veg_or_non_veg_and_keeps_every_session(session, cfg, rec, client):
    order = await to_link(session, cfg)
    url = f"/dst/party/{order.token}/event"
    said = client.post(url, json={"type": "Wedding", "sessions": [_one(cfg)]}).json()
    assert not said["ok"] and said["field"] == "food"

    few = _sessions(client, order, [_one(cfg, guests=6)])
    assert not few["ok"] and few["field"] == "guests" and few["error"] == cfg.min_guests_text()

    saved = _sessions(client, order, [_one(cfg, meal="Dinner", time="19:30", guests=80),
                                      _one(cfg, meal="Lunch", guests=50)], food="veg")
    assert saved["ok"] and [s["meal"] for s in saved["event"]["sessions"]] == ["Lunch", "Dinner"]
    assert order.food_preference == "veg" and order.guest_count == 80
    assert order.serving_time == "12:30" and order.event_date.isoformat() == _day(cfg, 10)
    line = saved["event"]["line"]
    assert "Lunch" in line and "Dinner" in line and "(80 guests)" in line and line.endswith("Veg")
    assert order.stage == c.LOCATION_PENDING


async def test_the_menu_lists_only_their_choice_and_the_cart_refuses_the_rest(
        session, cfg, rec, client, dishes):
    order = await to_link(session, cfg)
    assert _sessions(client, order, [_one(cfg)], food="veg")["ok"]
    menu = client.get(f"/dst/party/{order.token}/menu").json()
    names = {i["name"] for cu in menu["cuisines"] for cat in cu["categories"] for i in cat["items"]}
    assert names == {"Veg Biryani", "Gulab Jamun"} and menu["food"] == "veg"
    refused = _cart(client, order, "chicken-biryani", 20)
    assert not refused["ok"] and "not Veg" in refused["error"]
    assert _cart(client, order, "veg-biryani", 20)["ok"]

    # Non-veg: their dishes, then the veg sides; the veg mains go.
    assert _cart(client, order, "gulab-jamun", 30)["ok"]
    switched = _sessions(client, order, [_one(cfg)], food="nonveg")
    assert switched["ok"] and switched["removed"] == ["Veg Biryani"]
    assert [line["id"] for line in switched["cart"]] == ["gulab-jamun"]
    menu = client.get(f"/dst/party/{order.token}/menu").json()
    names = {i["name"] for cu in menu["cuisines"] for cat in cu["categories"] for i in cat["items"]}
    assert names == {"Chicken Biryani", "Gulab Jamun"}
    sweets = [cat for cu in menu["cuisines"] for cat in cu["categories"]
              if cat["name"] == "Traditional"][0]
    assert sweets["sides"] is True

    both = _sessions(client, order, [_one(cfg)], food="both")
    assert both["ok"] and both["removed"] == []


def test_dishes_are_veg_non_veg_or_a_side_by_their_name():
    assert party_menu.guess_food("Chicken 65", "Starters") == "nonveg"
    assert party_menu.guess_food("Egg Dosa", "Dosa") == "nonveg"
    assert party_menu.guess_food("Paneer Tikka Masala", "Curries") == "veg"
    assert party_menu.guess_food("White Rice (Basmathi)", "Rice") == "side"
    assert party_menu.guess_cuisine("Andhra Prawn Pulao", "Rice") == "South Indian"
    assert party_menu.shows("side", "nonveg") and not party_menu.shows("veg", "nonveg")
    assert party_menu.shows("nonveg", None) and not party_menu.shows("nonveg", "veg")


def test_the_menu_file_says_veg_and_cuisine_and_the_team_can_correct_it():
    menu = party_menu.from_csv(b"Dish,Size,Price,Veg / Non-veg,Cuisine\n"
                               b"Chicken 65,Large tray,90,Veg,Kerala\n"
                               b"Idli,10 pcs,40,,\n")
    first, second = menu.dishes
    assert first.kind == "veg" and first.cuisine_shown == "Kerala"      # the file wins
    assert second.food is None and second.kind == party_menu.guess_food("Idli", "Party menu")
    again = party_menu.from_csv(party_menu.to_csv(menu).encode())
    assert again.dishes[0].kind == "veg" and again.dishes[0].cuisine == "Kerala"
    assert "Veg / Non-veg" in party_menu.to_csv(menu).splitlines()[0]


# --- cuisines and the custom menu -------------------------------------------------------
async def test_the_cuisines_they_choose_are_kept(session, cfg, rec, client, dishes):
    order = await to_link(session, cfg)
    menu = client.get(f"/dst/party/{order.token}/menu").json()
    assert menu["cuisine_choices"] == ["Chettinad", "Sweets"]
    kept = client.post(f"/dst/party/{order.token}/cuisines",
                       json={"cuisines": ["Sweets", "Klingon"]}).json()
    assert kept["ok"] and kept["cuisines"] == ["Sweets"] and order.cuisines == ["Sweets"]


async def test_a_custom_menu_needs_what_they_want_and_goes_to_the_team(
        session, cfg, rec, client, kitchen, dishes):
    order = await to_link(session, cfg)
    assert _sessions(client, order, [_one(cfg)])["ok"]
    assert _location(client, order)["ok"]
    url = f"/dst/party/{order.token}/analyse"
    empty = client.post(url, json={"customisation": True, "custom": {"items": [], "note": ""}})
    assert not empty.json()["ok"] and "customised quote" in empty.json()["error"]

    # Only a custom menu, no dishes from ours: sent for a quote.
    body = {"customisation": True,
            "custom": {"items": [{"name": "Masala Dosa", "quantity": 50},
                                 {"name": "", "quantity": 3}], "note": "Live counter"}}
    seen = client.post(url, json=body).json()
    assert seen["ok"] and seen["kind"] == rules.BULK
    assert order.custom_request == {"items": [{"name": "Masala Dosa", "quantity": 50}],
                                    "note": "Live counter", "diet": [], "cuisines": [],
                                    "source": ""}
    assert orders.custom_line(order) == "Masala Dosa x 50; Live counter"
    rec.clear()
    sent = client.post(f"/dst/party/{order.token}/confirm", json=body).json()
    assert sent["ok"] and sent["kind"] == rules.BULK and order.stage == c.BULK_REVIEW
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "data-party-custom" in page and "Masala Dosa" in page and "Live counter" in page


async def test_custom_menu_only_is_a_quote_even_when_custom_is_not_a_bulk_rule(session, cfg,
                                                                                rec):
    cfg = await config.save(session, {**cfg.model_dump(), "bulk_on_customisation": False},
                            "test@shero")
    order = await to_link(session, cfg)
    order.customisation = True
    assert rules.bulk_reasons(order, cfg) == ["custom menu only"]


# --- Track Existing Order --------------------------------------------------------------
async def test_the_welcome_offers_track_existing_order(session, cfg, rec, client):
    assert await say(session, cfg, "Party Order") == "welcome"
    assert rec.last()[2][1] == ("party:track", "Track Existing Order")
    assert await say(session, cfg, button="party:track", title="Track Existing Order") \
        == "tracked: none"
    assert "no party order" in rec.last()[1].lower() or rec.last()[2] == [
        ("party:start", "Start Party Order")]

    order = await to_link(session, cfg)
    assert _sessions(client, order, [_one(cfg)])["ok"]
    rec.clear()
    assert await say(session, cfg, "track my order") == "tracked: 1"
    kind, body, _ = rec.last()
    assert order.number in body and "Being planned" in body


# --- the team's side ------------------------------------------------------------------
async def test_the_settings_tab_sets_the_guests_notice_and_sessions(session, cfg, client):
    page = client.get(f"{PAGE}?tab=settings").text
    assert "data-party-notice-settings" in page and "data-party-min-guests-note" in page
    client.post(f"{PAGE}/settings", data=_settings_form(
        cfg, min_guests="15", min_guests_note="Below {min}? Order a single meal.",
        notice_hours_day="6", notice_hours_night="10", night_from="22:00",
        night_until="5:30"))
    saved = await config.load(session, fresh=True)
    assert (saved.min_guests, saved.notice_hours_day, saved.notice_hours_night) == (15, 6, 10)
    assert (saved.night_from, saved.night_until) == ("22:00", "05:30")
    assert saved.multi_sessions is False                    # the box was not ticked
    assert saved.min_guests_text() == "Below 15? Order a single meal."


async def test_the_order_page_shows_and_edits_food_sessions_and_custom_menu(
        session, cfg, rec, client):
    order = await to_link(session, cfg)
    assert _sessions(client, order, [_one(cfg), _one(cfg, meal="Dinner", time="19:30",
                                                       guests=70)], food="nonveg")["ok"]
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "data-party-sessions" in page and "Meal sessions (2)" in page
    assert "Non-veg" in page and "Lunch, " + _day(cfg, 10) + ", 12:30, 40" in page

    day = (rules.today(cfg) + timedelta(days=20)).isoformat()
    went = client.post(f"/dst/admin/party/order/{order.number}/details", data={
        "event_type": "Birthday", "food_preference": "veg",
        "meal_sessions": f"Breakfast, {day}, 08:00, 30\nLunch, {day}, 13:00, 45",
        "custom_items": "Pongal x 30\nFilter coffee, 45", "custom_note": "Banana leaf",
        "customisation": "1"})
    assert went.status_code == 303
    assert order.food_preference == "veg" and order.guest_count == 45
    assert order.serving_time == "08:00" and order.event_date.isoformat() == day
    assert [s["meal"] for s in order.meal_sessions] == ["Breakfast", "Lunch"]
    # Two meals: each quote item is for one; typed by the team, the first.
    breakfast = f"{day}|Breakfast"
    assert order.custom_request == {"items": [
        {"name": "Pongal", "quantity": 30, "session": breakfast},
        {"name": "Filter coffee", "quantity": 45, "session": breakfast}],
        "note": "Banana leaf", "diet": [], "cuisines": [], "source": ""}
    bad = client.post(f"/dst/admin/party/order/{order.number}/details", data={
        "meal_sessions": "Lunch, tomorrow, 13:00, 45"})
    assert bad.status_code == 303 and order.guest_count == 45            # nothing changed

    export = client.get(f"{PAGE}/export.csv").text
    assert "Meal sessions" in export and "Pongal x 30" in export

async def test_the_menu_tab_sets_a_dishs_veg_and_cuisine(session, client):
    page = client.get(f"{PAGE}?tab=menu&dish=new").text
    assert "data-party-dish-food" in page and "data-party-dish-cuisine" in page
    _dish(client, name="Chicken Chettinad", food="", cuisine="")         # worked out
    _dish(client, name="Kheer", category="Desserts", food="veg", cuisine="North Indian")
    chicken, kheer = (await party_menu.load(session, fresh=True)).dishes
    assert (chicken.food, chicken.kind, chicken.cuisine) == (None, "nonveg", "")
    assert (kheer.food, kheer.cuisine) == ("veg", "North Indian")
    listed = client.get(f"{PAGE}?tab=menu").text
    assert 'data-food-mark="nonveg"' in listed and "North Indian" in listed

async def test_other_lets_them_type_the_occasion(session, cfg, rec, client):
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/{order.token}").text
    assert 'id="event-other"' in page and "Tell us the occasion" in page
    saved = _sessions(client, order, [_one(cfg)], kind="Naming ceremony")
    assert saved["ok"] and order.event_type == "Naming ceremony"
    assert saved["event"]["line"].startswith("Naming ceremony")


async def test_one_day_can_have_several_meals(session, cfg, rec, client):
    # The page: meals are chosen one or more a day, each with its own time.
    order = await to_link(session, cfg)
    page = client.get(f"/dst/party/{order.token}").text
    assert "choose one or more" in page and "+ Add another session" in page and "+ Add another day" not in page
    # One FIELD in the script: a second one took min-w-0 off the guests box
    # and pushed its "+" off a phone screen (18 Dec 2026).
    assert page.count("var FIELD = ") == 1
    assert "' serving time" in page and 'id="session-mode"' not in page
    # Sent as a session a meal: the same date and guests, a time each.
    saved = _sessions(client, order, [_one(cfg, meal="Lunch", guests=60),
                                      _one(cfg, meal="Dinner", time="19:30", guests=60),
                                      _one(cfg, meal="Breakfast", days=11, time="08:00")])
    assert saved["ok"], saved
    kept = [(s["meal"], s["date"], s["time"]) for s in saved["event"]["sessions"]]
    assert kept == [("Lunch", _day(cfg, 10), "12:30"), ("Dinner", _day(cfg, 10), "19:30"),
                    ("Breakfast", _day(cfg, 11), "08:00")]
    assert order.guest_count == 60 and len(order.meal_sessions) == 3
