"""Order pricing (spec step 14 and the "Pricing shown to the customer" table).

    Dish price (MRP)                  -> the menu in this database
    Delivery charge + extra fees      -> Uber Direct quote (Shero US); with
                                         Shiprocket connected (DST India) its
                                         live rider price for this drop, never
                                         a stand-in; else the business's own
                                         flat fee (own_delivery_fee). Free from
                                         free_delivery_above when one is set.
    Coupon discount                   -> services/promotions.py
    Total                             -> dish total + Uber charges (+ our tax)
                                         - discount

Cart lines are always re-priced from the menu rather than trusting the prices
in the inbound cart payload: the message is client-supplied, and an edited or
stale cart must never be able to set what we charge.

The menu is this service's own table, managed through the admin dashboard and
imported from the client's sheet. Customers are charged the sheet's MRP; the
PPP column is stored as cost and never reaches a customer or Stripe. Each
order line keeps its dish's PPP (`unit_ppp`) for the kitchen partner's order
message (services/kitchen_alerts.py), which shows the PPP and never the MRP.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select

from app.core import tenants
from app.core.config import settings
from app.core.exceptions import (ConfigurationError, IntegrationError,
                                 ItemUnavailableError)
from app.core.logging import get_logger
from app.db.models import MenuItem, Outlet, Promotion
from app.integrations.shiprocket import client as shiprocket
from app.integrations.uber import direct as uber
from app.services import menu as menu_service
from app.services import promotions

log = get_logger(__name__)

CENTS = Decimal("0.01")
# Lead time handed to Uber when quoting; the real window comes from the slot.
DEFAULT_PICKUP_LEAD_MINUTES = 45
# A Shiprocket rider price is reused this long for the same kitchen and drop,
# so the total confirmed is the total the customer was just shown.
RIDER_PRICE_SECONDS = 10 * 60
# (business, kitchen pin, drop pin, rounded points, weight) -> (quote, expiry)
_rider_prices: dict[tuple, tuple[dict, float]] = {}

# PricedOrder.delivery_quote_error
UNDELIVERABLE = "undeliverable"      # Uber cannot deliver there (its radius, an unknown place)
UNAVAILABLE = "unavailable"          # Uber could not be asked (down, not set up)


def money(value) -> Decimal:
    """Round to 2dp, half-up - the way money is rounded, not bankers'."""
    return Decimal(str(value)).quantize(CENTS, rounding=ROUND_HALF_UP)


@dataclass
class PricedLine:
    retailer_id: str
    name: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    # The dish's PPP (Triple-P, what Shero pays the kitchen partner) when the
    # order was priced: the partner's order message shows it, never the MRP.
    # Kept on the order only; customers, Stripe and Razorpay never see it.
    unit_ppp: Decimal | None = None
    # Shero POS mode: the line's GST (its own rate), its share of the
    # discount, and the tax's name, as the order sent to the POS carries them.
    tax: Decimal | None = None
    discount: Decimal | None = None
    tax_name: str | None = None
    # A combo's contents ("White rice 450ml, sambar 150ml"), from its menu
    # description, kept on the line so every message can say what is in it
    # (owner, 18 Dec 2026: breakfast and lunch combos, to customers and kitchens).
    contents: str | None = None

    @property
    def label(self) -> str:
        """The dish's name, with a combo's contents after it."""
        return f"{self.name} ({self.contents})" if self.contents else self.name

    def as_dict(self) -> dict:
        line = {
            "retailer_id": self.retailer_id,
            "name": self.name,
            "quantity": self.quantity,
            "unit_price": str(self.unit_price),
            "line_total": str(self.line_total),
        }
        if self.unit_ppp is not None:
            line["unit_ppp"] = str(self.unit_ppp)
        if self.contents:
            line["contents"] = self.contents
        if self.tax is not None:
            line["tax"] = str(self.tax)
            line["discount"] = str(self.discount or Decimal("0.00"))
            line["tax_name"] = self.tax_name or ""
        return line


@dataclass
class PricedOrder:
    lines: list[PricedLine] = field(default_factory=list)
    dish_total: Decimal = Decimal("0.00")
    delivery_fee: Decimal = Decimal("0.00")
    extra_fees: Decimal = Decimal("0.00")
    tax: Decimal = Decimal("0.00")
    total: Decimal = Decimal("0.00")
    currency: str = "USD"
    uber_quote_id: str | None = None
    uber_quote_raw: dict = field(default_factory=dict)
    # The Shiprocket rider price the delivery charge came from (DST India).
    rider_quote: dict = field(default_factory=dict)
    delivery_quote_failed: bool = False
    # Why: Uber cannot deliver there (UNDELIVERABLE), or could not be asked.
    delivery_quote_error: str = ""
    # The coupon. `discount` is zero when none is applied, or when the cart
    # does not qualify yet - `promo_problem` then says why.
    discount: Decimal = Decimal("0.00")
    promotion: Promotion | None = field(default=None, repr=False)
    promo_problem: str | None = None
    loyalty_discount: Decimal = Decimal("0.00")
    loyalty_points: int = 0
    loyalty_policy: dict = field(default_factory=dict)
    loyalty_view: dict = field(default_factory=dict)
    # Shero POS mode: the chosen store's GST and packaging per dish
    # (app/pos/live.Bill). None: one tax rate for everything, as always.
    pos_bill: object | None = field(default=None, repr=False)

    @property
    def promo_code(self) -> str | None:
        """The code that took money off this order, if one did."""
        return self.promotion.code if self.promotion and self.discount > 0 else None

    @property
    def promo_title(self) -> str | None:
        return self.promotion.title if self.promotion and self.discount > 0 else None

    @property
    def total_without_coupon(self) -> Decimal:
        """What this order would cost with no coupon: a dish discount also
        lowers the tax, so this is more than total + discount when tax is on."""
        if self.pos_bill is not None:
            full_tax = money(sum((line.line_total * self.pos_bill.rates.get(line.retailer_id, Decimal("0"))
                                  / Decimal("100") for line in self.lines), Decimal("0"))
                             + _packaging_tax(self))
            return money(self.dish_total + self.delivery_fee + self.extra_fees + full_tax)
        full_tax = money(self.dish_total * Decimal(str(settings.tax_percent)) / Decimal("100"))
        return money(self.dish_total + self.delivery_fee + self.extra_fees + full_tax)

    @property
    def item_count(self) -> int:
        return sum(line.quantity for line in self.lines)

    def items_as_dicts(self) -> list[dict]:
        return [line.as_dict() for line in self.lines]


async def price_cart(
    session,
    cart_items: list[dict],
    *,
    outlet: Outlet | None = None,
    dropoff_latitude: float | None = None,
    dropoff_longitude: float | None = None,
    dropoff_address: dict | None = None,
    slot_starts_at: datetime | None = None,
    slot_ends_at: datetime | None = None,
    promotion: Promotion | None = None,
    customer_id=None,
    loyalty_points: int = 0,
) -> PricedOrder:
    """Price a cart end to end.

    `cart_items` is [{"retailer_id": str, "quantity": int}] as parsed from the
    WhatsApp cart message. Raises ItemUnavailableError when a line is no longer
    in the catalogue or is out of stock (spec step 8).

    `promotion` is a coupon already checked for this customer
    (promotions.resolve); whether this cart qualifies is decided here.
    """
    lines = await _price_lines(session, cart_items, outlet=outlet)
    dish_total = money(sum((line.line_total for line in lines), Decimal("0.00")))
    currency = settings.stripe_currency.upper()

    priced = PricedOrder(
        lines=lines, dish_total=dish_total, currency=currency,
    )
    # Shero POS mode: the store's own GST per dish and its packaging charges.
    from app.pos import live as pos_live
    priced.pos_bill = await pos_live.bill_for(session, outlet, [line.retailer_id for line in lines])
    if priced.pos_bill is not None:
        priced.extra_fees = money(sum((priced.pos_bill.charges.get(line.retailer_id, Decimal("0"))
                                       * line.quantity for line in lines), Decimal("0")))

    # Delivery quote needs a destination and an outlet to quote from.
    if outlet is not None and dropoff_address is not None and live_rider_price():
        # Shiprocket's live price for this drop, and nothing else: no answer,
        # no order (the customer is told, as for Uber).
        quote, why = await rider_price(
            outlet, postal_code=str(dropoff_address.get("zip_code") or ""),
            latitude=dropoff_latitude, longitude=dropoff_longitude)
        if quote is None:
            priced.delivery_quote_failed, priced.delivery_quote_error = True, why
        else:
            priced.rider_quote = quote
            priced.delivery_fee = (Decimal("0.00") if free_delivery(dish_total)
                                   else money(quote["fee"]))
    elif outlet is not None and dropoff_address is not None and own_delivery():
        # The business's own riders: its own charge, nobody else to ask.
        # How far they go is the kitchen's area (services/kitchen.max_km).
        priced.delivery_fee = own_delivery_fee(dish_total)
    elif outlet is not None and dropoff_address is not None:
        quote, why = await _quote_delivery(
            outlet=outlet,
            dropoff_address=dropoff_address,
            dropoff_latitude=dropoff_latitude,
            dropoff_longitude=dropoff_longitude,
            slot_starts_at=slot_starts_at,
            slot_ends_at=slot_ends_at,
        )
        if why == UNDELIVERABLE:
            # Never guessed around: Uber will not take this delivery.
            priced.delivery_quote_failed, priced.delivery_quote_error = True, why
        elif quote is not None:
            priced.delivery_fee = money(quote.fee)
            priced.extra_fees = money(quote.extra_fees)
            priced.uber_quote_id = quote.quote_id
            priced.uber_quote_raw = quote.raw
            priced.currency = quote.currency or currency
        else:
            # Uber's own price or none: never a stand-in fee, in any setup.
            priced.delivery_quote_failed, priced.delivery_quote_error = True, UNAVAILABLE

    if promotion is not None:
        priced.promotion = promotion
        priced.promo_problem = promotions.amount_problem(
            promotion, dish_total=dish_total,
            delivery_fee=None if priced.delivery_quote_failed else priced.delivery_fee)
        if priced.promo_problem is None:
            priced.discount = promotions.discount_for(
                promotion, dish_total=dish_total, delivery_fee=priced.delivery_fee)

    _settle(priced)
    # Stripe cannot charge less than its minimum, so a discount that would
    # take the order under it gives a little less instead.
    if priced.discount > 0 and priced.total < promotions.MIN_CHARGE:
        priced.discount = max(Decimal("0.00"),
                              money(priced.discount - (promotions.MIN_CHARGE - priced.total)))
        _settle(priced)
    if customer_id is not None:
        from app.services import loyalty
        priced.loyalty_view = await loyalty.apply_to_quote(
            session, priced, customer_id=customer_id,
            outlet_id=outlet.id if outlet else None, requested=loyalty_points)
    return priced


def own_delivery() -> bool:
    """True when the business delivers with its own staff, not Uber Direct."""
    return settings.delivery_provider == "own"


def free_delivery(dish_total: Decimal) -> bool:
    """The dishes reach the free-delivery amount (when one is set)."""
    threshold = money(settings.free_delivery_above or 0)
    return threshold > 0 and dish_total >= threshold


def own_delivery_fee(dish_total: Decimal) -> Decimal:
    """The business's own delivery charge: the flat fee, or nothing once the
    dishes reach the free-delivery amount (when one is set)."""
    if free_delivery(dish_total):
        return Decimal("0.00")
    return money(settings.own_delivery_fee or 0)


def live_rider_price() -> bool:
    """The delivery charge is Shiprocket's live rider price: own delivery,
    with a Shiprocket API user (DST India). The flat fee is then never used."""
    return own_delivery() and shiprocket.configured()


async def rider_price(outlet: Outlet, *, postal_code: str, latitude: float | None,
                      longitude: float | None) -> tuple[dict | None, str]:
    """Shiprocket's price for a rider from the kitchen to the drop, the
    cheapest it offers: ({fee, courier, quoted_at}, "") or
    (None, why) - UNDELIVERABLE when no rider takes it, UNAVAILABLE when
    Shiprocket could not be asked. Kept RIDER_PRICE_SECONDS per drop."""
    if latitude is None or longitude is None or outlet.latitude is None or outlet.longitude is None:
        log.warning("rider_price_no_pin", outlet=outlet.code)
        return None, UNAVAILABLE
    weight = settings.shiprocket_weight_kg
    key = (tenants.current().key, outlet.postal_code, postal_code,
           round(float(outlet.latitude), 4), round(float(outlet.longitude), 4),
           round(float(latitude), 4), round(float(longitude), 4), weight)
    cached = _rider_prices.get(key)
    if cached and cached[1] > time.monotonic():
        return dict(cached[0]), ""
    try:
        options = await shiprocket.hyperlocal_rates(
            pickup_postcode=outlet.postal_code, delivery_postcode=postal_code or outlet.postal_code,
            lat_from=outlet.latitude, long_from=outlet.longitude,
            lat_to=latitude, long_to=longitude, weight=weight)
    except IntegrationError as exc:
        log.error("rider_price_failed", outlet=outlet.code, error=str(exc))
        return None, UNAVAILABLE
    priced = [o for o in options if o.get("rate") is not None and o["rate"] >= 0]
    if not priced:
        log.warning("rider_price_no_rider", outlet=outlet.code, postal_code=postal_code)
        return None, UNDELIVERABLE
    best = priced[0]                                   # couriers() puts the cheapest first
    quote = {"fee": float(money(best["rate"])), "courier": best.get("name") or "Shiprocket",
             "quoted_at": datetime.now(timezone.utc).isoformat()}
    _rider_prices[key] = (quote, time.monotonic() + RIDER_PRICE_SECONDS)
    if len(_rider_prices) > 5000:                      # never grows without end
        now = time.monotonic()
        for k in [k for k, (_, exp) in _rider_prices.items() if exp <= now]:
            _rider_prices.pop(k, None)
    log.info("rider_price", outlet=outlet.code, fee=quote["fee"], courier=quote["courier"])
    return dict(quote), ""


def _settle(priced: PricedOrder) -> None:
    """Tax and total from the parts. A dish discount lowers what is taxed;
    free delivery does not."""
    taxable = priced.dish_total
    if promotions.comes_off_dishes(priced.promotion):
        taxable = max(Decimal("0.00"), priced.dish_total - priced.discount)
    taxable = max(Decimal("0.00"), taxable - priced.loyalty_discount)
    if priced.pos_bill is not None:
        _settle_pos(priced, priced.dish_total - taxable)
    else:
        priced.tax = money(taxable * Decimal(str(settings.tax_percent)) / Decimal("100"))
    priced.total = money(
        priced.dish_total + priced.delivery_fee + priced.extra_fees + priced.tax
        - priced.discount - priced.loyalty_discount
    )


def _packaging_tax(priced: PricedOrder) -> Decimal:
    """GST on the store's packaging charges (Shero POS mode)."""
    bill = priced.pos_bill
    return sum((bill.charge_tax.get(line.retailer_id, Decimal("0")) * line.quantity
                for line in priced.lines), Decimal("0"))


def _settle_pos(priced: PricedOrder, dish_discount: Decimal) -> None:
    """Shero POS mode: each dish's GST at its own rate, on the dish less its
    share of the discount, plus GST on packaging. Each line keeps its tax and
    share, for the order sent to the POS."""
    bill = priced.pos_bill
    weights = [line.line_total for line in priced.lines]
    whole = sum(weights, Decimal("0"))
    discount = money(max(Decimal("0"), min(dish_discount, whole)))
    shares = [money(discount * w / whole) if whole > 0 else Decimal("0.00") for w in weights]
    if shares:
        shares[-1] += discount - sum(shares, Decimal("0"))
    tax = Decimal("0.00")
    for line, share in zip(priced.lines, shares):
        rate = bill.rates.get(line.retailer_id, Decimal("0"))
        line.discount = share
        line.tax = money(max(Decimal("0"), line.line_total - share) * rate / Decimal("100"))
        line.tax_name = bill.tax_names.get(line.retailer_id) or f"GST {rate.normalize():f}%"
        tax += line.tax
    priced.tax = money(tax + _packaging_tax(priced))



async def _price_lines(session, cart_items: list[dict], *, outlet=None) -> list[PricedLine]:
    """Look every cart line up in the menu and price it there (in Shero POS
    mode, at the kitchen's POS price: services/menu.get_by_retailer_ids)."""
    if not cart_items:
        raise ItemUnavailableError(
            "cart is empty",
            customer_message="Your cart looks empty. Please add some dishes and send it again.",
        )

    retailer_ids = [str(item.get("retailer_id")) for item in cart_items
                    if item.get("retailer_id")]
    catalogue = await menu_service.get_by_retailer_ids(session, retailer_ids, outlet=outlet)
    # The partner's price, kept on the order for its message (never on the
    # customer's ItemOption, which the storefront shows).
    ppp = dict((await session.execute(
        select(MenuItem.retailer_id, MenuItem.cost_price)
        .where(MenuItem.retailer_id.in_(retailer_ids)))).all()) if retailer_ids else {}

    # What is in each combo (its menu description), for every message.
    from app.services.kitchen_alerts import combo_contents
    inside = await combo_contents(session, [
        {"retailer_id": rid, "name": getattr(catalogue.get(rid), "name", "")} for rid in retailer_ids])

    lines: list[PricedLine] = []
    missing: list[str] = []

    for item in cart_items:
        retailer_id = str(item.get("retailer_id") or "")
        quantity = int(item.get("quantity") or 0)
        if not retailer_id or quantity <= 0:
            continue

        product = catalogue.get(retailer_id)
        if product is None:
            # Either unknown, or marked unavailable in the admin dashboard.
            missing.append(retailer_id)
            continue

        unit_price = money(product.price)
        lines.append(PricedLine(
            retailer_id=retailer_id,
            name=product.name,
            quantity=quantity,
            unit_price=unit_price,
            line_total=money(unit_price * quantity),
            unit_ppp=money(ppp[retailer_id]) if ppp.get(retailer_id) is not None else None,
            contents=inside.get(retailer_id),
        ))

    if missing:
        # Show dish names, not slugs - the message goes to a customer.
        known = await menu_service.names_for(session, missing)
        names = ", ".join(known.get(rid, rid) for rid in missing)
        raise ItemUnavailableError(
            f"unavailable items: {names}",
            customer_message=(
                f"Sorry, these are no longer available: {names}. "
                "Please update your cart and send it again."
            ),
        )
    if not lines:
        raise ItemUnavailableError(
            "no priceable lines in cart",
            customer_message="We could not read your cart. Please add items and try again.",
        )
    return lines


async def _quote_delivery(
    *,
    outlet: Outlet,
    dropoff_address: dict,
    dropoff_latitude: float | None,
    dropoff_longitude: float | None,
    slot_starts_at: datetime | None,
    slot_ends_at: datetime | None = None,
) -> tuple[uber.DeliveryQuote | None, str]:
    """Ask Uber Direct for the delivery charge: (quote, "") or (None, why).

    Quoted for the booking's own window (services/dispatch.py: pickup from
    UBER_DISPATCH_HOURS_BEFORE the slot, delivered inside it), so the price is
    Uber's price for the delivery it will book. The caller never charges a
    guessed fee: the customer is told, and asked to retry or use another
    address.
    """
    pickup = uber.build_address(
        street=outlet.address_line1,
        city=outlet.city,
        state=outlet.state,
        zip_code=outlet.postal_code,
        country=outlet.country or settings.country_code,
    )
    now = datetime.now(timezone.utc)
    if slot_starts_at is not None and slot_ends_at is not None:
        before = timedelta(hours=settings.uber_dispatch_hours_before)
        window = {"pickup_ready_at": max(now, slot_starts_at - before),
                  "pickup_deadline_at": slot_ends_at,
                  "dropoff_ready_at": max(now, slot_starts_at),
                  "dropoff_deadline_at": slot_ends_at}
    else:
        window = {"pickup_ready_at": slot_starts_at or (
            now + timedelta(minutes=DEFAULT_PICKUP_LEAD_MINUTES))}

    async def ask(times: dict) -> uber.DeliveryQuote:
        return await uber.uber_direct.get_quote(
            pickup=pickup,
            dropoff=dropoff_address,
            pickup_latitude=outlet.latitude,
            pickup_longitude=outlet.longitude,
            dropoff_latitude=dropoff_latitude,
            dropoff_longitude=dropoff_longitude,
            **times,
        )

    try:
        try:
            return await ask(window), ""
        except IntegrationError as exc:
            if uber.is_undeliverable(exc) or len(window) == 1 or not uber.is_permanent(exc):
                raise
            # Uber refused the window itself: the plain quote still prices it.
            log.warning("uber_quote_window_refused", outlet=outlet.code, error=str(exc))
            return await ask({"pickup_ready_at": window["pickup_ready_at"]}), ""
    except IntegrationError as exc:
        log.error("uber_quote_failed", outlet=outlet.code, error=str(exc))
        return None, UNDELIVERABLE if uber.is_undeliverable(exc) else UNAVAILABLE
    except ConfigurationError as exc:
        # Unconfigured is a kind of unreachable as far as the caller is
        # concerned. Raising here would surface as a 500 on the web page
        # rather than the "we could not calculate delivery" path.
        log.error("uber_not_configured", outlet=outlet.code, error=str(exc))
        return None, UNAVAILABLE


def format_summary(priced: PricedOrder, *, outlet_name: str,
                   slot_label: str) -> str:
    """The order summary shown before payment (spec step 14)."""
    symbol = {"USD": "$", "INR": "₹", "EUR": "€", "GBP": "£"}.get(
        priced.currency.upper(), settings.currency_symbol
    )
    lines = ["*Your order*", ""]
    for line in priced.lines:
        lines.append(f"{line.quantity} x {line.label} - {symbol}{line.line_total}")

    lines.append("")
    lines.append(f"Subtotal: {symbol}{priced.dish_total}")
    if priced.delivery_fee > 0:
        lines.append(f"Delivery: {symbol}{priced.delivery_fee}")
    if priced.extra_fees > 0:
        lines.append(f"Taxes and fees: {symbol}{priced.extra_fees}")
    if priced.tax > 0:
        lines.append(f"Tax: {symbol}{priced.tax}")
    if priced.discount > 0:
        lines.append(f"Coupon {priced.promo_code}: -{symbol}{priced.discount}")
    if priced.loyalty_discount > 0:
        lines.append(f"Loyalty ({priced.loyalty_points} points): -{symbol}{priced.loyalty_discount}")
    lines.append(f"*Total: {symbol}{priced.total}*")
    if priced.discount > 0:
        lines.append(f"You save {symbol}{priced.discount} on this order!")
    lines.append("")
    lines.append(f"From: {outlet_name}")
    lines.append(f"Delivery slot: {slot_label}")
    return "\n".join(lines)
