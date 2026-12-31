"""Read-only integration API: the catalogue and the orders, for a business's
own systems (DST India's CRM reads its menu, cuisines and ordered dishes here).

    GET /api/v1/kitchens                 the kitchens (outlets)
    GET /api/v1/cuisines                 cuisines and their categories
    GET /api/v1/menu                     the dishes, with cuisine, category, price
    GET /api/v1/orders                   orders with their dishes, newest first
    GET /api/v1/orders/{order_number}    one order

SMO India's own CRM also reads customers, retargeting, offers and payouts
(app/api/routes/integration_crm.py).

Lists page with ?limit= and ?offset=, or ?cursor= with the next_cursor of
the page before (the same thing, for a reader that keeps a cursor).

Each business at its own path: Shero US at /api/v1/..., DST India at
/dst/api/v1/... (the tenant middleware), each with its own database and its
own key. Authentication: the `X-Api-Key` header, that business's
INTEGRATION_API_KEY, made on its admin Settings page (Integration API card).
Without a key set the API answers 503 and gives nothing out.

Nothing here changes anything. Orders use the same order and customer shapes
the DST CRM already receives in its pushed events (services/dst_crm.py), plus
what a reader needs besides: timestamps, payment status, the kitchen's code,
each dish's cuisine and category, and the courier.
"""

from __future__ import annotations

import secrets
from datetime import date, datetime, time, timezone
from decimal import Decimal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import guards
from app.core.security import same_secret
from app.core import tenants
from app.core.config import settings
from app.db.models import Category, Cuisine, Customer, MenuItem, Order, Outlet
from app.db.session import get_session
from app.services import dst_crm

router = APIRouter(prefix="/api/v1", tags=["integration"])

MAX_LIMIT = 500
# The businesses whose key is held by their own CRM (SMO India's DST CRM):
# it also reads the dishes' PPP, and the customers, retargeting, offers and
# payouts (integration_crm.py). SMO US's key is with Shero USA.
CRM_BUSINESSES = frozenset(t.key for t in tenants.ALL if t.own_crm)


def for_own_crm() -> bool:
    return tenants.current().key in CRM_BUSINESSES


# The MCP connector (app/connector.py) calls this API inside this process for
# an admin who signed in. It says so with this header and a value made new
# each time the server starts, which never leaves the process: so the
# connector may read what a business's API key alone may not (SMO US's
# customers, nudges, offers and payouts; integration_crm.py), and nobody
# outside can.
CONNECTOR_HEADER = "x-shero-connector"
CONNECTOR_PASS = secrets.token_hex(24)


def from_connector(request: Request) -> bool:
    return same_secret(request.headers.get(CONNECTOR_HEADER), CONNECTOR_PASS)


def require_connector(request: Request) -> None:
    """This server's own MCP connector only: no API key alone opens it."""
    if not from_connector(request):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
PAYMENT_STATUSES = ("not_started", "link_sent", "paid", "failed", "expired", "refunded")


def require_api_key(request: Request, response: Response,
                    x_api_key: str | None = Header(default=None)) -> None:
    """This business's integration key, compared in constant time."""
    response.headers["Cache-Control"] = "no-store"
    key = (settings.integration_api_key or "").strip()
    if not key:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "The integration API is off: generate a key on the admin Settings page.")
    who = "api|" + guards.client_of(request)
    if guards.API_KEYS.blocked(who):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many wrong keys; wait.")
    if not x_api_key or not same_secret(x_api_key.strip(), key):
        guards.API_KEYS.failed(who)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing or wrong X-Api-Key.")


# --- helpers -------------------------------------------------------------------------
def _money(value) -> str | None:
    return None if value is None else f"{Decimal(str(value)):.2f}"


def _when(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _absolute(url: str | None) -> str | None:
    """A dish photo's full link: kept photos are /media/... at the site's root."""
    if not url:
        return None
    if url.startswith(("http://", "https://")):
        return url
    parts = urlsplit(settings.public_base_url)
    return f"{parts.scheme}://{parts.netloc}/{url.lstrip('/')}"


def _page(items: list, total: int, limit: int, offset: int) -> dict:
    after = offset + len(items)
    more = after < total
    return {"data": items, "total": total, "limit": limit, "offset": offset,
            "next_offset": after if more else None, "next_cursor": str(after) if more else None}


def start_at(offset: int, cursor: str | None) -> int:
    """Where a page starts: ?cursor= (a next_cursor) when given, else ?offset=."""
    if cursor is None or not cursor.strip():
        return offset
    try:
        value = int(cursor.strip())
    except ValueError:
        value = -1
    if value < 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "cursor: use the next_cursor of the page before.")
    return value


page = _page


def _moment(raw: str | None, name: str, *, end: bool = False) -> datetime | None:
    """A date (2026-11-23: the start, or with end=True the end, of that UTC day)
    or an ISO date-time (2026-11-23T10:30:00Z)."""
    if not raw:
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        if len(text) == 10:
            day = date.fromisoformat(text)
            return datetime.combine(day, time.max if end else time.min, tzinfo=timezone.utc)
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{name}: use a date (2026-11-23) or an ISO date-time "
                            "(2026-11-23T10:30:00Z).") from None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


moment = _moment
when = _when


# --- kitchens ----------------------------------------------------------------------------
@router.get("/kitchens", dependencies=[Depends(require_api_key)])
async def kitchens(session: AsyncSession = Depends(get_session)) -> dict:
    """Every kitchen (outlet): its code, address and the cuisines it cooks."""
    rows = (await session.execute(select(Outlet).order_by(Outlet.name))).scalars().all()
    data = [{
        "id": str(o.id), "code": o.code, "name": o.name, "is_active": o.is_active,
        "is_primary": o.is_primary,
        "address": {"line1": o.address_line1, "line2": o.address_line2, "city": o.city,
                    "state": o.state, "pincode": o.postal_code, "country": o.country},
        "latitude": o.latitude, "longitude": o.longitude, "phone": o.phone,
        "cuisines": list(o.cuisines or []), "timezone": o.timezone,
        "updated_at": _when(o.updated_at),
    } for o in rows]
    return {"data": data, "total": len(data)}


# --- cuisines -----------------------------------------------------------------------------
@router.get("/cuisines", dependencies=[Depends(require_api_key)])
async def cuisines(active_only: bool = False,
                   session: AsyncSession = Depends(get_session)) -> dict:
    """Cuisines with their categories (the menu's tabs and sections), in menu order."""
    query = select(Cuisine).options(selectinload(Cuisine.categories)).order_by(
        Cuisine.position, Cuisine.name)
    if active_only:
        query = query.where(Cuisine.is_active.is_(True))
    counts = dict((await session.execute(
        select(MenuItem.category_id, func.count()).group_by(MenuItem.category_id))).all())
    data = []
    for cuisine in (await session.execute(query)).scalars().all():
        categories = sorted(cuisine.categories, key=lambda c: (c.position, c.name))
        data.append({
            "id": str(cuisine.id), "name": cuisine.name, "slug": cuisine.slug,
            "description": cuisine.description, "position": cuisine.position,
            "is_active": cuisine.is_active, "updated_at": _when(cuisine.updated_at),
            "categories": [{
                "id": str(cat.id), "name": cat.name, "slug": cat.slug,
                "position": cat.position, "is_active": cat.is_active,
                "item_count": counts.get(cat.id, 0),
            } for cat in categories if cat.is_active or not active_only],
        })
    return {"data": data, "total": len(data)}


# --- menu ---------------------------------------------------------------------------------
def _dish(item: MenuItem) -> dict:
    category = item.category
    cuisine = category.cuisine if category is not None else None
    return {
        "id": str(item.id), "sku": item.retailer_id, "name": item.name,
        "description": item.description,
        "cuisine": {"id": str(cuisine.id), "name": cuisine.name, "slug": cuisine.slug}
        if cuisine else None,
        "category": {"id": str(category.id), "name": category.name, "slug": category.slug}
        if category else None,
        "price": _money(item.price), "currency": (item.currency or settings.currency).upper(),
        "pack_size": item.pack_size, "serves": item.serves,
        "image_url": _absolute(item.image_url),
        "is_available": item.is_available, "position": item.position,
        "updated_at": _when(item.updated_at),
        # SMO India's own CRM: what Shero pays the kitchen for one (PPP), and
        # Shero's margin on the price.
        **({"ppp": _money(item.cost_price), "margin_percent": _margin(item.price, item.cost_price)}
           if for_own_crm() else {}),
    }


def _margin(price, ppp) -> str | None:
    """(price - PPP) / price, as a percentage with two places."""
    if price is None or ppp is None:
        return None
    try:
        price, ppp = Decimal(str(price)), Decimal(str(ppp))
    except (ArithmeticError, ValueError):
        return None
    if price <= 0:
        return None
    return f"{(price - ppp) * 100 / price:.2f}"


@router.get("/menu", dependencies=[Depends(require_api_key)])
async def menu(cuisine: str | None = None, category: str | None = None,
               available: bool | None = None, updated_since: str | None = None,
               q: str | None = None,
               limit: int = Query(200, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0),
               cursor: str | None = None,
               session: AsyncSession = Depends(get_session)) -> dict:
    """The dishes, each with its cuisine and category. Filter by cuisine or
    category slug, availability, a name search, or what changed since a time."""
    offset = start_at(offset, cursor)
    where = []
    if cuisine:
        where.append(Cuisine.slug == cuisine.strip().lower())
    if category:
        where.append(Category.slug == category.strip().lower())
    if available is not None:
        where.append(MenuItem.is_available.is_(available))
    since = _moment(updated_since, "updated_since")
    if since is not None:
        where.append(MenuItem.updated_at >= since)
    if q and q.strip():
        where.append(MenuItem.name.ilike(f"%{q.strip()}%"))
    base = (select(MenuItem).join(Category, MenuItem.category_id == Category.id)
            .join(Cuisine, Category.cuisine_id == Cuisine.id).where(*where))
    total = await session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = (await session.execute(
        base.options(selectinload(MenuItem.category).selectinload(Category.cuisine))
        .order_by(Cuisine.position, Category.position, MenuItem.position, MenuItem.name)
        .limit(limit).offset(offset))).scalars().all()
    return _page([_dish(i) for i in rows], total, limit, offset)


# --- orders -------------------------------------------------------------------------------
async def _dish_index(session: AsyncSession, skus: set[str]) -> dict[str, MenuItem]:
    if not skus:
        return {}
    rows = (await session.execute(
        select(MenuItem).where(MenuItem.retailer_id.in_(skus))
        .options(selectinload(MenuItem.category).selectinload(Category.cuisine)))).scalars()
    return {i.retailer_id: i for i in rows}


def _order(order: Order, customer: Customer | None, outlet: Outlet | None,
           dishes: dict[str, MenuItem]) -> dict:
    body = dst_crm.order_fields(order, kitchen=outlet.name if outlet else None)
    # order_fields keeps the lines with a quantity, in order: the same ones here.
    lines = [line for line in order.items or [] if int(line.get("quantity") or 0) >= 1]
    for line, source in zip(body["items"], lines):
        dish = dishes.get(line.get("sku") or "")
        category = dish.category if dish else None
        line["cuisine"] = category.cuisine.name if category and category.cuisine else None
        line["category"] = category.name if category else None
        # What Shero pays the kitchen for one: the PPP the order was priced
        # with; an order from before that gets the menu's PPP today.
        ppp = source.get("unit_ppp")
        if ppp in (None, "") and dish is not None:
            ppp = dish.cost_price
        line["unit_ppp"] = _money(ppp)
    body["delivery_date"] = _when(order.slot_starts_at)      # UTC, like every time here
    return {
        **body,
        "currency": (order.currency or settings.currency).upper(),
        "payment_status": str(order.payment_status),
        "test_payment": body.get("payment_reference") == dst_crm.TEST_PAYMENT,
        "kitchen_code": outlet.code if outlet else None,
        "created_at": _when(order.created_at), "updated_at": _when(order.updated_at),
        "paid_at": _when(order.paid_at),
        "timeline": {"sent_to_kitchen_at": _when(order.sent_to_kitchen_at),
                     "kitchen_notified_at": _when(order.kitchen_notified_at),
                     "kitchen_accepted_at": _when(order.kitchen_accepted_at),
                     "preparing_at": _when(order.preparing_at),
                     "ready_at": _when(order.ready_at),
                     "out_for_delivery_at": _when(order.out_for_delivery_at),
                     "delivered_at": _when(order.delivered_at),
                     "cancelled_at": _when(order.cancelled_at),
                     "refunded_at": _when(order.refunded_at)},
        "courier": _courier(order),
        "refund_reason": order.refund_reason,
        "refunds": list(order.refunds or []),
        "cancel_reason": order.cancel_reason,
        "feedback_at": _when(order.feedback_received_at),
        "feedback_comment": order.feedback_comment,
        "customer": dst_crm.customer_fields(customer) if customer else None,
    }


def _courier(order: Order) -> dict | None:
    """Who carries the order: the Uber courier booked for it, or the
    Shiprocket or Shadowfax rider (DST India). `cost` is what the courier charged us."""
    if order.uber_delivery_id:
        return {"provider": "uber", "status": order.uber_delivery_status or None,
                "cost": f"{order.uber_fee:.2f}" if order.uber_fee is not None else None,
                "tracking_url": order.uber_tracking_url or None,
                "delivery_id": order.uber_delivery_id}
    courier = order.courier or {}
    out = {k: courier.get(k) for k in ("provider", "courier_name", "awb", "status",
                                       "tracking_url", "fee", "eta")
           if courier.get(k) not in (None, "")}
    if not out:
        return None
    out["cost"] = _money(courier.get("fee"))
    return out


def _money(value) -> str | None:
    try:
        return f"{Decimal(str(value)):.2f}" if value not in (None, "") else None
    except ArithmeticError:            # not a number (decimal.InvalidOperation)
        return None


async def orders_out(session: AsyncSession, rows: list[Order]) -> list[dict]:
    """Orders as this API gives them (also the status webhook's `order`)."""
    return await _orders_out(session, rows)


async def _orders_out(session: AsyncSession, rows: list[Order]) -> list[dict]:
    customers = {c.id: c for c in (await session.execute(select(Customer).where(
        Customer.id.in_({o.customer_id for o in rows})))).scalars()} if rows else {}
    outlets = {o.id: o for o in (await session.execute(select(Outlet).where(
        Outlet.id.in_({o.outlet_id for o in rows if o.outlet_id})))).scalars()} if rows else {}
    skus = {str(line.get("retailer_id")) for o in rows for line in (o.items or [])
            if line.get("retailer_id")}
    dishes = await _dish_index(session, skus)
    return [_order(o, customers.get(o.customer_id), outlets.get(o.outlet_id), dishes)
            for o in rows]


@router.get("/orders", dependencies=[Depends(require_api_key)])
async def orders(payment_status: str = "paid", stage: str | None = None,
                 kitchen: str | None = None, phone: str | None = None,
                 created_from: str | None = Query(None, alias="from"),
                 created_to: str | None = Query(None, alias="to"),
                 updated_since: str | None = None,
                 limit: int = Query(100, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0),
                 cursor: str | None = None,
                 session: AsyncSession = Depends(get_session)) -> dict:
    """Orders with their dishes, newest first. Paid ones unless payment_status
    says otherwise ("all" for every order, carts not paid included)."""
    offset = start_at(offset, cursor)
    where = []
    wanted = (payment_status or "paid").strip().lower()
    if wanted != "all":
        if wanted not in PAYMENT_STATUSES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                "payment_status: one of all, " + ", ".join(PAYMENT_STATUSES))
        where.append(Order.payment_status == wanted)
    if stage:
        where.append(func.lower(Order.stage) == stage.strip().lower())
    if kitchen:
        outlet = (await session.execute(select(Outlet).where(
            func.lower(Outlet.code) == kitchen.strip().lower()))).scalar_one_or_none()
        if outlet is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No kitchen with that code.")
        where.append(Order.outlet_id == outlet.id)
    if phone:
        digits = "".join(ch for ch in phone if ch.isdigit())
        if digits:
            ids = select(Customer.id).where(Customer.whatsapp_number.like(f"%{digits[-10:]}"))
            where.append(or_(Order.customer_id.in_(ids),
                             Order.contact_number.like(f"%{digits[-10:]}")))
    start, end = _moment(created_from, "from"), _moment(created_to, "to", end=True)
    if start is not None:
        where.append(Order.created_at >= start)
    if end is not None:
        where.append(Order.created_at <= end)
    since = _moment(updated_since, "updated_since")
    if since is not None:
        where.append(Order.updated_at >= since)
    total = await session.scalar(select(func.count()).select_from(Order).where(*where)) or 0
    rows = (await session.execute(select(Order).where(*where)
                                  .order_by(Order.created_at.desc())
                                  .limit(limit).offset(offset))).scalars().all()
    return _page(await _orders_out(session, list(rows)), total, limit, offset)


@router.get("/orders/{order_number}", dependencies=[Depends(require_api_key)])
async def order(order_number: str, session: AsyncSession = Depends(get_session)) -> dict:
    """One order, paid or not, by its number (e.g. DST-261119-S9G1C)."""
    found = (await session.execute(select(Order).where(
        func.upper(Order.order_number) == order_number.strip().upper()))).scalar_one_or_none()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No order with that number.")
    return {"data": (await _orders_out(session, [found]))[0]}


def base_url() -> str:
    """This business's API address (its PUBLIC_BASE_URL already carries /dst)."""
    return settings.public_base_url.rstrip("/") + "/api/v1"


@router.get("/system-errors", dependencies=[Depends(require_api_key), Depends(require_connector)])
async def system_errors(include_read: bool = False,
                        limit: int = Query(100, ge=1, le=MAX_LIMIT),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """The bot's own errors for this business (failed jobs, a service that
    refused a call): kept out of the dashboard, read by the developers
    through the MCP connector. Ids and error text only: no customer data."""
    from app.services import notify

    rows = await notify.system_errors(session, include_read=include_read, limit=limit)
    return {"data": rows, "total": len(rows)}


# --- the daily report: the Dashboard's figures --------------------------------------------
@router.get("/report", dependencies=[Depends(require_api_key), Depends(require_connector)])
async def report(date_range: str | None = Query(None, alias="range"),
                 start: str | None = Query(None, alias="from"),
                 end: str | None = Query(None, alias="to"), by: str = "converted",
                 session: AsyncSession = Depends(get_session)) -> dict:
    """The Dashboard's figures for a date range, from the same calculation
    (services/metrics.py) as the Dashboard and its "Download report", so the
    three always agree. `range`: today, yesterday (default), 7, 30, 90, month,
    last_month, all, or custom with from/to (YYYY-MM-DD, the business's own
    days). `by`: converted (each sale on the day it happened) or lead (the
    leads who came in during the range). Connector only: it holds ad spend."""
    from app.core import locale
    from app.services import metrics
    from app.sft import periods

    rng = periods.resolve(date_range, start, end, tz=settings.report_timezone, default="yesterday")
    basis = periods.basis(by)
    s = await metrics.summary(session, rng, basis, with_spend=True)
    st = s.stats
    delivered = st["order_basis"] == "delivered"
    days = await metrics.daily(session, rng)
    capped = bool(days) and rng.first is not None and days[0]["day"] > rng.first
    spend = None
    if s.ads is not None:
        spend = ({"error": s.ads.error} if s.ads.error else {
            "ad_spend": _money(s.ads.total),
            "cost_per_lead": _money(s.costs and s.costs["cpl"]),
            "cost_per_meta_lead": _money(s.costs and s.costs["per_lead"]),
            "cost_per_paid_order": _money(s.costs and s.costs["per_order"]),
            "ads_plus_discounts": _money(s.costs and s.costs["marketing"]),
        })
    return {"data": {
        "business": tenants.current().name, "currency": locale.currency(),
        "range": rng.key, "label": rng.label,
        "from": rng.first.isoformat() if rng.first else None,
        "to": rng.last.isoformat() if rng.last else None,
        "timezone": settings.report_timezone,
        "counted_by": "converted" if s.by_event else "lead",
        "total_leads": st["total_leads"],
        "leads": st["leads"], "meta_ad_leads": st["meta_leads"], "uploaded": st["uploaded"],
        "lead_sources": [{"source": r["source"], "label": r["label"], "leads": r["leads"],
                          "paid": r["paid"]} for r in st["lead_sources"]],
        "food_leads": st["customers"], "sft_enquiries": st["sft_leads"],
        # paid_orders / paid_revenue keep their meaning for every reader: on
        # the day paid. completed_orders / revenue are the Dashboard's (SMO
        # US: delivered, on the delivery day, US Eastern).
        "order_basis": st["order_basis"], "orders_timezone": st["order_timezone"],
        "completed_orders": st["paid_orders"],
        # The orders "revenue" is from: delivered in the range, whenever paid.
        "revenue_orders": st["revenue_orders"],
        "paid_revenue": _money(st["booked_revenue"]),
        "awaiting_delivery": ({"orders": st["awaiting_orders"], "total": _money(st["awaiting_total"])}
                              if delivered else None),
        "unpaid": ({"orders": st["unpaid_orders"], "total": _money(st["unpaid_total"])}
                   if delivered else None),
        "paid_orders": st["booked_orders"], "revenue": _money(st["revenue"]),
        "average_order": _money(st["average_order"]),  # per completed order
        "discounts": _money(st["discount"]),
        "refunded": _money(st["refunded"]), "refunded_orders": st["refunded_orders"],
        "converted": st["converted"],
        "converted_new_leads": s.new_buyers if s.by_event else None,
        "converted_earlier_leads": (st["converted"] - s.new_buyers) if s.by_event else None,
        "lead_conversion": {"paid": st["cohort_paid"], "of_food_leads": st["customers"],
                            "percent": st["conversion_rate"]},
        "repeat_customers": st["repeat"],
        "revenue_last_30_days": _money(st["revenue_30d"]),
        "marketing": spend,
        "funnel": [{"stage": r["stage"], "customers": r["count"]} for r in s.funnel],
        "buyers_by_came_in": [{"came_in": r["label"], "buyers": r["buyers"],
                               "paid_in_range": _money(r["revenue"])} for r in s.came_in],
        "cuisines_chosen": [{"cuisine": r["name"], "leads": r["count"], "paid": r["paid"]}
                            for r in s.cuisines_chosen],
        "daily": [{"day": d["day"].isoformat(), "total_leads": d["total_leads"],
                   "leads": d["leads"], "food_leads": d["food_leads"],
                   "paid_orders": d["paid_orders"], "paid_revenue": _money(d["paid_revenue"]),
                   "completed_orders": d["completed_orders"], "revenue": _money(d["revenue"])}
                  for d in days],
        "daily_note": (f"daily lists the last {len(days)} days only" if capped else None),
        "meanings": {
            "total_leads": ("The Dashboard's Total leads: the leads who messaged plus the uploaded people"
                            if st["counts_uploaded"] else
                            "The Dashboard's Total leads: the same as leads (uploaded people are not counted)"),
            "cost_per_lead": ("The Dashboard's CPL: ad spend / the leads this business's Meta ads brought"
                              if st["counts_uploaded"] else "The Dashboard's CPL: ad spend / leads"),
            "leads": "The food business's leads who first messaged the bot in the range; conversion, funnel and cuisines are over these",
            "food_leads": "The same as leads (kept for older readers)",
            "uploaded": ("People added from an uploaded list in the range: in total_leads, "
                         "not in leads, conversion or cost per lead" if st["counts_uploaded"] else
                         "People added from an uploaded list in the range: not leads "
                         "(not in leads, conversion or cost per lead)"),
            "sft_enquiries": "Shero Food Training leads on the shared US number who never ordered food: not in leads, counted on SFT's own dashboard (sft_overview)",
            "paid_orders": "Real paid orders on the day paid (the business's own days); "
                           "test payments are not counted. paid_revenue: what they kept",
            "completed_orders": ("The Dashboard's orders: real paid orders that were delivered, "
                                 "each on its delivery day in US Eastern time, as the shero.us "
                                 "website counts them" if delivered else
                                 "The Dashboard's orders: the same as paid_orders"),
            "awaiting_delivery": "Paid, not delivered yet: due in the range or paid in it; not in revenue yet",
            "unpaid": "Placed in the range (US Eastern) and never paid; never counted",
            "revenue": ("What the completed orders kept: total minus any part refund, on the "
                        "delivery day" if delivered else
                        "What the orders delivered in the range kept (revenue_orders of them): total "
                        "minus any part refund, on the day delivered, whenever they were paid; "
                        "paid_revenue is the same money on the day paid" if st["revenue_on_delivery"] else
                        "What the paid orders kept: total minus any part refund"),
            "daily": ("leads, paid_orders and paid_revenue on the business's own days (day paid); "
                      "completed_orders and revenue on the delivery day (US Eastern)" if delivered
                      else "the business's own days: orders on the day paid, revenue on the day delivered"
                      if st["revenue_on_delivery"] else "the business's own days"),
            "refunded": "Money given back on real payments, on the day it went back",
            "converted": "Customers with a real paid order: by converted, those who paid in the "
                         "range whenever they came in; by lead, the range's leads who have paid",
            "lead_conversion": "Of the range's food leads, the share that has paid so far",
            "repeat_customers": ("Customers with a completed order in the range and 2 or more "
                                 "completed orders in all" if delivered else
                                 "Customers who paid in the range with 2 or more paid orders in all"),
        },
    }}
