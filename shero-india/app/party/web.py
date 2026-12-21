"""The party page and the pay page.

    GET  /party/<token>                the page: event, location, menu, cart, review
    GET  /party/<token>/menu           the party menu, grouped
    POST /party/<token>/event          event type, date, guests, serving time
    POST /party/<token>/location       PIN code, address and the map's pin: is it in a
                                       delivery area?
    GET  /party/<token>/locate         the address at the map's pin
    GET  /party/<token>/search         a typed place, as a point on the map
    POST /party/<token>/cart           one dish to an exact quantity
    POST /party/<token>/analyse        standard or bulk, and the bill
    POST /party/<token>/confirm        standard: Pay Now goes to WhatsApp;
                                       bulk: the order goes to an executive
    POST /party/<token>/reopen         change a standard order before paying

    GET  /party/pay/<token>            the pay page Pay Now opens
    POST /party/pay/<token>/go         on to Razorpay's checkout
    POST /party/pay/<token>/test-paid  a test payment (Test mode): nobody is charged
    GET  /party/pay/<token>/done       back from Razorpay

The token is the order's own random one, so a link identifies one party
order and nothing else. Every price is worked out here from the menu; the
browser only ever sends dish ids and quantities.
"""

from __future__ import annotations

import asyncio
import weakref
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import locale
from app.core.config import settings
from app.core.exceptions import PaymentError
from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.db.session import get_session
from app.integrations.geo.geocoder import GeoPoint, geocode_address, reverse_geocode
from app.party import config, coupons, flow, orders, payments, rules, sending
from app.party import content as c
from app.party import menu as party_menu
from app.party import sessions as meal_sessions
from app.party.config import PartyConfig
from app.services import delivery_address
from app.services import kitchen as kitchen_service
from app.services import media_thumbs
from app.services import menu as menu_service
from app.templating import templates

log = get_logger(__name__)
router = APIRouter(prefix="/party", tags=["party"], include_in_schema=False)

GONE = {"ok": False, "gone": True,
        "error": "This party link is no longer valid. Send Party Order on WhatsApp for a new one."}
LOCKED = {"ok": False, "locked": True,
          "error": "This party order has already been sent. Reload the page to see it."}
ADDRESS_MAX = 400
NOTES_MAX = 1000


def _root(request: Request) -> str:
    """The business's own prefix ("" or "/dst"): its pages' links keep it."""
    return request.scope.get("root_path", "")


def _contact() -> str:
    """The WhatsApp chat link (the business number), or ''."""
    number = orders.digits(str(settings.whatsapp_business_number or ""))
    return f"https://wa.me/{number}" if len(number) >= 8 else ""


def view_of(order: PartyOrder) -> str:
    """Which screen the page shows for the order as it stands."""
    if order.is_paid:
        return "confirmed"
    if order.closed_at is not None:
        return "closed"
    if order.payment_status in (payments.LINK_SENT, payments.EXPIRED):
        return "pay"
    if order.submitted_at is not None and order.order_type == rules.BULK:
        return "review"
    return "plan"


def editable(order: PartyOrder) -> bool:
    return view_of(order) == "plan"


def cart_json(order: PartyOrder) -> dict:
    """The cart for the page. `session` on a line is its meal's key; `meals`
    lists each meal (key, label, count, subtotal) when there are several,
    dishes being chosen per meal."""
    cart = rules.lines(order)
    meals = [{"key": g["key"], "label": g["label"],
              "count": sum(l["quantity"] for l in g["lines"]),
              "subtotal": float(g["subtotal"])}
             for g in rules.groups(order) if g["key"]]
    return {"cart": [{"id": line["retailer_id"], "name": line["name"],
                      "quantity": line["quantity"], "price": float(line["unit_price"]),
                      "line_total": float(line["line_total"]), "session": line["session"]}
                     for line in cart],
            "count": sum(line["quantity"] for line in cart),
            "subtotal": float(rules.subtotal(order)), "meals": meals}


def _meal_of(order: PartyOrder, body: dict) -> tuple[str | None, str]:
    """The meal a cart change is for: (key, problem). One meal or none: None."""
    meal_keys = meal_sessions.keys(order)
    if not meal_keys:
        return None, ""
    wanted = str(body.get("session") or "")
    if wanted not in meal_keys:
        return None, "Choose which meal this dish is for."
    return wanted, ""


def state(order: PartyOrder, cfg: PartyConfig) -> dict:
    """Everything the page needs to draw itself."""
    today = rules.today(cfg)
    return {
        "view": view_of(order),
        "number": order.number,
        "first": orders.first(order) if (order.customer_name or order.profile_name) else "",
        "event": {"type": order.event_type or "",
                  "date": order.event_date.isoformat() if order.event_date else "",
                  "guests": order.guest_count or "", "time": order.serving_time or "",
                  "food": order.food_preference or "",
                  "sessions": [s for s in (order.meal_sessions or []) if isinstance(s, dict)],
                  "line": orders.event_line(order)},
        "cuisines": list(order.cuisines or []),
        "location": {"postal_code": order.postal_code or "", "address": order.address or "",
                     "serviceable": order.serviceable, "kitchen": order.outlet_name or "",
                     "latitude": order.latitude, "longitude": order.longitude},
        **cart_json(order),
        "notes": order.special_instructions or "",
        "customisation": bool(order.customisation),
        "custom": orders.custom_of(order),
        "order_type": order.order_type or "",
        "reasons": list(order.bulk_reasons or []),
        "bill": bill_json(order),
        # The code they applied (checked again at Analyse and Confirm).
        "coupon_code": order.promo_code or "",
        "pay_url": f"{settings.public_base_url.rstrip('/')}/party/pay/{order.token}",
        "whatsapp_url": _contact(),
        "config": {
            "event_types": cfg.event_types,
            "min_date": today.isoformat(),
            "standard_from": rules.earliest_standard_date(cfg).isoformat(),
            "max_date": (today + timedelta(days=cfg.max_days_ahead)).isoformat(),
            "lead_days": cfg.min_lead_days,
            "max_quantity": cfg.max_item_quantity,
            "food_choices": party_menu.FOOD_CHOICES,
            "meals": list(meal_sessions.MEALS),
            "meal_times": meal_sessions.MEAL_TIMES,
            "multi_sessions": cfg.multi_sessions,
            "max_sessions": meal_sessions.MAX_SESSIONS,
            "min_guests": cfg.min_guests,
            "min_guests_text": cfg.min_guests_text(),
            "notice_text": meal_sessions.notice_text(cfg),
            "symbol": locale.symbol(),
            "postal_label": locale.postal_label(),
            "postal_digits": locale.postal_digits(),
        },
    }


def bill_json(order: PartyOrder) -> dict:
    return {"dish_total": float(order.dish_total or 0), "delivery_fee": float(order.delivery_fee or 0),
            "tax": float(order.tax or 0), "total": float(order.total or 0),
            "discount": float(order.discount or 0),
            "discount_label": f"Coupon {order.promo_code}" if order.promo_code else "Discount",
            "quoted": order.quoted_at is not None, "note": order.quote_note or ""}


def _bill(bill: rules.Totals, promotion) -> dict:
    """A bill worked out now, as Analyse shows it."""
    return {"dish_total": float(bill.dish_total), "delivery_fee": float(bill.delivery_fee),
            "tax": float(bill.tax), "total": float(bill.total),
            "discount": float(bill.discount),
            "discount_label": f"Coupon {promotion.code}" if promotion is not None else "Discount"}


CUSTOM_ITEMS_MAX, CUSTOM_NAME_MAX = 30, 80


def _custom_from(body: dict) -> dict:
    """The custom menu as the page sent it, cleaned: rows without a name are
    dropped, quantities are whole numbers (blank: not said)."""
    raw = body.get("custom") if isinstance(body.get("custom"), dict) else {}
    items = []
    for row in (raw.get("items") or [])[:CUSTOM_ITEMS_MAX]:
        if not isinstance(row, dict):
            continue
        name = " ".join(str(row.get("name") or "").split())[:CUSTOM_NAME_MAX]
        if not name:
            continue
        try:
            quantity = max(0, min(int(str(row.get("quantity") or "0").strip() or 0), 100000))
        except ValueError:
            quantity = 0
        item = {"name": name, "quantity": quantity or None}
        # The tray size (the party menu's sizes, or their own words) and,
        # when the event has several meals, which meal: checked in _take_notes.
        size = " ".join(str(row.get("size") or "").split())[:orders.CUSTOM_SIZE_MAX]
        meal = str(row.get("session") or "")[:40]
        items.append({**item, **({"size": size} if size else {}),
                      **({"session": meal} if meal else {})})
    note = str(raw.get("note") or "").replace("\r\n", "\n").strip()[:NOTES_MAX]
    # The customised quote's additional details: dietary and cuisine
    # preference, and whether they picked suggested items or typed their own.
    return orders.clean_custom_extras(raw, {"items": items, "note": note})


async def _kinds(session: AsyncSession, ids: list[str]) -> dict[str, str]:
    """Each cart id's kind of dish (party/menu.py VEG / NON_VEG / SIDE)."""
    party = await party_menu.load(session)
    found = {}
    if party.active:
        for retailer_id in ids:
            hit = party.find(retailer_id)
            if hit is not None:
                found[retailer_id] = hit[0].kind
        return found
    # The everyday menu: as the page's menu judges it, by name and section.
    from app.db.models import Category, MenuItem

    rows = await session.execute(
        select(MenuItem.retailer_id, MenuItem.name, Category.name)
        .join(Category, MenuItem.category_id == Category.id)
        .where(MenuItem.retailer_id.in_([i for i in ids if i])))
    for retailer_id, name, category in rows.all():
        found[retailer_id] = party_menu.guess_food(name, category)
    return found


async def _drop_unwanted_food(session: AsyncSession, order: PartyOrder) -> list[str]:
    """Take out of the cart what the food choice does not show (a chicken
    dish once they chose Veg); the names taken out."""
    cart = [line for line in order.items or [] if isinstance(line, dict)]
    if not order.food_preference or not cart:
        return []
    kinds = await _kinds(session, [line.get("retailer_id") for line in cart])
    kept, gone = [], []
    for line in cart:
        kind = kinds.get(line.get("retailer_id"))
        if kind is not None and not party_menu.shows(kind, order.food_preference):
            gone.append(str(line.get("name") or ""))
        else:
            kept.append(line)
    if gone:
        order.items = kept
    return gone


async def _load(session: AsyncSession, token: str) -> tuple[PartyOrder | None, PartyConfig]:
    return await orders.by_token(session, token), await config.load(session)


# --- the pay page (declared first: /party/pay/... must not read as a token) -----------
def _pay_page(request: Request, order: PartyOrder | None, cfg: PartyConfig | None,
              view: str, *, status: int = 200, message: str = ""):
    context = {"view": view, "message": message, "contact": _contact(), "order": order,
               "show": rules.show}
    if order is not None and cfg is not None:
        context.update(
            lines=rules.lines(order), event_line=orders.event_line(order),
            first=orders.first(order), test=payments.is_test(order, cfg),
            total=rules.show(order.total),
            paid=rules.show(order.amount_paid if order.amount_paid is not None
                              else order.total),
            page_url=f"{_root(request)}/party/{order.token}",
            go_url=f"{_root(request)}/party/pay/{order.token}/go",
            test_url=f"{_root(request)}/party/pay/{order.token}/test-paid")
    return templates.TemplateResponse(request=request, name="order/party_pay.html",
                                      status_code=status, context=context)


def _pay_view(order: PartyOrder, cfg: PartyConfig) -> str:
    if order.is_paid:
        return "paid"
    if order.closed_at is not None:
        return "closed"
    if order.payment_status == payments.EXPIRED or (
            order.payment_status == payments.LINK_SENT and not payments.link_open(order)):
        return "expired"
    if order.payment_status != payments.LINK_SENT:
        return "not_ready"
    return "pay" if payments.can_pay(order, cfg) else "unavailable"


@router.get("/keywords.json", name="party_keywords")
async def keywords(session: AsyncSession = Depends(get_session)) -> dict:
    """What starts a party order, for SMO India (shero-us
    services/party_keywords.py): it shares this WhatsApp number, answers
    every message, and stays out of these. Listed only while Party Orders
    answers everyone (Live); in Test or Off the list is empty, so SMO India
    answers as before. Keywords only: nothing about anyone. Before /{token}."""
    cfg = await config.load(session)
    live = cfg.mode == config.LIVE
    return {"live": live,
            "keywords": [{"keyword": k, "match": m} for k, m in cfg.keyword_rows] if live else []}


@router.get("/pay/{token}", response_class=HTMLResponse, name="party_pay")
async def pay_page(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    order, cfg = await _load(session, token)
    if order is None:
        return _pay_page(request, None, None, "missing", status=404)
    view = _pay_view(order, cfg)
    if view == "pay":
        await orders.event(session, order, "page", "Opened the pay page")
    return _pay_page(request, order, cfg, view)


@router.post("/pay/{token}/go", name="party_pay_go")
async def pay_go(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    order, cfg = await _load(session, token)
    if order is None:
        return _pay_page(request, None, None, "missing", status=404)
    if _pay_view(order, cfg) != "pay" or payments.is_test(order, cfg):
        return RedirectResponse(f"{_root(request)}/party/pay/{token}", status_code=303)
    try:
        url = await payments.checkout_url(session, order, cfg)
    except PaymentError as exc:
        log.error("party_pay_page_failed", number=order.number, error=str(exc))
        return _pay_page(request, order, cfg, "pay", status=502,
                         message="We couldn't open the secure checkout just now. Please try "
                                 "again in a minute, or message us on WhatsApp.")
    return RedirectResponse(url, status_code=303)


@router.post("/pay/{token}/test-paid", response_class=HTMLResponse)
async def pay_test(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    order, cfg = await _load(session, token)
    if order is None or not payments.is_test(order, cfg):
        return _pay_page(request, order, cfg, "missing", status=404)
    if _pay_view(order, cfg) == "pay":
        await payments.mark_paid(session, order, cfg, test=True)
    return RedirectResponse(f"{_root(request)}/party/pay/{token}", status_code=303)


@router.get("/pay/{token}/done", response_class=HTMLResponse)
async def pay_done(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    order, cfg = await _load(session, token)
    if order is None:
        return _pay_page(request, None, None, "missing", status=404)
    if await payments.confirm_from_return(session, order, cfg, request.query_params):
        return _pay_page(request, order, cfg, "paid")
    return _pay_page(request, order, cfg, "pending")


# --- the party page ---------------------------------------------------------------------
@router.get("/{token}", response_class=HTMLResponse, name="party_page")
async def page(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    order, cfg = await _load(session, token)
    if order is None:
        return templates.TemplateResponse(
            request=request, name="order/party.html", status_code=404,
            context={"state": None, "base": "", "contact": _contact()})
    if editable(order):
        # Opening the link is a step of the journey: the details are now what
        # is awaited (never back from a later stage).
        if await orders.move(session, order, c.DETAILS_PENDING, "opened the party page",
                             forward_only=True):
            orders.touch(order)
    return templates.TemplateResponse(
        request=request, name="order/party.html",
        context={"state": state(order, cfg), "base": f"{_root(request)}/party/{token}",
                 "contact": _contact(), "maps": await _maps(session, order)})


# Where the map opens when the order has no pin yet and there is no kitchen
# to start from: the whole country.
COUNTRY_VIEW = {"IN": (22.5, 79.0, 4), "US": (39.8, -98.6, 4)}


async def _maps(session: AsyncSession, order: PartyOrder) -> dict:
    """What the location step's map needs: the browser key (public by design,
    see google_maps_browser_key in config) and where to open."""
    if order.latitude is not None and order.longitude is not None:
        start = (order.latitude, order.longitude, 17)
    else:
        kitchen = await kitchen_service.get_kitchen(session)
        if kitchen is not None and kitchen.latitude is not None and kitchen.longitude is not None:
            start = (float(kitchen.latitude), float(kitchen.longitude), 12)
        else:
            start = COUNTRY_VIEW.get(settings.country_code.upper(), COUNTRY_VIEW["IN"])
    return {"key": settings.google_maps_browser_key,
            "start": {"lat": start[0], "lng": start[1], "zoom": start[2]},
            "country": settings.country_code.upper()}


def _dish_json(dish: party_menu.Dish) -> dict:
    """A party-menu dish for the page: its sizes are what goes in the cart
    (never its PPP)."""
    sizes = dish.on_sale()
    return {"id": dish.code, "name": dish.name, "price": float(min(s.price for s in sizes)),
            "food": dish.kind, "cuisine": dish.cuisine_shown,
            "pack_size": "", "serves": "", "image_url": dish.picture,
            "thumb_url": media_thumbs.thumb_url(dish.picture), "description": dish.description,
            "sizes": [{"id": dish.size_id(s), "label": s.label, "price": float(s.price)}
                      for s in sizes]}


@router.get("/{token}/menu")
async def menu_json(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    """The party menu, grouped for the page to draw at once: the party
    menu's dishes and sizes (party/menu.py) when there is one, otherwise the
    everyday menu's cuisines."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    party = await party_menu.load(session)
    choice = order.food_preference
    if party.active:
        # Only what their Veg / Non-veg / Both choice shows (the cart holds
        # nothing else either: _set_quantity).
        categories = []
        for index, (name, dishes) in enumerate(party.categories(), start=1):
            items = [_dish_json(dish) for dish in dishes if party_menu.shows(dish.kind, choice)]
            if items:
                categories.append({"name": name, "slug": party_menu.slug(name)
                                   or f"section-{index}", "items": items,
                                   # Only rice, breads, sides and desserts.
                                   "sides": all(i["food"] == party_menu.SIDE for i in items)})
        if choice == party_menu.NON_VEG:
            # Non-veg: their dishes first, then the veg rice, breads, sides
            # and desserts to go with them, under their own heading.
            categories.sort(key=lambda cat: cat["sides"])
        return {"ok": True, "sized": True, "food": choice or "",
                "cuisine_choices": party.cuisines(),
                "cuisines": [{"name": "Party menu", "slug": "party", "categories": categories}]}
    wanted = {slug.lower() for slug in cfg.cuisines}
    cuisines = []
    for cuisine in await menu_service.list_cuisines(session):
        if wanted and cuisine.slug.lower() not in wanted and cuisine.name.lower() not in wanted:
            continue
        categories = []
        for category in await menu_service.list_categories(session, cuisine.slug):
            items = await menu_service.list_items(session, cuisine.slug, category.slug)
            if items:
                shown = [item for item in items if party_menu.shows(
                    party_menu.guess_food(item.name, category.name), choice)]
                if not shown:
                    continue
                categories.append({"name": category.name, "slug": category.slug,
                                   "sides": all(party_menu.guess_food(item.name, category.name)
                                                == party_menu.SIDE for item in shown),
                                   "items": [{
                    "id": item.retailer_id, "name": item.name, "price": float(item.price),
                    "food": party_menu.guess_food(item.name, category.name),
                    "cuisine": cuisine.name,
                    "pack_size": item.pack_size or "", "serves": item.serves or "",
                    "image_url": item.image_url or "",
                    "thumb_url": media_thumbs.thumb_url(item.image_url),
                    "description": item.description or "",
                } for item in shown]})
        if categories:
            cuisines.append({"name": cuisine.name, "slug": cuisine.slug,
                             "categories": categories})
    return {"ok": True, "food": choice or "", "cuisines": cuisines,
            "cuisine_choices": [c["name"] for c in cuisines] if len(cuisines) > 1 else []}


@router.get("/{token}/locate")
async def locate(token: str, lat: float, lng: float,
                 session: AsyncSession = Depends(get_session)) -> dict:
    """The address and PIN code at the map's pin, to fill the form.

    Through the server, not the browser: the geocoding key never reaches the
    page, and OpenStreetMap's one-identified-caller rule is kept."""
    order, _ = await _load(session, token)
    if order is None:
        return GONE
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return {"ok": False, "error": "That is not a place on the map."}
    try:
        point = await reverse_geocode(lat, lng)
    except Exception as exc:  # noqa: BLE001 - the address can still be typed
        log.warning("party_locate_failed", number=order.number, error=str(exc))
        point = None
    if point is None:
        return {"ok": False, "error": "We could not find an address there. Please type it."}
    return {"ok": True, "address": point.address_line or point.street or point.formatted_address,
            "postal_code": point.postal_code, "city": point.city}


@router.get("/{token}/search")
async def search(token: str, q: str = "",
                 session: AsyncSession = Depends(get_session)) -> dict:
    """A typed place (a hall, a street, an area) as a point on the map."""
    order, _ = await _load(session, token)
    if order is None:
        return GONE
    query = " ".join(q.split())[:200]
    if len(query) < 3:
        return {"ok": False, "error": "Type a little more: the hall or street, and the area."}
    try:
        point = await geocode_address(query)
    except Exception as exc:  # noqa: BLE001
        log.warning("party_search_failed", number=order.number, error=str(exc))
        point = None
    if point is None:
        return {"ok": False, "error": "We could not find that place. Try adding the area or "
                                      "city, or move the map."}
    code = point.postal_code
    if not code:
        # A hall or a park is found without its PIN code by some map services:
        # the spot itself has one.
        try:
            there = await reverse_geocode(point.latitude, point.longitude)
            code = there.postal_code if there is not None else ""
        except Exception as exc:  # noqa: BLE001 - the PIN code can still be typed
            log.warning("party_search_pin_code_failed", number=order.number, error=str(exc))
    return {"ok": True, "lat": point.latitude, "lng": point.longitude,
            "address": point.address_line or point.street or point.formatted_address,
            "postal_code": code or ""}


def _coordinate(raw, limit: float) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if -limit <= value <= limit else None


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


@router.post("/{token}/event")
async def save_event(token: str, request: Request,
                     session: AsyncSession = Depends(get_session)) -> dict:
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    if not editable(order):
        return LOCKED
    body = await _body(request)
    event_type = " ".join(str(body.get("type") or "").split())[:60]
    food = str(body.get("food") or "").strip().lower()
    raw = body.get("sessions")
    if raw is None and body.get("date"):
        # An older page: one date, time and guests.
        raw = [{"meal": body.get("meal") or "Party", "date": body.get("date"),
                "time": body.get("time"), "guests": body.get("guests")}]
    if not event_type:
        return {"ok": False, "error": "Please choose the type of event.", "field": "type"}
    if food not in party_menu.FOOD_CHOICES:
        return {"ok": False, "error": "Please choose Veg, Non-veg or Both.", "field": "food"}
    if isinstance(raw, list) and len(raw) > 1 and not cfg.multi_sessions:
        raw = raw[:1]
    made, problem = meal_sessions.clean(cfg, raw)
    if problem:
        # Too few guests: the page shows it in a popup, not under the form.
        few = problem == cfg.min_guests_text()
        return {"ok": False, "error": problem, "field": "guests" if few else "sessions"}
    order.event_type, order.food_preference = event_type, food
    meal_sessions.apply(order, made)
    removed = await _drop_unwanted_food(session, order)
    orders.touch(order)
    await orders.event(session, order, "page", f"Event: {orders.event_line(order)}")
    # The first question on the page: order from the menu, or a customised
    # quote (Anand, 17 Dec 2026: "custom should come in the front itself").
    if "quote" in body and bool(body.get("quote")) != bool(order.customisation):
        order.customisation = bool(body.get("quote"))
        await orders.event(session, order, "page", "Chose: " + (
            "a customised quote" if order.customisation else "order from the menu"))
    if removed:
        await orders.event(session, order, "page", "Taken out of the cart (not "
                           f"{party_menu.FOOD_SHORT[food]}): " + ", ".join(removed))
    await orders.move(session, order, c.LOCATION_PENDING, forward_only=True)
    return {"ok": True, "event": state(order, cfg)["event"], "removed": removed,
            **cart_json(order), "urgent": rules.is_urgent(order, cfg)}



@router.post("/{token}/cuisines")
async def save_cuisines(token: str, request: Request,
                        session: AsyncSession = Depends(get_session)) -> dict:
    """The cuisines they want before the menu (none: all of them). The menu
    lists only those cuisines' dishes; the cart keeps what is already in it."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    if not editable(order):
        return LOCKED
    body = await _body(request)
    party = await party_menu.load(session)
    offered = party.cuisines() if party.active else [
        cuisine.name for cuisine in await menu_service.list_cuisines(session)]
    wanted = [name for name in offered
              if name in {str(n) for n in (body.get("cuisines") or [])}]
    order.cuisines = wanted
    orders.touch(order)
    await orders.event(session, order, "page", "Cuisines: " + (", ".join(wanted) or "all"))
    return {"ok": True, "cuisines": wanted}


@router.post("/{token}/location")
async def save_location(token: str, request: Request,
                        session: AsyncSession = Depends(get_session)) -> dict:
    """The PIN code and address: checked against every kitchen's delivery
    area. Outside them is not a refusal: the order can still be planned, and
    goes to an executive to review."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    if not editable(order):
        return LOCKED
    body = await _body(request)
    digits = locale.postal_digits()
    code = "".join(ch for ch in str(body.get("postal_code") or "") if ch.isalnum()).upper()
    if len(code) != digits or (digits == 6 and not code.isdigit()):
        return {"ok": False, "error": f"Please enter your {digits}-digit {locale.postal_label()}."}
    address = " ".join(str(body.get("address") or "").split())[:ADDRESS_MAX]
    if len(address) < 6:
        return {"ok": False, "error": "Please enter the delivery address (house, street, area)."}

    # The map's pin is exact, so it is what kitchens that deliver by distance
    # are measured from - when it marks the address given. A pin somewhere
    # else is set aside for the typed address or its PIN code. A lookup that
    # fails still leaves the kitchens that deliver by PIN code list.
    latitude = _coordinate(body.get("latitude"), 90)
    longitude = _coordinate(body.get("longitude"), 180)
    if latitude is None or longitude is None:
        latitude = longitude = None
    try:
        if latitude is not None:
            point = await delivery_address.locate(street=address, postal_code=code,
                                                  latitude=latitude, longitude=longitude)
        else:
            point = await kitchen_service.resolve_location(postal_code=code)
    except Exception as exc:  # noqa: BLE001
        log.warning("party_pin_lookup_failed", number=order.number, error=str(exc))
        # The address could not be looked up to check the pin against: the
        # pin is still where the customer says the door is.
        point = (GeoPoint(latitude=latitude, longitude=longitude, postal_code=code, source="pin")
                 if latitude is not None else None)
    pin_kept = point is not None and point.source == "pin"
    try:
        check = await kitchen_service.check_service(session, point, postal_code=code)
    except Exception as exc:  # noqa: BLE001 - a check that fails is a review, not an error page
        log.warning("party_location_check_failed", number=order.number, error=str(exc))
        check = None
    served = bool(check and check.is_serviceable and check.kitchen is not None)
    order.postal_code, order.address = code, address
    order.latitude = latitude if pin_kept else None
    order.longitude = longitude if pin_kept else None
    order.serviceable = served
    order.outlet_id = check.kitchen.id if served else None
    order.outlet_name = check.kitchen.name if served else None
    orders.touch(order)
    await orders.event(session, order, "page",
                       f"Location: {code}" + (" (pin on the map)" if pin_kept else "") + ", "
                       + (f"served by {order.outlet_name}" if served
                          else "outside the delivery areas (needs review)"))
    await orders.move(session, order, c.MENU_VIEWED, forward_only=True)
    await _location_review(session, order, cfg, served)
    return {"ok": True, "serviceable": served, "location": state(order, cfg)["location"]}


NOT_SERVED = "Location not delivered to"


async def _location_review(session: AsyncSession, order: PartyOrder, cfg: PartyConfig,
                           served: bool) -> None:
    """The flow image, step 4: a PIN no kitchen delivers to goes to an
    executive at once (not only when they press Confirm), and the customer is
    told on WhatsApp; they can keep planning meanwhile. A PIN that is served
    after all closes that task."""
    if served:
        if order.needs_executive and (order.executive_reason or "").startswith(NOT_SERVED):
            await orders.resolve(session, order, "changed to an address we deliver to",
                                 by="the customer")
        return
    if await orders.need_executive(session, order,
                                   f"{NOT_SERVED}: PIN {order.postal_code}, needs review"):
        await sending.alert_team(session, order, cfg, "location not delivered to: please review")
        await sending.text(session, order,
                           c.say(cfg, "unserviceable", first=orders.first(order),
                                 pin=order.postal_code or ""), what="unserviceable")


# The cart is one list on the order: a change reads it, sets its own dish
# and writes the list back. Two changes at once (two dishes tapped within a
# moment) would each write back a list without the other's dish. So one at a
# time per order: in this process by a lock, and in the database by the
# order's row where it has row locks. Each is committed before the next reads.
_cart_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _cart_lock(token: str) -> asyncio.Lock:
    lock = _cart_locks.get(token)
    if lock is None:
        lock = _cart_locks[token] = asyncio.Lock()
    return lock


@router.post("/{token}/cart")
async def update_cart(token: str, request: Request,
                      session: AsyncSession = Depends(get_session)) -> dict:
    """Set one dish to an exact quantity (0 removes it). Exact rather than
    one more, so a double tap cannot add a dish twice."""
    body = await _body(request)
    async with _cart_lock(token):
        reply = await _set_quantity(session, token, body)
        await session.commit()
    return reply


async def _set_quantity(session: AsyncSession, token: str, body: dict) -> dict:
    order = await orders.by_token(session, token, lock=True)
    if order is None:
        return GONE
    cfg = await config.load(session)
    if not editable(order):
        return LOCKED
    retailer_id = str(body.get("id") or body.get("retailer_id") or "").strip()
    try:
        quantity = int(body.get("quantity"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Quantity must be a number."}
    if not retailer_id:
        return {"ok": False, "error": "No dish was given."}
    if quantity > cfg.max_item_quantity:
        return {"ok": False, "error": f"The most we can take of one dish here is "
                                      f"{cfg.max_item_quantity}. For more, talk to our team.",
                **cart_json(order)}
    meal, problem = _meal_of(order, body)
    if problem:
        return {"ok": False, "error": problem, **cart_json(order)}
    meal_sessions.settle(order)          # a dish saved without its meal: the first meal's

    # One line per dish per meal: the same dish can be in two meals.
    def same(line: dict) -> bool:
        return line.get("retailer_id") == retailer_id and (line.get("session") or None) == meal

    kept = [line for line in order.items or [] if isinstance(line, dict) and not same(line)]
    if quantity > 0:
        # Name and price come from the menu, never from the browser.
        item = (await _priced(session, [retailer_id])).get(retailer_id)
        if item is None:
            return {"ok": False, "error": "That dish is no longer available.", **cart_json(order)}
        kind = (await _kinds(session, [retailer_id])).get(retailer_id)
        if kind is not None and order.food_preference \
                and not party_menu.shows(kind, order.food_preference):
            choice = party_menu.FOOD_SHORT[order.food_preference]
            return {"ok": False, "error": f"That dish is not {choice}. To add it, change Veg / "
                                          "Non-veg on the first step.", **cart_json(order)}
        place = next((i for i, line in enumerate(order.items or [])
                      if isinstance(line, dict) and same(line)), len(kept))
        kept.insert(place, {**item, "quantity": quantity, **({"session": meal} if meal else {})})
    order.items = kept
    orders.touch(order)
    if kept:
        await orders.move(session, order, c.CART, forward_only=True)
    return {"ok": True, **cart_json(order)}


@router.post("/{token}/cart/copy")
async def copy_cart(token: str, request: Request,
                    session: AsyncSession = Depends(get_session)) -> dict:
    """"Same as the meal before": one meal's dishes and quantities, copied to
    another, in place of what that one had."""
    body = await _body(request)
    async with _cart_lock(token):
        order = await orders.by_token(session, token, lock=True)
        if order is None:
            return GONE
        if not editable(order):
            return LOCKED
        meal_keys = meal_sessions.keys(order)
        source, target = str(body.get("from") or ""), str(body.get("to") or "")
        if source not in meal_keys or target not in meal_keys or source == target:
            return {"ok": False, "error": "Choose two different meals.", **cart_json(order)}
        meal_sessions.settle(order)
        lines = [line for line in order.items or [] if isinstance(line, dict)]
        copied = [{**line, "session": target} for line in lines if line.get("session") == source]
        order.items = [line for line in lines if line.get("session") != target] + copied
        orders.touch(order)
        if copied:
            await orders.move(session, order, c.CART, forward_only=True)
        reply = {"ok": True, **cart_json(order)}
        await session.commit()
    return reply


def _amount(raw):
    """A total the page sends back, or None when it is not a number."""
    try:
        return rules.money(raw)
    except (ArithmeticError, ValueError, TypeError):
        return None


def _take_notes(order: PartyOrder, body: dict) -> None:
    if "notes" in body:
        order.special_instructions = str(body.get("notes") or "").strip()[:NOTES_MAX] or None
    if "customisation" in body:
        order.customisation = bool(body.get("customisation"))
    if "custom" in body:
        custom = orders.custom_meals(order, _custom_from(body))
        order.custom_request = custom if orders.custom_asked(custom) else None


def _ready_problem(order: PartyOrder, cfg: PartyConfig) -> str:
    """What the order still lacks before it can be analysed, or ""."""
    if not order.event_type:
        return "Please choose the type of event."
    if order.food_preference not in party_menu.FOOD_CHOICES:
        return "Please choose Veg, Non-veg or Both."
    # An order from before meal sessions: its one date, time and guests are
    # one session ("Party").
    made, problem = meal_sessions.clean(cfg, [{**s, "meal": s.get("meal") or "Party"}
                                              for s in meal_sessions.of(order)])
    if problem:
        return problem
    custom = orders.custom_of(order)
    asked = bool(order.customisation and (custom["items"] or custom["note"]))
    if order.customisation and not asked:
        return ("Please tell us what you need for your customised quote: the items and "
                "quantities, or your special requests.")
    if not order.postal_code or not order.address:
        return "Please add the delivery location."
    # Dishes of their own, not on our menu ("Can't find a dish?"): the team
    # prices them, so they count as dishes here.
    own = custom["items"]
    if not rules.lines(order) and not asked and not own:
        return "Your cart is empty. Please add at least one dish, or add your own dish."
    if not asked:
        # Several meals: each needs its own dishes (or "Same as the meal before"),
        # from our menu or of their own.
        own_meals = {i.get("session") for i in own}
        empty = [g["label"] for g in rules.groups(order)
                 if g["key"] and not g["lines"] and g["key"] not in own_meals]
        if empty:
            return f"Please choose dishes for {empty[0]}."
    return ""


async def _priced(session: AsyncSession, ids: list[str]) -> dict[str, dict]:
    """Each dish id's cart line at today's menu (its name, price and, from
    the party menu, its PPP); an id that is not on sale is left out. While
    there is a party menu (party/menu.py) its sizes are what is sold,
    otherwise the everyday menu's dishes."""
    found: dict[str, dict] = {}
    party = await party_menu.load(session)
    if party.active:
        for retailer_id in ids:
            hit = party.find(retailer_id)
            if hit is None:
                continue
            dish, size = hit
            found[retailer_id] = {"retailer_id": retailer_id, "name": dish.line_name(size),
                                  "unit_price": str(size.price)}
            if size.ppp is not None:
                found[retailer_id]["unit_ppp"] = str(size.ppp)
        return found
    for retailer_id, item in (await menu_service.get_by_retailer_ids(session, ids)).items():
        found[retailer_id] = {"retailer_id": retailer_id, "name": item.name,
                              "unit_price": str(item.price)}
    return found


async def _reprice(session: AsyncSession, order: PartyOrder) -> list[str]:
    """The cart at today's menu prices; the names of dishes no longer on sale
    (dropped from the cart)."""
    cart = rules.lines(order)
    found = await _priced(session, [l["retailer_id"] for l in cart])
    kept, gone = [], []
    for line in cart:
        item = found.get(line["retailer_id"])
        if item is None:
            gone.append(line["name"])
            continue
        kept.append({**item, "quantity": line["quantity"],
                     **({"session": line["session"]} if line.get("session") else {})})
    order.items = kept
    return gone


@router.post("/{token}/analyse")
async def analyse(token: str, request: Request,
                  session: AsyncSession = Depends(get_session)) -> dict:
    """Standard or bulk, and what a standard order comes to."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    if not editable(order):
        return LOCKED
    _take_notes(order, await _body(request))
    gone = await _reprice(session, order)
    gone += await _drop_unwanted_food(session, order)
    problem = _ready_problem(order, cfg)
    if problem:
        return {"ok": False, "error": problem, **cart_json(order)}
    reasons = rules.bulk_reasons(order, cfg)
    if not reasons and not payments.can_pay(order, cfg):
        reasons = ["online payment is not set up"]
    promotion, notice = await coupons.current(session, order)
    bill = rules.totals(order, cfg, promotion)
    orders.touch(order)
    return {"ok": True, "kind": rules.BULK if reasons else rules.STANDARD, "reasons": reasons,
            "removed": gone, **cart_json(order), "bill": _bill(bill, promotion),
            "coupon": coupons.view(promotion, bill), "coupon_notice": notice or "",
            "coupon_code": order.promo_code or ""}


# --- offers and coupon codes (the business's Offers page) -------------------------------
@router.get("/{token}/offers")
async def offers(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    """Offers this customer can use on this order, and the code they applied.
    The hints ("Add ₹500 more") use the cart as it stands; the discount
    itself is only ever worked out at Analyse and Confirm."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    promotion, notice = await coupons.current(session, order)
    bill = rules.totals(order, cfg, promotion)
    return {"ok": True, "offers": await coupons.offers(session, order),
            "applied": coupons.view(promotion, bill), "notice": notice or "",
            "coupon_code": order.promo_code or ""}


@router.post("/{token}/coupon")
async def apply_coupon(token: str, request: Request,
                       session: AsyncSession = Depends(get_session)) -> dict:
    """Check a code and keep it on the order."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    if not editable(order):
        return LOCKED
    body = await _body(request)
    try:
        promotion = await coupons.apply(session, order, body.get("code"))
    except coupons.PromoError as exc:
        return {"ok": False, "error": str(exc)}
    orders.touch(order)
    await orders.event(session, order, "page", f"Coupon applied: {promotion.code}")
    return {"ok": True, "coupon": coupons.view(promotion, rules.totals(order, cfg, promotion)),
            "coupon_code": promotion.code}


@router.post("/{token}/coupon/remove")
async def remove_coupon(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    order, _ = await _load(session, token)
    if order is None:
        return GONE
    if not editable(order):
        return LOCKED
    coupons.forget(order)
    return {"ok": True, "coupon_code": ""}


@router.post("/{token}/confirm")
async def confirm(token: str, request: Request,
                  session: AsyncSession = Depends(get_session)) -> dict:
    """Send the order: Pay Now to WhatsApp, or on to an executive for a quote."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    if not editable(order):
        return LOCKED
    body = await _body(request)
    _take_notes(order, body)
    gone = await _reprice(session, order)
    gone += await _drop_unwanted_food(session, order)
    problem = _ready_problem(order, cfg)
    if problem:
        return {"ok": False, "error": problem, **cart_json(order)}
    # The coupon is checked again, with its row locked until this order is
    # saved, so a limited code's last use cannot go to two people at once.
    promotion, notice = await coupons.current(session, order, lock=True)
    bill = rules.totals(order, cfg, promotion)
    kind = rules.BULK if rules.bulk_reasons(order, cfg) or not payments.can_pay(order, cfg) \
        else rules.STANDARD
    # They agreed to what Analyse showed them. A price, a limit or a coupon
    # that changed since (or a dish that went) is shown again before anything
    # is sent.
    if gone or notice or str(body.get("kind") or kind) != kind or (
            kind == rules.STANDARD and "total" in body
            and _amount(body.get("total")) != bill.total):
        changed = "Your order changed since you reviewed it. Please check it again."
        if gone:
            # Said by name: the dish is already out of the cart, so the next
            # check would show a smaller bill with no word of why.
            changed = ("No longer available, so taken off your order: " + ", ".join(gone[:6])
                       + ". Please check your order again.")
        return {"ok": False, "reanalyse": True, "removed": gone,
                "error": notice or changed, **cart_json(order)}
    try:
        outcome = await flow.submitted(session, order, cfg, promotion)
    except PaymentError as exc:
        log.error("party_confirm_failed", number=order.number, error=str(exc))
        return {"ok": False, "error": "We could not start the payment just now. Nothing has "
                                      "been charged. Please try again shortly."}
    log.info("party_order_submitted", number=order.number, kind=outcome,
             total=str(order.total))
    from app.services import capi
    await capi.record(session, capi.ORDER, f"party-order:{order.number}", order.ctwa_clid or "",
                      value=order.total, currency=order.currency, order_id=order.number,
                      content="Party order")
    return {"ok": True, "kind": outcome, "state": state(order, cfg)}


@router.post("/{token}/reopen")
async def reopen(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    """Change a standard order before paying: Pay Now is withdrawn and the
    page opens for editing again."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    if order.is_paid or order.closed_at is not None or order.order_type != rules.STANDARD \
            or order.payment_status not in (payments.LINK_SENT, payments.EXPIRED):
        return LOCKED
    await payments._cancel_link(order)
    order.payment_status = payments.NOT_STARTED
    order.payment_link_expires_at = None
    order.submitted_at = None
    order.order_type = None
    # The code stays applied (and is checked again); its use is given back.
    order.promotion_id, order.promo_title = None, None
    order.step = c.ON_PAGE
    if not (order.executive_reason or "").startswith(flow.ASKED_FOR_TEAM):
        # A task the bot raised (the link expired, no response) is settled by
        # their change, and the bot answers this chat again. A customer who
        # asked for a person keeps that person.
        order.with_team = False
        await orders.resolve(session, order, "changed the order on the page", by="the customer")
    order.retarget_tag = None
    orders.touch(order)
    await orders.move(session, order, c.CART, "changing the order")
    return {"ok": True, "state": state(order, cfg)}
