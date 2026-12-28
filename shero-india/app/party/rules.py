"""What a party order costs, and whether it is a standard order or one for an
executive (the combined bulk-order rules).

    standard   within every limit: priced from the menu, pays at once
    bulk       reaches any one limit - one dish's quantity, the total
               quantity, the guest count or the cart value - or asks for
               customisation, has an urgent date, or an address no kitchen
               covers: an executive reviews it and sends a quote

The limits are set on the admin page (PartyConfig); 0 switches one off.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.core import locale
from app.core.config import settings
from app.db.models import PartyOrder
from app.party.config import PartyConfig

STANDARD, BULK = "standard", "bulk"
CENT = Decimal("0.01")
MAX_GUESTS = 100000


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def show(amount) -> str:
    """An amount as a customer reads it: "₹1,25,000", "₹9,450.50", "$1,200".
    Party orders run to large sums, so the digits are grouped (the Indian way
    for rupees) and a whole amount drops its ".00"."""
    value = money(amount)
    whole, _, cents = f"{abs(value):.2f}".partition(".")
    if settings.currency.upper() == "INR" and len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        pairs = [head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1]
        whole = ",".join(pairs + [tail])
    else:
        whole = f"{int(whole):,}"
    text = whole if cents == "00" else f"{whole}.{cents}"
    return f"{'-' if value < 0 else ''}{locale.symbol()}{text}"


def lines(order: PartyOrder) -> list[dict]:
    """The cart, well-formed lines only, with each line's total. A dish from
    the party menu (party/menu.py) also has its PPP: `unit_ppp` and
    `line_ppp`, None when the line has none. `session` is the dish's meal
    (sessions.meal_of: the first meal for a dish saved without one)."""
    from app.party import sessions

    meal_keys = sessions.keys(order)
    found = []
    for line in order.items or []:
        if not isinstance(line, dict):
            continue
        try:
            quantity = int(line.get("quantity") or 0)
            price = money(line.get("unit_price"))
            ppp = money(line["unit_ppp"]) if line.get("unit_ppp") not in (None, "") else None
        except (TypeError, ValueError, ArithmeticError):
            continue
        if quantity <= 0 or not line.get("retailer_id"):
            continue
        found.append({"retailer_id": str(line["retailer_id"]), "name": str(line.get("name") or ""),
                      "quantity": quantity, "unit_price": price,
                      "line_total": money(price * quantity), "unit_ppp": ppp,
                      "line_ppp": money(ppp * quantity) if ppp is not None else None,
                      "session": sessions.meal_of(order, line.get("session"), meal_keys)})
    return found


def groups(order: PartyOrder) -> list[dict]:
    """The cart by meal, in the meals' order: [{"key", "label", "lines",
    "subtotal"}]. An order with one meal (or none) is one group, key None.
    A line whose meal is not on the order any more counts with the first."""
    from app.party import sessions

    cart = lines(order)
    meal_keys = sessions.keys(order)
    if not meal_keys:
        return [{"key": None, "label": "", "lines": cart,
                 "subtotal": money(sum((l["line_total"] for l in cart), Decimal("0")))}]
    found = []
    for i, meal in enumerate(meal_keys):
        mine = [l for l in cart if l["session"] == meal
                or (i == 0 and l["session"] not in meal_keys)]
        found.append({"key": meal, "label": sessions.label(order, meal), "lines": mine,
                      "subtotal": money(sum((l["line_total"] for l in mine), Decimal("0")))})
    return found


def delivery_for(order: PartyOrder, cfg: PartyConfig) -> Decimal:
    """The delivery charge: once per meal that has dishes, each meal a
    separate delivery (owner, 17 Dec 2026), free for a meal whose own
    dishes reach the free-delivery amount."""
    free_above = money(cfg.free_delivery_above)
    charge = money(cfg.delivery_charge)
    total = Decimal("0.00")
    for group in groups(order):
        dishes = group["subtotal"]
        if dishes > 0 and not (free_above > 0 and dishes >= free_above):
            total += charge
    return money(total)


def subtotal(order: PartyOrder) -> Decimal:
    return money(sum((line["line_total"] for line in lines(order)), Decimal("0")))


def ppp_total(order: PartyOrder) -> Decimal | None:
    """What the dishes cost Shero at the PPP; None when no line has a PPP."""
    priced = [line["line_ppp"] for line in lines(order) if line["line_ppp"] is not None]
    return money(sum(priced, Decimal("0"))) if priced else None


@dataclass(frozen=True)
class Totals:
    dish_total: Decimal
    delivery_fee: Decimal
    tax: Decimal
    total: Decimal
    # What a coupon (or an executive's discount) takes off.
    discount: Decimal = Decimal("0.00")
    # Why the applied coupon takes nothing off yet ("Add ₹500.00 more to use
    # PARTY10"), or "".
    promo_problem: str = ""


# The least a coupon may leave to pay (the payment gateway takes no less).
MIN_TOTAL = Decimal("1.00")


def tax_on(amount: Decimal) -> Decimal:
    return money(amount * Decimal(str(settings.tax_percent)) / Decimal("100"))


def totals(order: PartyOrder, cfg: PartyConfig, promotion=None) -> Totals:
    """A standard order's bill: the dishes, the delivery charge (free above
    an amount), the coupon, and the business's tax. As in everyday ordering
    (services/pricing.py), a percent or flat coupon comes off the dishes, so
    tax is on what is left; a free-delivery coupon takes off the delivery
    charge."""
    from app.services import promotions

    dishes = subtotal(order)
    # Once per meal (each is its own delivery); one meal: as it always was.
    delivery = delivery_for(order, cfg)
    discount, problem, taxable = Decimal("0.00"), "", dishes
    if promotion is not None and dishes > 0:
        problem = promotions.amount_problem(promotion, dish_total=dishes,
                                            delivery_fee=delivery) or ""
        if not problem:
            discount = promotions.discount_for(promotion, dish_total=dishes,
                                               delivery_fee=delivery)
            if promotions.comes_off_dishes(promotion):
                taxable = max(Decimal("0.00"), dishes - discount)
    tax = tax_on(taxable)
    total = money(dishes + delivery + tax - discount)
    if discount > 0 and total < MIN_TOTAL:
        # A coupon worth more than the cart: something is left to pay, as in
        # everyday ordering (services/pricing.py). A total of 0 cannot be
        # charged, and the customer was stuck on "try again shortly".
        discount = max(Decimal("0.00"), money(discount - (MIN_TOTAL - total)))
        if promotions.comes_off_dishes(promotion):
            tax = tax_on(max(Decimal("0.00"), dishes - discount))
        total = money(dishes + delivery + tax - discount)
    return Totals(dishes, delivery, tax, total, money(discount), problem)


def quoted(dish_total, delivery_fee, discount=0) -> Totals:
    """An executive's quote: their food amount, a discount off it, and
    delivery; tax is on the food after the discount."""
    dishes, delivery = money(dish_total), money(delivery_fee)
    discount = max(Decimal("0.00"), min(money(discount), dishes))
    tax = tax_on(dishes - discount)
    return Totals(dishes, delivery, tax, money(dishes - discount + delivery + tax), discount)


def apply(order: PartyOrder, bill: Totals) -> None:
    order.dish_total, order.delivery_fee = bill.dish_total, bill.delivery_fee
    order.tax, order.total, order.discount = bill.tax, bill.total, bill.discount
    order.currency = settings.currency.upper()


def today(cfg: PartyConfig) -> date:
    return datetime.now(cfg.tz).date()


def earliest_standard_date(cfg: PartyConfig) -> date:
    return today(cfg) + timedelta(days=cfg.min_lead_days)


def is_urgent(order: PartyOrder, cfg: PartyConfig) -> bool:
    return order.event_date is not None and order.event_date < earliest_standard_date(cfg)


OWN_DISHES = "dishes not on our menu, to price"


def own_dishes(order: PartyOrder) -> list[dict]:
    """The dishes they added that are not on our menu (party page, owner
    17 Dec 2026), with the tray size and how many: custom_request's items."""
    raw = order.custom_request if isinstance(order.custom_request, dict) else {}
    return [i for i in raw.get("items") or [] if isinstance(i, dict) and i.get("name")]


def bulk_reasons(order: PartyOrder, cfg: PartyConfig) -> list[str]:
    """Why this order goes to an executive; empty for a standard order."""
    reasons = []
    cart = lines(order)
    if cfg.bulk_item_quantity:
        big = [line for line in cart if line["quantity"] >= cfg.bulk_item_quantity]
        if big:
            top = max(big, key=lambda line: line["quantity"])
            reasons.append(f"{top['quantity']} x {top['name']} (large quantity)")
    quantity = sum(line["quantity"] for line in cart)
    if cfg.bulk_total_quantity and quantity >= cfg.bulk_total_quantity:
        reasons.append(f"{quantity} items in all (large order)")
    if cfg.bulk_guest_count and (order.guest_count or 0) >= cfg.bulk_guest_count:
        reasons.append(f"{order.guest_count} guests (large event)")
    value = subtotal(order)
    if cfg.bulk_cart_value and value >= money(cfg.bulk_cart_value):
        reasons.append(f"cart value {show(value)} (high value)")
    if cfg.bulk_on_customisation and order.customisation:
        reasons.append("custom menu or special request")
    elif order.customisation and not cart:
        # Only a custom menu, no dishes from ours: nothing to price but a quote.
        reasons.append("custom menu only")
    elif own_dishes(order):
        # Dishes not on our menu (the page's "Can't find a dish?"): nothing to
        # charge for them until the team prices them, whatever the setting.
        reasons.append(OWN_DISHES)
    if is_urgent(order, cfg):
        reasons.append("urgent event date")
    if order.serviceable is False:
        reasons.append("delivery location needs review")
    return reasons


def kind(order: PartyOrder, cfg: PartyConfig) -> str:
    return BULK if bulk_reasons(order, cfg) else STANDARD


# --- what the page sends ---------------------------------------------------------------
def event_problem(cfg: PartyConfig, *, event_type: str, event_date: date | None,
                  guest_count: int | None, serving_time: str) -> str:
    """What is wrong with the event details, or "" when they are fine."""
    if not event_type:
        return "Please choose the type of event."
    if event_date is None:
        return "Please choose the event date."
    if event_date < today(cfg):
        return "That date has passed. Please choose the event date."
    if event_date > today(cfg) + timedelta(days=cfg.max_days_ahead):
        return "That date is too far ahead. Please choose an earlier date, or talk to our team."
    if not guest_count or guest_count < 1:
        return "Please enter how many guests you expect."
    if guest_count > MAX_GUESTS:
        return "Please check the number of guests."
    if not valid_time(serving_time):
        return "Please choose the serving time."
    return ""


def valid_time(value: str) -> bool:
    parts = (value or "").split(":")
    try:
        return len(parts) == 2 and 0 <= int(parts[0]) < 24 and 0 <= int(parts[1]) < 60
    except ValueError:
        return False


def summary(order: PartyOrder, *, limit: int = 12) -> str:
    """The order as a WhatsApp message shows it: the event, the dishes, the bill."""
    from app.party import orders

    rows = []
    event = orders.event_line(order)
    if event:
        rows.append(f"🎉 {event}")
    shown = 0
    for group in groups(order):
        if group["label"]:
            rows.append(f"*{group['label']}*")           # several meals: each with its dishes
        for line in group["lines"]:
            if shown < limit:
                rows.append(f"• {line['quantity']} x {line['name']}")
            shown += 1
    if shown > limit:
        rows.append(f"• and {shown - limit} more dishes")
    bill = [f"Food: {show(order.dish_total)}"]
    if order.delivery_fee and order.delivery_fee > 0:
        bill.append(f"Delivery: {show(order.delivery_fee)}")
    if order.discount and order.discount > 0:
        bill.append(f"{'Coupon ' + order.promo_code if order.promo_code else 'Discount'}: "
                    f"-{show(order.discount)}")
    if order.tax and order.tax > 0:
        bill.append(f"Taxes: {show(order.tax)}")
    rows.append(" · ".join(bill))
    return "\n".join(rows)
