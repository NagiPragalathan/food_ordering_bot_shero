"""Order queue: see live orders and move them through delivery."""

from __future__ import annotations

import uuid
from functools import partial
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.admin import listing
from app.admin.deps import redirect, render, require_admin
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import (
    AdminUser,
    Customer,
    Order,
    OrderStage,
    Outlet,
    PaymentStatus,
)
from app.db.session import get_session
from app.integrations.gallabox import templates as tpl
from app.services import delivery_timeline, outside_rider
from app.services.settings_store import save_many
from app.services import (crm_sync, kitchen_alerts, order_updates, payouts, rider_tracking,
                          shadowfax_booking, shiprocket_booking)
from app.services import orders as order_service

log = get_logger(__name__)
router = APIRouter(prefix="/orders", tags=["admin"])

PAGE_SIZE = 40

# Stage -> (next action label, target stage, the customer's message for it,
# sent by services/order_updates.py: Food Dispatched, Order Delivered with
# the invoice). Food Ready goes from Mark ready / Food ready (admin_order_ready).
TRANSITIONS = {
    OrderStage.PAID_SLOT_BOOKED: ("Send to kitchen", OrderStage.SENT_TO_KITCHEN, None),
    OrderStage.SENT_TO_KITCHEN: ("Out for delivery", OrderStage.OUT_FOR_DELIVERY,
                                 tpl.ORDER_OUT_FOR_DELIVERY),
    OrderStage.OUT_FOR_DELIVERY: ("Mark delivered", OrderStage.DELIVERED,
                                  tpl.ORDER_DELIVERED),
}


def _repeat_order():
    """A repeat order: paid, by a customer who had paid for an earlier one."""
    earlier = aliased(Order)
    paid = str(PaymentStatus.PAID)
    return [Order.payment_status == paid,
            select(earlier.id).where(earlier.customer_id == Order.customer_id,
                                     earlier.payment_status == paid,
                                     earlier.created_at < Order.created_at).exists()]


async def _paid_before(session: AsyncSession, rows: list[Order]) -> dict[uuid.UUID, int]:
    """For each paid order shown: how many orders its customer had paid for
    before it (0 = their first order). One query for the page."""
    shown = [order for order in rows if order.payment_status == PaymentStatus.PAID]
    if not shown:
        return {}
    history: dict[uuid.UUID, list] = {}
    for customer_id, created_at in (await session.execute(
            select(Order.customer_id, Order.created_at)
            .where(Order.customer_id.in_({order.customer_id for order in shown}),
                   Order.payment_status == str(PaymentStatus.PAID)))).all():
        history.setdefault(customer_id, []).append(created_at)
    return {order.id: sum(1 for when in history.get(order.customer_id, ())
                          if when < order.created_at)
            for order in shown}


def ordinal(number: int) -> str:
    """1 -> "1st", 2 -> "2nd", 11 -> "11th"."""
    if 10 <= number % 100 <= 20:
        return f"{number}th"
    return f"{number}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th') }"


@router.get("", name="admin_orders")
async def orders_index(
    request: Request,
    stage: str | None = None,
    q: str | None = None,
    kitchen_id: str | None = None,
    repeat: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    try:
        kitchen_id = uuid.UUID(kitchen_id) if kitchen_id else None
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid kitchen partner")
    kitchens = list((await session.execute(select(Outlet).order_by(Outlet.name))).scalars())
    # The date filter (?from=&to=), in the business's own order days (US
    # Eastern for SMO US, IST for SMO India), on the day ?date= names: delivery
    # (an order without a slot counts on the day it was placed), ordered, or
    # paid (an unpaid order has no paid day). Never a kitchen's zone: the first
    # by name on SMO US is a test kitchen in Asia/Kolkata, so "1 Dec" meant
    # 1 Dec in India (owner, 21 Dec 2026: S8D5M paid 30 Nov 16:42 EST listed as
    # paid 1 Dec; delivered 1 Dec 17:25 EST missing from Delivered 1 Dec).
    days = listing.day_range(request, settings.order_timezone)
    date_by = listing.choice(request.query_params.get("date"), listing.ORDER_DATE_BASES,
                             "delivery")
    came_in = (select(Customer.created_at).where(Customer.id == Order.customer_id)
               .correlate(Order).scalar_subquery())
    # Delivery day: when it was delivered (owner, 21 Dec 2026: "based on the
    # delivered date"); one not delivered yet on its slot, else the day placed.
    delivery_day = {"delivery": func.coalesce(Order.delivered_at, Order.slot_starts_at, Order.created_at),
                    "ordered": Order.created_at, "paid": Order.paid_at,
                    "delivered": Order.delivered_at,
                    "lead": came_in}[date_by]
    # ?repeat=1: only repeat orders, on the list and in the stage counts.
    only_repeat = _repeat_order() if repeat == "1" else []
    query = select(Order).where(*days.where(delivery_day), *only_repeat)
    if kitchen_id:
        query = query.where(Order.outlet_id == kitchen_id)
    if stage:
        query = query.where(Order.stage == stage)
    if q:
        query = query.where(Order.order_number.ilike(f"%{q.strip()}%"))

    total = int(await session.scalar(
        select(func.count()).select_from(query.subquery())) or 0)
    pager = listing.Page.of(request.query_params.get("page"), PAGE_SIZE, total, per=request)
    rows = list((await session.execute(
        query.order_by(Order.created_at.desc()).offset(pager.offset).limit(pager.size)
    )).scalars())

    # Attach the customer and kitchen names, and the kitchen's share, for display.
    counted = [order for order in rows if order.payment_status in payouts.COUNTED]
    shares = {s.order.id: s for s in await payouts.splits(session, counted)}
    paid_before = await _paid_before(session, rows)
    enriched = []
    for order in rows:
        customer = await session.get(Customer, order.customer_id)
        outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
        next_action = TRANSITIONS.get(OrderStage(order.stage)) if _is_known(order) else None
        enriched.append({
            "order": order,
            "customer": customer,
            "outlet": outlet,
            "next_label": next_action[0] if next_action else None,
            "next_stage": str(next_action[1]) if next_action else None,
            "split": shares.get(order.id),
            # The slot, where the order stands against it, every step (owner, 18 Dec 2026).
            "timeline": delivery_timeline.build(order),
            # Paid orders only: 0 for the customer's first, 1 for their second...
            "repeat": paid_before.get(order.id),
            "nth": ordinal(paid_before[order.id] + 1) if order.id in paid_before else None,
        })

    counts = {}
    for value in OrderStage:
        counts[str(value)] = int(await session.scalar(
            select(func.count(Order.id)).where(Order.stage == str(value),
                *([Order.outlet_id == kitchen_id] if kitchen_id else []),
                *days.where(delivery_day), *only_repeat)
        ) or 0)

    return render(request, "admin/orders.html", {
        "current_user": current_user,
        "rows": enriched,
        "page": pager,
        "counts": counts,
        "stages": [str(s) for s in OrderStage],
        "selected_stage": stage or "",
        "only_repeat": bool(only_repeat),
        "query": q or "",
        "kitchens": kitchens,
        "days": days,
        "days_on": listing.dates_on(),
        "date_by": date_by, "date_bases": listing.ORDER_DATE_BASES,
        "day_shortcuts": listing.day_shortcuts(days, partial(listing.url_with, request)),
        "url_with": partial(listing.url_with, request),
        "selected_kitchen": str(kitchen_id) if kitchen_id else "",
        # Mark ready books a Shiprocket rider (own delivery with Shiprocket connected).
        "shiprocket": shiprocket_booking.enabled(),
        # A second partner's button beside it (SMO India only).
        "shadowfax": shadowfax_booking.enabled(),
        "awaits_rider": order_updates.awaits_ready,
        # Book riders automatically, per partner (owner, 19 Dec 2026): the switches.
        "auto_book": {"shiprocket": settings.shiprocket_auto_book,
                      "shadowfax": settings.shadowfax_auto_book},
        "back": str(request.url),
    })


AUTO_BOOK_KEYS = {"shiprocket": "SHIPROCKET_AUTO_BOOK", "shadowfax": "SHADOWFAX_AUTO_BOOK"}


@router.post("/auto-book", name="admin_orders_auto_book")
async def auto_book(request: Request, session: AsyncSession = Depends(get_session),
                    current_user: AdminUser = Depends(require_admin)):
    """Switch a rider partner's automatic booking on or off (admins only):
    off, the food ready step books nobody and the team books by hand."""
    form = await request.form()
    back = _back(request, form)
    partner = str(form.get("partner") or "")
    if not current_user.is_admin:
        return redirect(back, flash=("error", "Only an admin can switch automatic booking."))
    if partner not in AUTO_BOOK_KEYS and partner != "all":
        return redirect(back, flash=("error", "Choose Shiprocket or Shadowfax."))
    on = str(form.get("on") or "") == "1"
    # "all": both partners at once (owner, 19 Dec 2026: "a toggle to turn off both").
    keys = list(AUTO_BOOK_KEYS.values()) if partner == "all" else [AUTO_BOOK_KEYS[partner]]
    await save_many(session, {key: "on" if on else "off" for key in keys},
                    updated_by=current_user.email)
    await session.commit()
    name = {"shiprocket": "Shiprocket", "shadowfax": "Shadowfax"}.get(partner, "Shiprocket and Shadowfax")
    log.info("auto_book_switched", partner=partner, on=on, by=current_user.email)
    return redirect(back, flash=("success", f"{name}: riders are booked automatically when the food is ready."
                                 if on else f"{name}: automatic booking is off. Book riders with the buttons, "
                                            "or record a rider booked outside."))


@router.post("/{order_number}/rider-outside", name="admin_order_rider_outside")
async def rider_outside(request: Request, order_number: str,
                        session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    """A rider booked outside the bot, or (remove=1) taken off again."""
    form = await request.form()
    back = _back(request, form)
    order = await order_service.get_by_number(session, order_number.upper())
    if order is None:
        return redirect(back, flash=("error", f"Order {order_number} not found."))
    who = current_user.email
    result = (outside_rider.clear(order, who) if str(form.get("remove") or "") == "1"
              else outside_rider.book(order, str(form.get("name") or ""),
                                      str(form.get("phone") or ""), who))
    if result.ok:
        await session.commit()
    return redirect(back, flash=("success" if result.ok else "error", result.message))


@router.post("/{order_number}/advance", name="admin_order_advance")
async def advance_order(
    request: Request,
    order_number: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Move an order to its next stage and notify the customer."""
    url = str(request.url_for("admin_orders"))

    order = await order_service.get_by_number(session, order_number.upper())
    if order is None:
        return redirect(url, flash=("error", f"Order {order_number} not found."))

    if order.payment_status != PaymentStatus.PAID:
        return redirect(url, flash=(
            "error", f"{order.order_number} is not paid, so it cannot be advanced."
        ))

    transition = TRANSITIONS.get(OrderStage(order.stage)) if _is_known(order) else None
    if transition is None:
        return redirect(url, flash=(
            "error", f"{order.order_number} is {order.stage} - no further step."
        ))

    _, target, _ = transition
    if target is OrderStage.SENT_TO_KITCHEN:
        # Sending by hand ahead of the delivery-day alert: message the kitchen now.
        messaged = await kitchen_alerts.send_alert(session, order)
        log.info("admin_order_advanced", order_number=order.order_number,
                 stage=str(target), kitchen_messaged=messaged, by=current_user.email)
        return redirect(url, flash=(
            ("success", f"{order.order_number} sent to the kitchen on WhatsApp.") if messaged
            else ("warning", f"{order.order_number} is awaiting its kitchen alert; the kitchen was not "
                             "messaged - check its WhatsApp number on the Kitchens page.")))
    if not order_service.set_stage(order, target):
        return redirect(url, flash=("success", "Already at that stage."))
    await session.flush()

    # Food Dispatched / Order Delivered (with the invoice) to the customer.
    told = await order_updates.notify_stage(session, order, target)

    await crm_sync.push_order_stage(
        order, target,
        delivered_at=order.delivered_at if target is OrderStage.DELIVERED else None,
    )
    log.info("admin_order_advanced", order_number=order.order_number,
             stage=str(target), told=told, by=current_user.email)
    if told:
        return redirect(url, flash=("success", f"{order.order_number} is now {target}; the customer "
                                    "was told on WhatsApp" + (", with the invoice." if target is
                                                              OrderStage.DELIVERED else ".")))
    if settings.send_delivery_updates:
        return redirect(url, flash=("warning", f"{order.order_number} is now {target}, but the "
                                    "customer's WhatsApp message could not be sent."))
    return redirect(url, flash=("success", f"{order.order_number} is now {target}."))


@router.post("/{order_number}/notify-kitchen", name="admin_order_notify_kitchen")
async def notify_kitchen(request: Request, order_number: str,
                         session: AsyncSession = Depends(get_session),
                         current_user: AdminUser = Depends(require_admin)):
    order = await order_service.get_by_number(session, order_number.upper())
    sent = await kitchen_alerts.send_alert(session, order) if order else False
    return redirect(str(request.url_for("admin_orders")), flash=(
        ("success", "Kitchen alert accepted by WhatsApp provider.") if sent else
        ("warning", "Kitchen alert could not be sent. Check payment status, kitchen WhatsApp number and Gallabox setup.")))


def _back(request: Request, form) -> str:
    """Where a button sends the admin back to: the page it was pressed on
    (the Delivery queue or the Orders page), never another site."""
    back = str(form.get("back") or "")
    target = urlsplit(back)
    if (back and not back.startswith("//") and target.scheme in ("", "http", "https")
            and target.netloc in ("", request.url.netloc)):
        return back
    return str(request.url_for("admin_orders"))


@router.post("/{order_number}/ready", name="admin_order_ready")
async def mark_ready(request: Request, order_number: str,
                     session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """The food is prepared: the customer hears (Food Ready), and with
    Shiprocket connected a rider is booked (order_updates.mark_ready)."""
    form = await request.form()
    back = _back(request, form)
    order = await order_service.get_by_number(session, order_number.upper())
    if order is None:
        return redirect(back, flash=("error", f"Order {order_number} not found."))
    # Which partner's button: "shiprocket" or "shadowfax" (blank: the default).
    result = await order_updates.mark_ready(session, order, str(form.get("partner") or ""))
    log.info("admin_order_marked_ready", order_number=order.order_number, ok=result.ok,
             by=current_user.email)
    return redirect(back, flash=("success" if result.ok else "error", result.message))


@router.post("/{order_number}/rider", name="admin_order_rider")
async def check_rider(request: Request, order_number: str,
                      session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """Check rider (an older page's button): opens Track rider."""
    back = _back(request, await request.form())
    url = request.url_for("admin_order_tracking", order_number=order_number.upper())
    return redirect(f"{url}?{urlencode({'back': back})}")


async def _tracked(session: AsyncSession, order_number: str):
    order = await order_service.get_by_number(session, order_number.upper())
    if order is None:
        return None, None, None
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    customer = await session.get(Customer, order.customer_id)
    return order, outlet, customer


@router.get("/{order_number}/tracking", name="admin_order_tracking")
async def track_rider(request: Request, order_number: str, back: str = "",
                      session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """Track rider: the order's rider, live (services/rider_tracking.py). The
    partner is asked now, then by the page every 30 seconds while it is open."""
    back = _back(request, {"back": back})
    order, outlet, customer = await _tracked(session, order_number)
    if order is None:
        return redirect(back, flash=("error", f"Order {order_number} not found."))
    result = await rider_tracking.refresh(session, order)
    return render(request, "admin/rider_tracking.html", {
        "current_user": current_user, "order": order, "back": back,
        "self_url": _tracking_url(request, order, back),
        "t": rider_tracking.view(order, outlet, customer),
        "note": result.message if result is not None and not result.ok else None,
    })


def _tracking_url(request: Request, order: Order, back: str) -> str:
    url = request.url_for("admin_order_tracking", order_number=order.order_number)
    return f"{url}?{urlencode({'back': back})}"


@router.get("/{order_number}/tracking/live", name="admin_order_tracking_live")
async def track_rider_live(request: Request, order_number: str, now: int = 0, back: str = "",
                           session: AsyncSession = Depends(get_session),
                           current_user: AdminUser = Depends(require_admin)):
    """The live part of Track rider, for the page to swap in (?now=1: Refresh
    now, asks the partner even if it was asked a moment ago)."""
    order, outlet, customer = await _tracked(session, order_number)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    result = await rider_tracking.refresh(session, order, force=bool(now))
    return render(request, "admin/_rider_live.html", {
        "order": order, "t": rider_tracking.view(order, outlet, customer),
        "self_url": _tracking_url(request, order, _back(request, {"back": back})),
        "note": result.message if result is not None and not result.ok else None,
    })


@router.post("/{order_number}/rider/cancel", name="admin_order_rider_cancel")
async def cancel_rider(request: Request, order_number: str,
                       session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    """Cancel the order's rider booking, with whichever partner has it."""
    back = _back(request, await request.form())
    order = await order_service.get_by_number(session, order_number.upper())
    if order is None:
        return redirect(back, flash=("error", f"Order {order_number} not found."))
    booking = shadowfax_booking if shadowfax_booking.owns(order) else shiprocket_booking
    result = await booking.cancel_booking(session, order)
    log.info("admin_order_rider_cancelled", order_number=order.order_number, ok=result.ok,
             by=current_user.email)
    return redirect(back, flash=("success" if result.ok else "error", result.message))


def _is_known(order: Order) -> bool:
    """Guard against a stage value that is not in the enum."""
    return order.stage in {str(s) for s in OrderStage}
