"""What the team changes by hand on a party order (the admin page's order
page and Customers tab): every detail the customer gave, the dishes, a closed
order opened again, a customer's name and email.

    details     the name, email, event (type, date, guests, serving time, the
                meal sessions, Veg / Non-veg), the address, PIN code and map
                pin, the kitchen, the special instructions and the custom
                menu they asked for. A new address is checked against the kitchens'
                delivery areas again, unless a kitchen is chosen by hand
    dishes      each dish's quantity (0 takes it off) and dishes added from the
                menu, priced by the menu. Before payment the bill follows:
                a Pay Now still open for the old total is withdrawn, a
                standard order's bill is worked out again, and a quote is
                left for the executive to send again. After payment the
                amount paid stays as it is
    reopen      a closed order (never paid) back to the team and the bot
    customer    the name and email on all of a number's party orders

Nothing here messages the customer: the team sends Pay Now or a quote
themselves when the bill changed. Each change is written on the order's
timeline, with who made it.
"""

from __future__ import annotations

import re
import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import locale
from app.core.logging import get_logger
from app.db.models import Outlet, PartyOrder
from app.party import coupons, delivery, orders, payments, rules
from app.party import menu as party_menu
from app.party import sessions as meal_sessions
from app.party import content as c
from app.party.config import PartyConfig

log = get_logger(__name__)

NAME_MAX, EMAIL_MAX, TYPE_MAX = 120, 255, 60
ADDRESS_MAX, NOTES_MAX = 400, 1000
# The most of one dish the team may set (the party page's own limit is the
# Settings tab's "Most of one dish"; a bulk order can need more).
MOST_OF_ONE_DISH = 100000
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
AUTO = "auto"


def _text(form, name: str, limit: int) -> str:
    return " ".join(str(form.get(name) or "").split())[:limit]


def _shown(value) -> str:
    if value is None or value == "":
        return "none"
    if isinstance(value, date):
        return value.strftime("%d %b %Y")
    return str(value)


def _pin(raw: str) -> tuple[float | None, float | None]:
    """"13.0827, 80.2707" (as Google Maps copies a pin) -> the two numbers;
    (None, None) when empty."""
    raw = (raw or "").strip()
    if not raw:
        return None, None
    parts = [p for p in re.split(r"[\s,]+", raw) if p]
    try:
        latitude, longitude = (float(p) for p in parts)
    except ValueError:
        raise ValueError("Give the map pin as two numbers, latitude then longitude, such as "
                         "13.0827, 80.2707.") from None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("That map pin is not a place on Earth: latitude first, then longitude.")
    return round(latitude, 6), round(longitude, 6)


def pin_text(order: PartyOrder) -> str:
    if order.latitude is None or order.longitude is None:
        return ""
    return f"{order.latitude:.6f}, {order.longitude:.6f}"


# --- the details ------------------------------------------------------------------------------
async def details(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, form,
                  who: str) -> str:
    """Save the details form; what changed, for the flash. Checked whole
    before anything is saved: a refused form changes nothing."""
    name = _text(form, "customer_name", NAME_MAX) or None
    email = _text(form, "email", EMAIL_MAX).replace(" ", "") or None
    if email and not EMAIL.match(email):
        raise ValueError(f"{email} is not an email address.")
    event_type = _text(form, "event_type", TYPE_MAX) or None
    raw_date = str(form.get("event_date") or "").strip()
    try:
        event_date = date.fromisoformat(raw_date) if raw_date else None
    except ValueError:
        raise ValueError("Choose the event date from the calendar.") from None
    raw_guests = str(form.get("guest_count") or "").replace(",", "").strip()
    guests = None
    if raw_guests:
        try:
            guests = int(raw_guests)
        except ValueError:
            raise ValueError("Guests is a whole number, such as 60.") from None
        if not 1 <= guests <= rules.MAX_GUESTS:
            raise ValueError("Please check the number of guests.")
    serving = str(form.get("serving_time") or "").strip()[:5] or None
    if serving and not rules.valid_time(serving):
        raise ValueError("Give the serving time as hours and minutes, such as 13:30.")

    address = _text(form, "address", ADDRESS_MAX) or None
    code = "".join(ch for ch in str(form.get("postal_code") or "") if ch.isalnum()).upper() or None
    digits = locale.postal_digits()
    if code and (len(code) != digits or (digits == 6 and not code.isdigit())):
        raise ValueError(f"The {locale.postal_label()} has {digits} digits.")
    if address and len(address) < 6:
        raise ValueError("Give the whole delivery address (house, street, area).")
    if bool(address) != bool(code):
        raise ValueError(f"Give both the delivery address and its {locale.postal_label()}, "
                         "or neither.")
    latitude, longitude = _pin(str(form.get("pin") or ""))
    notes = str(form.get("special_instructions") or "").replace("\r\n", "\n").strip()
    notes = notes[:NOTES_MAX] or None
    customisation = form.get("customisation") == "1"

    # Fields an older form may not have are left as they are.
    has_food = "food_preference" in form
    food = str(form.get("food_preference") or "").strip() or None
    if food and food not in party_menu.FOOD_CHOICES:
        raise ValueError("Choose Veg, Non-veg or Both.")
    has_sessions = "meal_sessions" in form
    sessions = meal_sessions.from_text(str(form.get("meal_sessions") or "")) \
        if has_sessions else None
    has_custom = "custom_items" in form or "custom_note" in form
    custom = orders.custom_from_text(str(form.get("custom_items") or ""),
                                     str(form.get("custom_note") or "")) if has_custom else None

    kitchen = str(form.get("kitchen") or AUTO).strip()
    chosen = None
    if kitchen != AUTO:
        try:
            chosen = await session.get(Outlet, uuid.UUID(kitchen))
        except ValueError:
            chosen = None
        if chosen is None:
            raise ValueError("That kitchen is not on the Kitchens page any more.")

    changed: list[str] = []

    def put(field: str, label: str, value) -> None:
        before = getattr(order, field)
        if before != value:
            changed.append(f"{label} {_shown(before)} → {_shown(value)}")
            setattr(order, field, value)

    put("customer_name", "name", name)
    put("email", "email", email)
    put("event_type", "event", event_type)
    if has_food and food != order.food_preference:
        changed.append(f"food {party_menu.FOOD_SHORT.get(order.food_preference or '', 'none')} → "
                       f"{party_menu.FOOD_SHORT.get(food or '', 'none')}")
        order.food_preference = food
    if sessions:
        # The sessions set the one date, time and guest count read elsewhere.
        same = sessions == (order.meal_sessions or [])
        before = (order.event_date, order.serving_time, order.guest_count)
        meal_sessions.apply(order, sessions)
        if not same:
            changed.append("meal sessions " + "; ".join(meal_sessions.line(x) for x in sessions))
        elif (order.event_date, order.serving_time, order.guest_count) != before:
            changed.append("date, serving and guests from the sessions")
    else:
        if has_sessions and order.meal_sessions:
            changed.append("meal sessions removed (one date, time and guest count)")
            order.meal_sessions = None
        put("event_date", "date", event_date)
        put("guest_count", "guests", guests)
        put("serving_time", "serving", serving)
    moved = (address != order.address or code != order.postal_code
             or (latitude, longitude) != (order.latitude, order.longitude))
    put("address", "address", address)
    put("postal_code", locale.postal_short(), code)
    if (latitude, longitude) != (order.latitude, order.longitude):
        changed.append("map pin " + (f"{latitude}, {longitude}" if latitude is not None
                                     else "removed"))
        order.latitude, order.longitude = latitude, longitude
    if notes != order.special_instructions:
        changed.append("special instructions")
        order.special_instructions = notes
    if customisation != bool(order.customisation):
        changed.append("custom menu " + ("asked" if customisation else "not asked"))
        order.customisation = customisation
    if has_custom and custom is not None:
        # The team edits the items and the note; the customer's dietary and
        # cuisine preference stay with them.
        before = orders.custom_of(order) if order.custom_request else {}
        custom = orders.custom_meals(order, orders.clean_custom_extras(
            before, orders.keep_custom_details(before, custom)))
    if has_custom and custom != (orders.custom_of(order) if order.custom_request else None):
        changed.append("custom menu: " + (orders.custom_line_of(custom) if custom else "cleared"))
        order.custom_request = custom

    before = order.outlet_name
    if chosen is not None:
        order.outlet_id, order.outlet_name, order.serviceable = chosen.id, chosen.name, True
    elif moved or (code and order.outlet_id is None):
        await _check_kitchen(session, order)
    if order.outlet_name != before:
        changed.append(f"kitchen {_shown(before)} → "
                       + (order.outlet_name or "none (outside the delivery areas)"))

    if not changed:
        return "Nothing changed."
    await orders.event(session, order, "team", f"Details changed by {who}: " + "; ".join(changed))
    log.info("party_details_edited", number=order.number, changed=len(changed), by=who)
    said = "Saved: " + "; ".join(changed) + "."
    if moved and (delivery.booked(order) or delivery.details(order).get("order_id")):
        said += (" A rider is already booked for this order: cancel the booking and book "
                 "again so it goes to the new address.")
    return said


async def _check_kitchen(session: AsyncSession, order: PartyOrder) -> None:
    """Which kitchen delivers to the order's address now (as the party page
    checks it): its map pin when it has one, else its PIN code."""
    from app.integrations.geo.geocoder import GeoPoint
    from app.services import kitchen as kitchen_service

    if not order.postal_code:
        order.serviceable, order.outlet_id, order.outlet_name = None, None, None
        return
    try:
        if order.latitude is not None and order.longitude is not None:
            point = GeoPoint(latitude=order.latitude, longitude=order.longitude,
                             postal_code=order.postal_code, source="pin")
        else:
            point = await kitchen_service.resolve_location(postal_code=order.postal_code)
        check = await kitchen_service.check_service(session, point,
                                                    postal_code=order.postal_code)
    except Exception as exc:  # noqa: BLE001 - a failed check is a review, as on the page
        log.warning("party_edit_location_check_failed", number=order.number, error=str(exc))
        check = None
    served = bool(check and check.is_serviceable and check.kitchen is not None)
    order.serviceable = served
    order.outlet_id = check.kitchen.id if served else None
    order.outlet_name = check.kitchen.name if served else None


# --- the dishes -------------------------------------------------------------------------------
def dish_field(line: dict) -> str:
    """The quantity box's name on the admin form: per dish, and per meal when
    the order has several (the same dish can be in two meals)."""
    meal = line.get("session") or ""
    return f"qty:{meal}::{line['retailer_id']}" if meal else f"qty:{line['retailer_id']}"


def _meal_day(order: PartyOrder, meal: str) -> str:
    """ "Sat 26 Dec" for a meal key."""
    return meal_sessions.day(meal.split("|")[0]) if meal and "|" in meal else ""


def _quantity(raw, name: str) -> int:
    text = str(raw if raw is not None else "").replace(",", "").strip() or "0"
    try:
        quantity = int(text)
    except ValueError:
        raise ValueError(f"The quantity of {name} is a whole number (0 takes it off).") from None
    if not 0 <= quantity <= MOST_OF_ONE_DISH:
        raise ValueError(f"Please check the quantity of {name}.")
    return quantity


async def dishes(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, form,
                 who: str) -> str:
    """Save the dishes form; what changed and what happened to the bill."""
    from app.party import web as party_web

    if order.closed_at is not None:
        raise ValueError("This party order is closed: reopen it first.")
    # A dish saved before dishes were chosen per meal is the first meal's,
    # as the form shows it. Written so only if something else changes.
    items = [dict(line) for line in order.items or [] if isinstance(line, dict)]
    meal_keys = meal_sessions.keys(order)
    for line in items:
        meal = meal_sessions.meal_of(order, line.get("session"), meal_keys)
        if meal:
            line["session"] = meal
        else:
            line.pop("session", None)
    kept: list[dict] = []
    notes: list[str] = []
    for line in items:
        if not line.get("retailer_id"):
            continue
        name = str(line.get("name") or line["retailer_id"])
        field = dish_field(line)
        if field not in form:
            kept.append(dict(line))
            continue
        quantity = _quantity(form.get(field), name)
        before = int(line.get("quantity") or 0)
        if quantity == 0:
            notes.append(f"− {name}")
            continue
        if quantity != before:
            notes.append(f"{name} {before} → {quantity}")
        # Moved to another meal (the meal box beside it, several meals only).
        moved = str(form.get(f"meal:{field}") or "")
        if moved in meal_keys and moved != line.get("session"):
            notes.append(f"{name} moved to {meal_sessions.label(order, moved).split(' · ')[0]} "
                         f"({_meal_day(order, moved)})")
            line = {**line, "session": moved}
        same = next((other for other in kept if other.get("retailer_id") == line["retailer_id"]
                     and other.get("session") == line.get("session")), None)
        if same is not None:                       # moved where the same dish already is
            same["quantity"] = int(same.get("quantity") or 0) + quantity
        else:
            kept.append({**line, "quantity": quantity})

    adding_meals = form.getlist("add_session") or [""] * len(form.getlist("add_id"))
    for retailer_id, raw, meal in zip(form.getlist("add_id"), form.getlist("add_qty"),
                                      adding_meals):
        retailer_id = str(retailer_id or "").strip()
        if not retailer_id:
            continue
        meal = str(meal or "") if str(meal or "") in meal_keys else \
            (meal_keys[0] if meal_keys else "")
        priced = (await party_web._priced(session, [retailer_id])).get(retailer_id)
        if priced is None:
            raise ValueError("A dish chosen to add is not on the menu now. Nothing was changed.")
        quantity = _quantity(raw or "1", priced["name"])
        if quantity == 0:
            continue
        same = next((line for line in kept if line.get("retailer_id") == retailer_id
                     and (line.get("session") or "") == meal), None)
        for_meal = f" ({meal_sessions.label(order, meal).split(' · ')[0]})" if meal else ""
        if same is not None:
            same["quantity"] = int(same.get("quantity") or 0) + quantity
            notes.append(f"{priced['name']}{for_meal} +{quantity}")
        else:
            kept.append({**priced, "quantity": quantity, **({"session": meal} if meal else {})})
            notes.append(f"+ {quantity} x {priced['name']}{for_meal}")

    if not notes:
        return "Nothing changed."
    had_dishes = bool(rules.lines(order))
    order.items = kept
    told: list[str] = []
    if order.is_paid:
        paid = order.amount_paid if order.amount_paid is not None else order.total
        told.append(f"The amount paid stays {rules.show(paid)}: settle any difference with the "
                    "customer yourselves.")
    else:
        old_total = order.total
        if order.payment_status in (payments.LINK_SENT, payments.EXPIRED) \
                or order.payment_link_id:
            was_open = order.payment_status == payments.LINK_SENT
            await payments._cancel_link(order)
            order.payment_status = payments.NOT_STARTED
            order.payment_link_expires_at = None
            if order.step == c.PAY:
                order.step = c.REVIEW if order.quoted_at else c.ON_PAGE
            if was_open:
                told.append(f"The Pay Now sent for {rules.show(old_total)} was withdrawn, so "
                            "nobody pays the old total.")
        if order.quoted_at is not None:
            told.append(f"The quote ({rules.show(order.total)}) was for the dishes before: "
                        "send a new quote.")
        elif order.total > 0:
            promotion = await coupons.find(session, order) if order.promo_code else None
            bill = rules.totals(order, cfg, promotion)
            rules.apply(order, bill)
            coupons.keep(order, promotion, bill)
            told.append(f"The bill is now {rules.show(order.total)}"
                        + ("" if order.total == old_total else
                           f" (was {rules.show(old_total)})")
                        + ": send Pay Now when it is right.")
        if kept and not had_dishes:
            await orders.move(session, order, c.CART, "dishes added by the team",
                              forward_only=True)
    await orders.event(session, order, "team", f"Dishes changed by {who}: " + "; ".join(notes))
    log.info("party_dishes_edited", number=order.number, changes=len(notes), by=who)
    return " ".join(["Dishes saved: " + "; ".join(notes) + ".", *told])


def menu_choices(menu) -> list[tuple[str, str]]:
    """The party menu's sizes on sale, for "Add a dish": (id, what the team reads)."""
    choices = []
    for category, found in menu.categories():
        for dish in found:
            for size in dish.on_sale():
                choices.append((dish.size_id(size),
                                f"{category} · {dish.line_name(size)} · {rules.show(size.price)}"))
    return choices


# --- a closed order opened again --------------------------------------------------------------
async def reopen(session: AsyncSession, order: PartyOrder, who: str) -> str:
    if order.closed_at is None:
        raise ValueError("This party order is open.")
    if order.is_paid:
        raise ValueError("A paid order is not closed: nothing to reopen.")
    working = await orders.current(session, order.whatsapp_number)
    if working is not None and working.id != order.id:
        raise ValueError(f"This customer has another open party order, {working.number}: "
                         "close that one first, so the bot knows which one their messages "
                         "are about.")
    reason = order.closed_reason or ""
    order.closed_at, order.closed_reason = None, None
    order.step = c.ON_PAGE if orders.reached(order, c.LINK_SENT) else c.IDLE
    await orders.event(session, order, "team", f"Reopened by {who}"
                       + (f" (it was closed: {reason})" if reason else ""))
    log.info("party_order_reopened", number=order.number, by=who)
    return "Reopened: the team and the bot work on it again."


# --- a customer's name and email --------------------------------------------------------------
async def customer(session: AsyncSession, number: str, form, who: str) -> int:
    """The name and email on every party order of this WhatsApp number; how
    many orders changed."""
    number = orders.digits(number)
    if not number:
        raise ValueError("No WhatsApp number was given.")
    name = _text(form, "customer_name", NAME_MAX) or None
    email = _text(form, "email", EMAIL_MAX).replace(" ", "") or None
    if email and not EMAIL.match(email):
        raise ValueError(f"{email} is not an email address.")
    rows = (await session.execute(
        select(PartyOrder).where(PartyOrder.whatsapp_number == number))).scalars().all()
    if not rows:
        raise ValueError(f"No party order has the number +{number}.")
    done = 0
    for order in rows:
        changed = []
        if name != order.customer_name and (name or order.customer_name):
            changed.append(f"name {_shown(order.customer_name)} → {_shown(name)}")
            order.customer_name = name
        if email != order.email:
            changed.append(f"email {_shown(order.email)} → {_shown(email)}")
            order.email = email
        if changed:
            done += 1
            await orders.event(session, order, "team",
                               f"Customer changed by {who}: " + "; ".join(changed))
    log.info("party_customer_edited", orders=done, by=who)
    return done


__all__ = ["AUTO", "customer", "details", "dishes", "menu_choices", "pin_text",
           "reopen"]
