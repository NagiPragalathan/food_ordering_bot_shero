"""The party page and the pay page.

    GET  /party/<token>                the page: event, location, menu, cart, review
    GET  /party/<token>/menu           the party menu, grouped
    POST /party/<token>/event          event type, date, guests, serving time
    POST /party/<token>/location       PIN code and address: is it in a delivery area?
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

from datetime import date, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import locale
from app.core.config import settings
from app.core.exceptions import PaymentError
from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.db.session import get_session
from app.party import config, coupons, flow, orders, payments, rules
from app.party import content as c
from app.party.config import PartyConfig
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
    cart = rules.lines(order)
    return {"cart": [{"id": line["retailer_id"], "name": line["name"],
                      "quantity": line["quantity"], "price": float(line["unit_price"]),
                      "line_total": float(line["line_total"])} for line in cart],
            "count": sum(line["quantity"] for line in cart),
            "subtotal": float(rules.subtotal(order))}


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
                  "line": orders.event_line(order)},
        "location": {"postal_code": order.postal_code or "", "address": order.address or "",
                     "serviceable": order.serviceable, "kitchen": order.outlet_name or ""},
        **cart_json(order),
        "notes": order.special_instructions or "",
        "customisation": bool(order.customisation),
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
                 "contact": _contact()})


@router.get("/{token}/menu")
async def menu_json(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    """The party menu, grouped for the page to draw at once."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    wanted = {slug.lower() for slug in cfg.cuisines}
    cuisines = []
    for cuisine in await menu_service.list_cuisines(session):
        if wanted and cuisine.slug.lower() not in wanted and cuisine.name.lower() not in wanted:
            continue
        categories = []
        for category in await menu_service.list_categories(session, cuisine.slug):
            items = await menu_service.list_items(session, cuisine.slug, category.slug)
            if items:
                categories.append({"name": category.name, "slug": category.slug, "items": [{
                    "id": item.retailer_id, "name": item.name, "price": float(item.price),
                    "pack_size": item.pack_size or "", "serves": item.serves or "",
                    "image_url": item.image_url or "",
                    "thumb_url": media_thumbs.thumb_url(item.image_url),
                    "description": item.description or "",
                } for item in items]})
        if categories:
            cuisines.append({"name": cuisine.name, "slug": cuisine.slug,
                             "categories": categories})
    return {"ok": True, "cuisines": cuisines}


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
    try:
        event_date = date.fromisoformat(str(body.get("date") or ""))
    except ValueError:
        event_date = None
    try:
        guests = int(body.get("guests"))
    except (TypeError, ValueError):
        guests = None
    serving_time = str(body.get("time") or "").strip()[:5]
    problem = rules.event_problem(cfg, event_type=event_type, event_date=event_date,
                                  guest_count=guests, serving_time=serving_time)
    if problem:
        return {"ok": False, "error": problem}
    order.event_type, order.event_date = event_type, event_date
    order.guest_count, order.serving_time = guests, serving_time
    orders.touch(order)
    await orders.event(session, order, "page", f"Event: {orders.event_line(order)}")
    await orders.move(session, order, c.LOCATION_PENDING, forward_only=True)
    return {"ok": True, "event": state(order, cfg)["event"],
            "urgent": rules.is_urgent(order, cfg)}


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

    # Where the PIN code is, for kitchens that deliver by distance. A lookup
    # that fails still leaves the kitchens that deliver by PIN code list.
    try:
        point = await kitchen_service.resolve_location(postal_code=code)
    except Exception as exc:  # noqa: BLE001
        log.warning("party_pin_lookup_failed", number=order.number, error=str(exc))
        point = None
    try:
        check = await kitchen_service.check_service(session, point, postal_code=code)
    except Exception as exc:  # noqa: BLE001 - a check that fails is a review, not an error page
        log.warning("party_location_check_failed", number=order.number, error=str(exc))
        check = None
    served = bool(check and check.is_serviceable and check.kitchen is not None)
    order.postal_code, order.address = code, address
    order.serviceable = served
    order.outlet_id = check.kitchen.id if served else None
    order.outlet_name = check.kitchen.name if served else None
    orders.touch(order)
    await orders.event(session, order, "page",
                       f"Location: {code}, " + (f"served by {order.outlet_name}" if served
                                                 else "outside the delivery areas (needs review)"))
    await orders.move(session, order, c.MENU_VIEWED, forward_only=True)
    return {"ok": True, "serviceable": served, "location": state(order, cfg)["location"]}


@router.post("/{token}/cart")
async def update_cart(token: str, request: Request,
                      session: AsyncSession = Depends(get_session)) -> dict:
    """Set one dish to an exact quantity (0 removes it). Exact rather than
    one more, so a double tap cannot add a dish twice."""
    order, cfg = await _load(session, token)
    if order is None:
        return GONE
    if not editable(order):
        return LOCKED
    body = await _body(request)
    retailer_id = str(body.get("id") or body.get("retailer_id") or "").strip()
    try:
        quantity = int(body.get("quantity"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Quantity must be a number."}
    if not retailer_id:
        return {"ok": False, "error": "No dish was given."}
    if quantity > cfg.max_item_quantity:
        return {"ok": False, "error": f"The most we can take of one dish here is "
                                      f"{cfg.max_item_quantity}. For more, talk to our team."}

    kept = [line for line in order.items or []
            if isinstance(line, dict) and line.get("retailer_id") != retailer_id]
    if quantity > 0:
        # Name and price come from the menu, never from the browser.
        item = (await menu_service.get_by_retailer_ids(session, [retailer_id])).get(retailer_id)
        if item is None:
            return {"ok": False, "error": "That dish is no longer available."}
        place = next((i for i, line in enumerate(order.items or [])
                      if isinstance(line, dict) and line.get("retailer_id") == retailer_id),
                     len(kept))
        kept.insert(place, {"retailer_id": retailer_id, "name": item.name,
                            "quantity": quantity, "unit_price": str(item.price)})
    order.items = kept
    orders.touch(order)
    if kept:
        await orders.move(session, order, c.CART, forward_only=True)
    return {"ok": True, **cart_json(order)}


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


def _ready_problem(order: PartyOrder, cfg: PartyConfig) -> str:
    """What the order still lacks before it can be analysed, or ""."""
    problem = rules.event_problem(cfg, event_type=order.event_type or "",
                                  event_date=order.event_date, guest_count=order.guest_count,
                                  serving_time=order.serving_time or "")
    if problem:
        return problem
    if not order.postal_code or not order.address:
        return "Please add the delivery location."
    if not rules.lines(order):
        return "Your cart is empty. Please add at least one dish."
    return ""


async def _reprice(session: AsyncSession, order: PartyOrder) -> list[str]:
    """The cart at today's menu prices; the names of dishes no longer on sale
    (dropped from the cart)."""
    cart = rules.lines(order)
    found = await menu_service.get_by_retailer_ids(session, [l["retailer_id"] for l in cart])
    kept, gone = [], []
    for line in cart:
        item = found.get(line["retailer_id"])
        if item is None:
            gone.append(line["name"])
            continue
        kept.append({"retailer_id": line["retailer_id"], "name": item.name,
                     "quantity": line["quantity"], "unit_price": str(item.price)})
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
        return {"ok": False, "reanalyse": True,
                "error": notice or "Your order changed since you reviewed it. Please check "
                                   "it again."}
    try:
        outcome = await flow.submitted(session, order, cfg, promotion)
    except PaymentError as exc:
        log.error("party_confirm_failed", number=order.number, error=str(exc))
        return {"ok": False, "error": "We could not start the payment just now. Nothing has "
                                      "been charged. Please try again shortly."}
    log.info("party_order_submitted", number=order.number, kind=outcome,
             total=str(order.total))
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
    order.needs_executive = False
    order.retarget_tag = None
    orders.touch(order)
    await orders.move(session, order, c.CART, "changing the order")
    return {"ok": True, "state": state(order, cfg)}
