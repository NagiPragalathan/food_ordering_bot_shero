"""The web ordering page: browse, cart, address, slot, summary, pay.

A WhatsApp list holds ten rows, which makes a 287-dish menu a paging exercise
rather than a menu. So the bot sends a link instead: the customer picks dishes
on a real page, confirms an address and a slot, sees the quote, and the
payment link is sent back to WhatsApp - the spec's step 15, unchanged.

Every route re-reads the token, so the page holds no authority of its own, and
every price is recalculated server-side from the menu. The browser's cart is
a list of retailer ids and quantities; nothing it claims about money is
trusted. A coupon is the same: the page sends a code, the server checks it
(services/promotions.py), keeps it on the conversation with the cart, and
works out the discount itself at quote and again at confirm.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (BotFlowError, ConfigurationError,
                                 IntegrationError, PaymentError)
from app.core import locale, tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import ConversationStep, Customer, DeliverySlot, LeadStage, OrderStage
from app.db.session import get_session
from app.services import addresses, crm_sync, delivery_address, guest_links, media_thumbs
from app.services import cart as cart_service
from app.services import kitchen as kitchen_service
from app.services import menu as menu_service
from app.services import (order_changes, order_link, orders, out_of_area, payments,
                          loyalty, pricing, promotions, slots)
from app.services.kitchen import ServiceCheck
from app.integrations.geo.geocoder import GeoPoint
from app.templating import templates

log = get_logger(__name__)
# The page's date picker: this many days from the earliest bookable time
# (slots.earliest_bookable), and at most this many slots in all.
WEB_DAYS_AHEAD = 7
SLOT_GONE = ("That delivery time is no longer available - it may now be less than "
             "24 hours away. Please check delivery again and pick another time.")
# Orders for now (DST India): a time can only have passed, not come too close.
SLOT_GONE_NOW = ("That delivery time is no longer available. Please check delivery "
                 "again and pick another time.")
# "Now" chosen, but the kitchen can no longer deliver now.
NOW_GONE = ("Sorry, we can't deliver right now - the kitchen is closing or fully "
            "booked for now. Please check delivery again and pick a later time.")
WEB_MAX_SLOTS = 300

router = APIRouter(prefix="/order", tags=["ordering"])

# Shown when an upstream we depend on is unconfigured or down. It names
# nothing internal: the detail goes to the log, not the customer.
# Uber will not deliver to the address from the kitchen: beyond its radius
# (10 miles on this account), or a place it cannot find.
OUT_OF_RANGE = ("Sorry, our delivery partner can't deliver to this address from our "
                "kitchen - it is outside our delivery area. Please choose another address.")
UPSTREAM_DOWN = ("We could not work out the delivery charge just now. "
                 "Please try again shortly, or message us on WhatsApp.")
PAYMENT_DOWN = ("We could not start the payment just now. Nothing has been "
                "charged - please try again shortly.")
COUPON_CHANGED = ("Your coupon changed since you saw the total. Please check "
                  "the updated total and confirm again.")


async def _customer(session: AsyncSession, token: str) -> Customer | None:
    return await order_link.customer_for_token(session, token)


def _expired(request: Request) -> HTMLResponse:
    """Shown when a link is old or tampered with."""
    return templates.TemplateResponse(request, "order/expired.html", {
        "new_link_url": order_link.new_link_whatsapp_url(),
    }, status_code=410)


@router.get("/{token}", response_class=HTMLResponse)
async def storefront(request: Request, token: str,
                     session: AsyncSession = Depends(get_session)):
    """The menu page. Everything after this is JSON."""
    return await _page(request, token, session, "order/index.html")


@router.get("/{token}/location", response_class=HTMLResponse)
async def location_page(request: Request, token: str,
                        session: AsyncSession = Depends(get_session)):
    """Address-only page for the order summary's Update location button.

    The dishes stay; the customer picks an address, a time and confirms, on
    the same JSON routes the menu page uses.
    """
    return await _page(request, token, session, "order/location.html")


async def _page(request: Request, token: str, session: AsyncSession,
                template: str) -> HTMLResponse:
    customer = await _customer(session, token)
    if customer is None:
        # S&S USA's customer on SMO US's View Menu button: its own menu page.
        guest = await guest_links.owner_of_customer(order_link.read_token(token))
        if guest is not None:
            return guest_links.send_on(request, guest)
        return _expired(request)

    kitchen = await kitchen_service.kitchen_for(session, customer)
    return templates.TemplateResponse(request, template, {
        "token": token,
        "customer": customer,
        "kitchen": kitchen,
        # The business's own terms: $ / ZIP code / miles for Shero US,
        # ₹ / PIN code / km for DST India (app/core/locale.py).
        "currency_symbol": locale.symbol(),
        "postal_label": locale.postal_label(),
        "postal_short": locale.postal_short(),
        "postal_digits": locale.postal_digits(),
        "distance_unit": locale.distance_unit(),
        # Public by design; see google_maps_browser_key in config.
        "maps_browser_key": settings.google_maps_browser_key,
    })


@router.get("/{token}/loyalty")
async def loyalty_json(token: str, session: AsyncSession = Depends(get_session)):
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()
    info = await loyalty.overview(session, customer.id)
    info["entries"] = [{"kind": e.kind, "points": e.points,
                         "date": e.created_at.isoformat()} for e in info["entries"]]
    return {"ok": True, **info}


@router.get("/{token}/menu")
async def menu_json(token: str, address: str | None = None,
                    session: AsyncSession = Depends(get_session)) -> dict:
    """The whole live menu, grouped for the page to render at once.

    In Shero POS mode, only the dishes of the open kitchens that deliver to
    the customer (`area`, see _menu_area); `address` is the saved address the
    page picked, else their default one."""
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    outlet_ids, area = await _menu_area(session, customer, address)
    cuisines = []
    for cuisine in await menu_service.list_cuisines(session, outlet_ids=outlet_ids):
        categories = []
        for category in await menu_service.list_categories(session, cuisine.slug,
                                                           outlet_ids=outlet_ids):
            items = await menu_service.list_items(session, cuisine.slug,
                                                  category.slug, outlet_ids=outlet_ids)
            if not items:
                continue
            categories.append({
                "name": category.name,
                "slug": category.slug,
                "items": [{
                    "id": item.retailer_id,
                    "name": item.name,
                    "price": float(item.price),
                    "pack_size": item.pack_size or "",
                    "serves": item.serves or "",
                    # Empty for every row in the client's sheet today; the
                    # page falls back to a drawn placeholder rather than a
                    # broken image.
                    "image_url": tenants.own_path(item.image_url or ""),
                    # Card-sized copy for the list and the cart; image_url
                    # stays the full photo for the dish's own sheet.
                    "thumb_url": tenants.own_path(media_thumbs.thumb_url(item.image_url)),
                    "description": item.description or "",
                    "category": category.name,
                    "cuisine": cuisine.name,
                } for item in items],
            })
        if categories:
            cuisines.append({"name": cuisine.name, "slug": cuisine.slug,
                             "categories": categories})

    # Addresses are served by order_addresses.py, not bundled with the menu.
    data = {"ok": True, "cuisines": cuisines}
    if area is not None:
        data["area"] = area
    return data


async def _menu_area(session: AsyncSession, customer: Customer, address_id: str | None
                     ) -> tuple[list | None, dict | None]:
    """Shero POS mode: whose dishes this customer's menu shows - the open
    kitchens that deliver to their address (the one the page picked, else
    their default saved address, else where they shared their location),
    measured as checkout measures it. A closed kitchen's dishes never show.

    (None, None) off POS mode: the whole menu, as always - unless a kitchen
    has switched a dish off (Shero USA's per-kitchen switch,
    services/kitchen_dishes): then the kitchens that deliver there, so a dish
    off at all of them is not shown; no `area` bar. A place that cannot be
    found shows every open kitchen's dishes (None, with `area.known` False):
    checkout still checks the address and the dishes."""
    from app.pos import live as pos_live
    from app.services import kitchen_dishes

    pos_mode = pos_live.enabled()
    if not pos_mode and not await kitchen_dishes.any_off(session):
        return None, None
    where = None
    if address_id:
        try:
            where = await addresses.get_owned(session, customer, address_id)
        except addresses.AddressError:
            where = None
    if where is None:
        where = await addresses.default_for(session, customer)

    point, postal = None, ""
    try:
        if where is not None:
            postal = where.postal_code or ""
            point = await delivery_address.locate(
                street=where.address_line1, postal_code=postal,
                latitude=where.latitude, longitude=where.longitude)
        elif customer.latitude is not None and customer.longitude is not None:
            postal = customer.postal_code or ""
            point = GeoPoint(latitude=float(customer.latitude),
                             longitude=float(customer.longitude), postal_code=postal)
    except Exception as exc:   # the geocoder: never a reason for no menu
        log.warning("menu_area_unlocated", error=str(exc)[:200])
        point = None

    area = {
        "address_id": str(where.id) if where is not None else None,
        "label": (where.label or "Address") if where is not None else
                 ("Your location" if point is not None else ""),
        "line": out_of_area.address_line(where) if where is not None else "",
        "known": point is not None,
        "kitchens": 0,
    }
    if point is None:
        return None, (area if pos_mode else None)
    if not pos_mode:
        kitchens = await kitchen_service.kitchens_for(session, point, postal)
        return ([k.id for k in kitchens] or None), None
    kitchens = await pos_live.kitchens_for(session, point, postal)
    area["kitchens"] = len(kitchens)
    return [k.id for k in kitchens], area


@router.get("/{token}/cart")
async def read_cart(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    """The saved cart, so reopening the link picks up where it left off."""
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    _, lines = await cart_service.for_customer(session, customer)
    return _cart_response(lines)


@router.post("/{token}/cart")
async def update_cart(request: Request, token: str,
                      session: AsyncSession = Depends(get_session)) -> dict:
    """Set one dish to an exact quantity. 0 removes it.

    Exact rather than incremental so a double-tap or a retried request cannot
    quietly add a dish twice.
    """
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    body = await request.json()
    retailer_id = str(body.get("retailer_id") or "").strip()
    if not retailer_id:
        return {"ok": False, "error": "No dish was given."}

    try:
        quantity = int(body.get("quantity"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Quantity must be a number."}

    conversation, _ = await cart_service.for_customer(session, customer)

    if quantity <= 0:
        lines = cart_service.set_quantity(conversation, retailer_id=retailer_id,
                                          name="", price="0", quantity=0)
        return _cart_response(lines)

    # Name and price come from the menu, never from the browser. The lookup
    # excludes unavailable dishes, so this also stops one being re-added
    # after the kitchen hides it.
    found = await menu_service.get_by_retailer_ids(session, [retailer_id])
    item = found.get(retailer_id)
    if item is None:
        return {"ok": False, "error": "That dish is no longer available."}

    lines = cart_service.set_quantity(conversation, retailer_id=retailer_id,
                                      name=item.name, price=item.price,
                                      quantity=quantity)
    crm_sync.note_passed(customer, LeadStage.CUISINE_SELECTED)
    await crm_sync.advance_stage(customer, LeadStage.CART_CREATED, forward_only=True)
    await _note_cuisine(session, customer, retailer_id)
    return _cart_response(lines)


@router.post("/{token}/cart/clear")
async def clear_cart(token: str,
                     session: AsyncSession = Depends(get_session)) -> dict:
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    conversation, _ = await cart_service.for_customer(session, customer)
    cart_service.clear(conversation)
    return _cart_response([])


async def _note_cuisine(session: AsyncSession, customer: Customer,
                        retailer_id: str) -> None:
    """The web menu has no cuisine step, so the dishes say which it is.

    Written to Zoho only when it changes, not on every tap of +.
    """
    cuisine = await menu_service.cuisine_slug_for(session, retailer_id)
    if cuisine and cuisine != customer.cuisine_preference:
        customer.cuisine_preference = cuisine
        await crm_sync.push_details(customer, cuisine=cuisine)


def _cart_response(lines: list[dict]) -> dict:
    return {
        "ok": True,
        "cart": lines,
        "count": cart_service.item_count(lines),
        "subtotal": float(cart_service.subtotal(lines)),
    }


@router.get("/{token}/offers")
async def offers(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    """Offers this customer can use, and the code they have applied.

    Eligibility hints ("Add $4 more") use the cart as it stands; the real
    discount is only ever worked out at quote and confirm.
    """
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    conversation, lines = await cart_service.for_customer(session, customer)
    kitchen = await kitchen_service.kitchen_for(session, customer)
    subtotal = cart_service.subtotal(lines)
    promotion, notice = await promotions.stored_promotion(
        session, conversation, customer=customer, outlet=kitchen)
    return {
        "ok": True,
        "offers": await promotions.offers_for(session, customer, outlet=kitchen,
                                              dish_total=subtotal),
        "applied": promotions.public(promotion, dish_total=subtotal) if promotion else None,
        "notice": notice,
    }


@router.post("/{token}/coupon")
async def apply_coupon(request: Request, token: str,
                       session: AsyncSession = Depends(get_session)) -> dict:
    """Check a code and keep it for this customer's order.

    A code the cart is not big enough for yet is still kept, with a hint: it
    starts working as soon as the cart qualifies.
    """
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    body = await request.json()
    conversation, lines = await cart_service.for_customer(session, customer)
    kitchen = await kitchen_service.kitchen_for(session, customer)
    try:
        promotion = await promotions.resolve(session, body.get("code"),
                                             customer=customer, outlet=kitchen)
    except promotions.PromoError as exc:
        log.info("coupon_rejected", customer_id=str(customer.id),
                 code=promotions.normalize_code(body.get("code")), reason=str(exc))
        return {"ok": False, "error": str(exc)}

    promotions.remember(conversation, promotion.code)
    log.info("coupon_applied", customer_id=str(customer.id), code=promotion.code)
    return {"ok": True,
            "coupon": promotions.public(promotion,
                                        dish_total=cart_service.subtotal(lines))}


@router.post("/{token}/coupon/remove")
async def remove_coupon(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    conversation, _ = await cart_service.for_customer(session, customer)
    promotions.forget(conversation)
    return {"ok": True}


@router.post("/{token}/address")
async def check_address(request: Request, token: str,
                        session: AsyncSession = Depends(get_session)) -> dict:
    """Serviceability check, then the bookable slots (spec steps 10 and 13)."""
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    body = await request.json()
    try:
        address = await addresses.get_owned(session, customer, body.get("address_id"))
        addresses.require_pin(address)
    except addresses.AddressError as exc:
        return {"ok": False, "error": str(exc)}

    _, stored = await cart_service.for_customer(session, customer)
    # A dish cooked to order (a PREORDER_CUISINES tab) puts the whole order on
    # the day's notice: no "Now", and only slots that far ahead.
    cooked_to_order = await slots.for_cart(session, _dishes(_clean_cart(stored)))
    check, point = await _serving(session, address, _dishes(_clean_cart(stored)))
    if not check.is_serviceable:
        return await _refuse(customer, address, check)

    # The nearest kitchen that delivers to this address cooks the order.
    kitchen = check.kitchen
    if kitchen is None:
        return {"ok": False, "error": "No kitchen is configured yet."}

    # A week to choose from on the page (the chat offers a short list).
    tz = slots.outlet_tz(kitchen)
    available = await slots.list_available_slots(
        session, kitchen, days_ahead=WEB_DAYS_AHEAD, limit=WEB_MAX_SLOTS)
    if not available:
        return {"ok": False, "error": "There are no delivery slots available "
                                      "right now. Please try again later."}

    # Remember the address so the bot does not re-ask on WhatsApp, and so it
    # is the one pre-selected next time.
    await addresses.use_for_order(session, customer, address)
    if point is not None:
        customer.latitude, customer.longitude = point.latitude, point.longitude
    # As the chat flow does: the admin's Push to Zoho reads these from here.
    customer.preferred_outlet_id = kitchen.id
    if check.distance_km is not None:
        customer.distance_km = check.distance_km

    await crm_sync.advance_stage(customer, LeadStage.OUTLET_SELECTED, forward_only=True)
    await crm_sync.push_details(
        customer, **addresses.crm_details(address), outlet_name=kitchen.name,
        distance_km=check.distance_km,
    )

    return {
        "ok": True,
        "serviceable": True,
        "distance_km": check.distance_km,
        "slots": [_slot_json(s, tz) for s in available],
        # Orders for now (DST India): "Now, about 45 min" or a later time.
        "instant": slots.instant(),
        "lead_minutes": settings.instant_lead_minutes if slots.instant() else None,
        # Otherwise "Orders need 24 hours' notice", with the first moment that allows.
        "lead_hours": None if slots.lead_in_minutes() else settings.slot_min_lead_hours,
        "earliest": _when(slots.earliest_bookable(), tz),
        # Why this order is not offered "Now" where others are.
        "cooked_to_order": cooked_to_order,
        # A dish delivered at set times only (FIXED_SLOTS): only those are listed.
        "fixed_times": slots.fixed_times(),
    }


def _slot_json(option: slots.SlotOption, tz) -> dict:
    """One slot for the page's date picker: its day, and its time on that day
    ("Now" for the window an order for now goes in)."""
    start, end = option.starts_at.astimezone(tz), option.ends_at.astimezone(tz)
    if option.now:
        # Its day is today's, even when the window began before midnight.
        start = datetime.now(timezone.utc).astimezone(tz)
    return {
        "id": option.slot_id,
        "label": option.label,
        "date": start.strftime("%Y-%m-%d"),
        "weekday": start.strftime("%a"),
        "day": start.strftime("%d").lstrip("0"),
        "month": start.strftime("%b"),
        "time": "Now" if option.now else f"{_clock(start)} - {_clock(end)}",
        "now": option.now,
        "remaining": option.remaining,
    }


def _clock(moment) -> str:
    return moment.strftime("%I:%M %p").lstrip("0")


def _when(moment, tz) -> str:
    local = moment.astimezone(tz)
    return f"{local.strftime('%a %d %b')}, {_clock(local)}"


async def _serving(session: AsyncSession, address, dishes: list[str] | None = None
                   ) -> tuple[ServiceCheck, GeoPoint | None]:
    """Which kitchen delivers to this address, measured from the address itself
    against every active kitchen; the nearest one in range wins.

    Run at every step that uses the address - check, quote and confirm - so
    an address switched after a good one was checked cannot reach payment.
    The typed street and ZIP decide where that is; a map pin counts only when
    it sits at them (delivery_address.locate). `dishes`, the cart: in Shero
    POS mode only a kitchen that has them all can take the order.
    """
    point = await delivery_address.locate(
        street=address.address_line1,
        postal_code=address.postal_code,
        latitude=address.latitude,
        longitude=address.longitude,
    )
    check = await kitchen_service.check_service(session, point, require_capacity=True,
                                               postal_code=address.postal_code, dishes=dishes)
    return check, point


async def _refuse(customer: Customer, address, check: ServiceCheck) -> dict:
    """No kitchen delivers there: say so on the page, and (at most once a day)
    on WhatsApp too. No kitchen set up at all is our problem, not the area."""
    if not check.kitchen_name:
        return {"ok": False, "error": check.reason or "No kitchen is configured yet."}
    where = out_of_area.address_line(address)
    await crm_sync.advance_stage(customer, LeadStage.NOT_SERVICEABLE)
    notified = await out_of_area.notify(customer, where)
    return {"ok": False, "serviceable": False,
            "error": out_of_area.page_message(check, where),
            # Drawn as a panel in the address sheet rather than a toast.
            "out_of_area": out_of_area.details(check, where, notified=notified)}


def _wants_now(body: dict) -> bool:
    """The customer chose "Now" (only where orders are taken for now)."""
    return bool(body.get("now")) and slots.instant()


def _slot_gone(body: dict) -> str:
    if _wants_now(body):
        return NOW_GONE
    return SLOT_GONE_NOW if slots.lead_in_minutes() else SLOT_GONE


def _slot_label(slot: DeliverySlot, kitchen, body: dict) -> str:
    """How the order's delivery time is shown from here on."""
    tz = slots.outlet_tz(kitchen)
    return slots.now_label(tz) if _wants_now(body) else slot.label(tz)


async def _kitchen_slot(session: AsyncSession, kitchen, slot_id, *,
                        now: bool = False) -> DeliverySlot | None:
    """The chosen slot, if it is still one the customer may book: this
    kitchen's (a slot listed for a different address, and so maybe another
    kitchen, is refused), and still bookable - a page left open would
    otherwise let a slot that has since come too close through.

    "Now" (`now`, orders for now only) is looked up afresh rather than taken
    from the page: the window now goes in moves on as time passes."""
    if now and slots.instant():
        return await slots.now_slot(session, kitchen)
    try:
        slot = await slots.get_slot(session, str(slot_id or ""))
    except ValueError:
        return None
    if slot is None or slot.outlet_id != kitchen.id:
        return None
    if not slots.is_bookable(slot.starts_at, slot.ends_at):
        return None
    # A set delivery time (FIXED_SLOTS) for a cart with such a dish, and
    # only for one: the cart may have changed since the page listed slots.
    if not await slots.fits_cart(session, kitchen, slot):
        return None
    return slot


@router.post("/{token}/quote")
async def quote(request: Request, token: str,
                session: AsyncSession = Depends(get_session)) -> dict:
    """Price the cart with delivery, for the summary screen (spec step 14)."""
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    body = await request.json()
    # The cart is read from the database, not from the request: the page is
    # only a view of it, and a tab left open for an hour must not price a
    # cart the customer has since changed somewhere else.
    conversation, stored = await cart_service.for_customer(session, customer)
    cart = _clean_cart(stored)
    if not cart:
        return {"ok": False, "error": "Your cart is empty."}

    try:
        address = await addresses.get_owned(session, customer, body.get("address_id"))
        addresses.require_pin(address)
    except addresses.AddressError as exc:
        return {"ok": False, "error": str(exc)}

    await slots.for_cart(session, _dishes(cart))
    # Checked again here, on the address being priced.
    check, point = await _serving(session, address, _dishes(cart))
    if not check.is_serviceable:
        return await _refuse(customer, address, check)
    kitchen = check.kitchen
    if kitchen is None:
        return {"ok": False, "error": "No kitchen is configured yet."}

    slot = await _kitchen_slot(session, kitchen, body.get("slot_id"), now=_wants_now(body))
    if slot is None:
        return {"ok": False, "error": _slot_gone(body)}

    promotion, notice = await promotions.stored_promotion(
        session, conversation, customer=customer, outlet=kitchen)

    try:
        priced = await pricing.price_cart(
            session, cart,
            outlet=kitchen,
            dropoff_latitude=point.latitude if point else customer.latitude,
            dropoff_longitude=point.longitude if point else customer.longitude,
            dropoff_address=await _dropoff(address, kitchen),
            slot_starts_at=slots.as_utc(slot.starts_at),
            slot_ends_at=slots.as_utc(slot.ends_at),
            promotion=promotion,
            customer_id=customer.id,
            loyalty_points=body.get("loyalty_points", 0),
        )
    except BotFlowError as exc:
        # Item unavailable, no delivery quote - all carry customer-safe copy.
        return {"ok": False, "error": exc.customer_message}
    except (ConfigurationError, IntegrationError) as exc:
        # A missing Uber or Stripe credential is an operator problem, not the
        # customer's. Say so plainly here instead of returning a 500.
        log.error("web_quote_failed", error=str(exc))
        return {"ok": False, "error": UPSTREAM_DOWN}
    if priced.delivery_quote_failed:
        return _no_delivery(priced, kitchen)

    await crm_sync.advance_stage(customer, LeadStage.SLOT_SELECTED, forward_only=True)
    return {
        "ok": True,
        "lines": [{"name": line.name, "quantity": line.quantity,
                   "line_total": float(line.line_total)} for line in priced.lines],
        "dish_total": float(priced.dish_total),
        "delivery_fee": float(priced.delivery_fee),
        "extra_fees": float(priced.extra_fees),
        "tax": float(priced.tax),
        "discount": float(priced.discount),
        "loyalty": priced.loyalty_view,
        # What it would have cost without the coupon, and so the real saving.
        "total_before_discount": float(priced.total_without_coupon),
        "saving": float(priced.total_without_coupon - priced.total),
        "total": float(priced.total),
        "currency": priced.currency,
        "slot_label": _slot_label(slot, kitchen, body),
        "coupon": _coupon_view(priced),
        "coupon_notice": notice,
        "offers": await promotions.offers_for(session, customer, outlet=kitchen,
                                              dish_total=priced.dish_total),
    }


@router.post("/{token}/confirm")
async def confirm(request: Request, token: str,
                  session: AsyncSession = Depends(get_session)) -> dict:
    """Create the order, hold the slot, and send the payment link to WhatsApp."""
    customer = await _customer(session, token)
    if customer is None:
        return order_link.dead_link_response()

    body = await request.json()
    conversation, stored = await cart_service.for_customer(session, customer)
    cart = _clean_cart(stored)
    if not cart:
        return {"ok": False, "error": "Your cart is empty."}

    try:
        address = await addresses.get_owned(session, customer, body.get("address_id"))
        addresses.require_pin(address)
    except addresses.AddressError as exc:
        return {"ok": False, "error": str(exc)}

    await slots.for_cart(session, _dishes(cart))
    # Checked again here, on the address being ordered to: nothing reaches
    # payment unless a kitchen delivers to it.
    check, point = await _serving(session, address, _dishes(cart))
    if not check.is_serviceable:
        return await _refuse(customer, address, check)
    kitchen = check.kitchen
    if kitchen is None:
        return {"ok": False, "error": "No kitchen is configured yet."}

    slot = await _kitchen_slot(session, kitchen, body.get("slot_id"), now=_wants_now(body))
    if slot is None:
        return {"ok": False, "error": _slot_gone(body)}

    # Copy the chosen address onto the customer so WhatsApp and the CRM
    # agree. The contact number is their WhatsApp number, never page input.
    await addresses.use_for_order(session, customer, address)
    if point is not None:
        customer.latitude, customer.longitude = point.latitude, point.longitude
    customer.preferred_outlet_id = kitchen.id

    # The coupon is checked again, with its row locked until this order is
    # saved, so a limited code's last use cannot go to two people at once.
    promotion, notice = await promotions.stored_promotion(
        session, conversation, customer=customer, outlet=kitchen, lock=True)

    draft = None   # set once the order exists, so cleanup knows what to undo
    try:
        priced = await pricing.price_cart(
            session, cart,
            outlet=kitchen,
            dropoff_latitude=customer.latitude,
            dropoff_longitude=customer.longitude,
            dropoff_address=await _dropoff(address, kitchen),
            slot_starts_at=slots.as_utc(slot.starts_at),
            slot_ends_at=slots.as_utc(slot.ends_at),
            promotion=promotion,
            customer_id=customer.id,
            loyalty_points=body.get("loyalty_points", 0),
        )
        # No Uber price, no order: never a guessed (or zero) delivery charge.
        if priced.delivery_quote_failed:
            return _no_delivery(priced, kitchen)
        # The customer agreed to the total they were shown. If the coupon
        # stopped applying since (expired, claimed, cart changed), show them
        # the new total before anything is created.
        if "coupon_code" in body and (promotions.normalize_code(body.get("coupon_code"))
                                      != (priced.promo_code or "")):
            return {"ok": False, "requote": True, "error": notice or COUPON_CHANGED}
        if priced.loyalty_points and (str(body.get("loyalty_discount", "")) != str(priced.loyalty_discount)
                                      or str(body.get("expected_total", "")) != str(priced.total)):
            return {"ok": False, "requote": True, "error": "Your loyalty total changed. Please review it and confirm again."}
        order = await orders.create_draft_order(
            session, customer=customer, outlet=kitchen, priced=priced,
            slot_id=slot.id, slot_starts_at=slots.as_utc(slot.starts_at),
            slot_ends_at=slots.as_utc(slot.ends_at),
            slot_label=_slot_label(slot, kitchen, body),
        )
        draft = order
        await slots.hold_slot(session, slot_id=slot.id, order_id=order.id)
        # A coupon sits on one unpaid order at a time; this one replaces any
        # earlier unpaid order that carried it.
        await order_changes.release_other_promo_holds(session, order)
        # The full summary, with Change menu and Update location, goes to
        # WhatsApp; the page then hands the customer over to the chat.
        pay_url = await payments.create_payment_link(session, order, customer,
                                                     with_summary=True)
    except loyalty.LoyaltyError as exc:
        await _release(session, draft)
        return {"ok": False, "requote": True, "error": exc.customer_message}
    except BotFlowError as exc:
        await _release(session, draft)
        return {"ok": False, "error": exc.customer_message}
    except (ConfigurationError, IntegrationError) as exc:
        log.error("web_confirm_failed", error=str(exc))
        await _release(session, draft)
        return {"ok": False, "error": UPSTREAM_DOWN}
    except PaymentError as exc:
        # The order exists but has no payment link, so do not leave its slot
        # reserved against an order nobody can pay for.
        log.error("web_payment_link_failed", error=str(exc))
        await _release(session, draft)
        return {"ok": False, "error": PAYMENT_DOWN}

    # Park the WhatsApp conversation on payment so the reminder and expiry
    # jobs treat a web order exactly like one placed in chat. The cart is
    # emptied now it has become an order.
    conversation.step = ConversationStep.AWAIT_PAYMENT
    conversation.set(order_id=str(order.id))
    cart_service.clear(conversation)

    log.info("web_order_confirmed", order_number=order.order_number,
             customer_id=str(customer.id), total=str(order.total),
             coupon=order.promo_code, discount=str(order.discount))

    return {"ok": True, "order_number": order.order_number, "pay_url": pay_url,
            "whatsapp_url": order_link.whatsapp_chat_url(),
            "total": float(order.total), "discount": float(order.discount),
            "coupon": order.promo_code}


# --- helpers -----------------------------------------------------------------
def _coupon_view(priced: pricing.PricedOrder) -> dict | None:
    """The applied coupon as the summary shows it: what it took off, or why
    it has not yet."""
    promotion = priced.promotion
    if promotion is None:
        return None
    return {
        "code": promotion.code,
        "title": promotion.title,
        "headline": promotions.headline(promotion),
        "tag": promotion.tag or promotions.default_tag(promotion),
        "applied": priced.discount > 0,
        "saving": float(priced.discount),
        "message": priced.promo_problem or "",
    }


async def _release(session: AsyncSession, order) -> None:
    """Give a slot back when the order that reserved it cannot be paid for."""
    if order is None:
        return
    try:
        await loyalty.release(session, order, reason="Payment link failed")
        await slots.release_holds_for_order(session, order.id,
                                            reason="payment_link_failed")
        orders.set_stage(order, OrderStage.CANCELLED)
        await session.flush()
    except Exception:   # never mask the original failure with a cleanup one
        log.exception("web_order_cleanup_failed",
                      order_number=getattr(order, "order_number", "?"))



def _dishes(cart: list[dict]) -> list[str]:
    return [str(line.get("retailer_id")) for line in cart if line.get("retailer_id")]


def _clean_cart(raw) -> list[dict]:
    """Keep only well-formed lines; the browser can send anything."""
    if not isinstance(raw, list):
        return []
    cart = []
    for line in raw:
        if not isinstance(line, dict):
            continue
        retailer_id = str(line.get("retailer_id") or line.get("id") or "").strip()
        try:
            quantity = int(line.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        if retailer_id and 1 <= quantity <= 20:
            cart.append({"retailer_id": retailer_id, "quantity": quantity})
    return cart


async def _dropoff(address, kitchen) -> dict:
    """The address as Uber reads it - the same one the booking sends."""
    return await delivery_address.uber_dropoff(
        street=address.address_line1, unit=address.apartment_unit,
        postal_code=address.postal_code, kitchen=kitchen)


def _no_delivery(priced, kitchen) -> dict:
    """Uber gave no price: say why, and take no order."""
    log.warning("web_order_blocked_no_quote", outlet=kitchen.code,
                reason=priced.delivery_quote_error)
    if priced.delivery_quote_error == pricing.UNDELIVERABLE:
        return {"ok": False, "error": OUT_OF_RANGE}
    return {"ok": False, "error": UPSTREAM_DOWN}
