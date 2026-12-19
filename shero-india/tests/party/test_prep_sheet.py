"""A party order's kitchen prep sheet (/admin/party/order/<number>/prep): the
event, the kitchen, where it goes, the customer's first name, the dishes by
meal with size and quantity, and the instructions. Never a price, the PPP or
the customer's phone number. A Prep sheet link on a paid order's page."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from app.party import orders, payments, reports
from app.party import content as c

PAGE = "/dst/admin/party"
NUMBER = "919812345678"
LUNCH, DINNER = "2026-12-25|Lunch", "2026-12-25|Dinner"


async def _paid_two_meals(session):
    order = await orders.create(session, NUMBER)
    order.customer_name, order.event_type = "Priya Raman", "Wedding"
    order.meal_sessions = [{"meal": "Lunch", "date": "2026-12-25", "time": "12:30", "guests": 40},
                           {"meal": "Dinner", "date": "2026-12-25", "time": "19:30", "guests": 60}]
    order.event_date, order.serving_time, order.guest_count = date(2026, 12, 25), "12:30", 60
    order.address, order.postal_code = "14 Lake View Road, Anna Nagar", "600040"
    order.outlet_name, order.food_preference = "Shero Anna Nagar", "veg"
    order.items = [
        {"retailer_id": "P01-large-tray", "name": "Veg Biryani · Large tray", "quantity": 3,
         "unit_price": "1537", "unit_ppp": "911", "session": LUNCH},
        {"retailer_id": "P07-piece", "name": "Gulab Jamun · Piece", "quantity": 120,
         "unit_price": "23", "unit_ppp": "13", "session": DINNER},
        {"retailer_id": "old-dish", "name": "Curd Rice", "quantity": 2, "unit_price": "419",
         "session": DINNER},
    ]
    order.special_instructions = "No onion, no garlic"
    order.customisation = True
    order.custom_request = {"items": [{"name": "Masala Dosa", "quantity": 50, "size": "Regular",
                                       "session": LUNCH}],
                            "note": "less spicy", "diet": ["jain"], "cuisines": ["South Indian"]}
    order.total = order.amount_paid = Decimal("9871")
    order.paid_at, order.payment_status = datetime(2026, 12, 18, tzinfo=timezone.utc), payments.PAID
    order.stage = c.CONFIRMED
    await session.flush()
    return order


def test_a_line_name_is_the_dish_and_its_size():
    assert reports.dish_and_size("Veg Biryani · Large tray") == ("Veg Biryani", "Large tray")
    assert reports.dish_and_size("Curd Rice") == ("Curd Rice", "")
    assert reports.dish_and_size("") == ("", "")


async def test_the_sheet_lists_the_dishes_by_meal_without_prices(session, cfg):
    order = await _paid_two_meals(session)
    sheet = reports.prep_sheet(order)
    assert sheet["number"] == order.number and sheet["first_name"] == "Priya"
    assert sheet["kitchen"] == "Shero Anna Nagar" and sheet["food"] == "Veg"
    assert [m["label"].split(" · ")[0] for m in sheet["meals"]] == ["Lunch", "Dinner"]
    assert sheet["meals"][0]["dishes"] == [{"dish": "Veg Biryani", "size": "Large tray",
                                            "quantity": 3}]
    assert sheet["meals"][1]["dishes"] == [
        {"dish": "Gulab Jamun", "size": "Piece", "quantity": 120},
        {"dish": "Curd Rice", "size": "", "quantity": 2}]
    assert sheet["meals"][1]["quantity"] == 122
    assert sheet["custom"]["items"][0] == {"dish": "Masala Dosa", "size": "Regular",
                                           "quantity": 50, "meal": "Lunch, Fri 25 Dec"}
    assert sheet["custom"]["diet"] == "Jain" and sheet["custom"]["note"] == "less spicy"
    # Nothing about money anywhere on it.
    assert not any("price" in key or "ppp" in key or "total" in key for key in sheet)


async def test_the_page_prints_with_no_price_and_no_phone(session, cfg, client):
    order = await _paid_two_meals(session)
    page = client.get(f"{PAGE}/order/{order.number}/prep")
    assert page.status_code == 200
    text = page.text
    assert "Kitchen prep sheet" in text and order.number in text and "window.print()" in text
    assert "Wedding" in text and "Shero Anna Nagar" in text and "600040" in text
    assert "Lunch · Fri 25 Dec 2026 · 12:30 PM · 40 guests" in text
    assert "Dinner · Fri 25 Dec 2026 · 7:30 PM · 60 guests" in text
    assert "<td>Veg Biryani</td><td>Large tray</td><td class=\"qty\">3</td>" in text
    assert "<td>Gulab Jamun</td><td>Piece</td><td class=\"qty\">120</td>" in text
    assert "Masala Dosa" in text and "Regular" in text and "less spicy" in text
    assert "No onion, no garlic" in text and "Jain" in text and "South Indian" in text
    # First name only; no phone number; no price, PPP or total.
    assert "Priya" in text and "Raman" not in text
    assert NUMBER not in text and NUMBER[-4:] not in text
    for money in ("₹", "1537", "1,537", "911", "419", "9871", "9,871", "PPP"):
        assert money not in text, money
    assert "Not paid yet" not in text


async def test_an_order_with_one_meal_is_one_list(session, cfg, client):
    order = await orders.create(session, NUMBER)
    order.event_date, order.serving_time, order.guest_count = date(2026, 12, 30), "13:00", 25
    order.items = [{"retailer_id": "x", "name": "Chicken Biryani", "quantity": 25,
                    "unit_price": "180"}]
    await session.flush()
    sheet = reports.prep_sheet(order)
    assert len(sheet["meals"]) == 1 and sheet["meals"][0]["label"] == ""
    assert sheet["first_name"] == "—" and sheet["kitchen"] == reports.NO_KITCHEN
    text = client.get(f"{PAGE}/order/{order.number}/prep").text
    assert "Wed 30 Dec 2026 · serve at 1:00 PM" in text and "Not paid yet" in text
    assert "<td>Chicken Biryani</td><td>—</td><td class=\"qty\">25</td>" in text


def test_an_unknown_order_goes_back_to_the_list(client):
    assert client.get(f"{PAGE}/order/PO-000000-XXXXX/prep").status_code == 303


async def test_a_paid_orders_page_links_to_its_prep_sheet(session, cfg, client):
    order = await _paid_two_meals(session)
    page = client.get(f"{PAGE}?order={order.number}").text
    assert "data-party-prep-link" in page
    assert f"/dst/admin/party/order/{order.number}/prep" in page
