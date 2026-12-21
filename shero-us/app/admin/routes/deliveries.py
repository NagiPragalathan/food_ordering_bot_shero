"""Uber queue: every paid order, when it goes to Uber, and what happened.

The bot books the courier on its own (workers/jobs.dispatch_couriers). This
page shows the queue and lets an admin send one now - to test the Uber
connection, or to rescue an order - or cancel a booking.

A business whose own staff deliver (DST India) has no Uber: the same page is
its Delivery queue - what the riders take out and when, with the address and
phone, and the Out for Delivery / Delivered steps.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import listing
from app.admin.deps import redirect, render, require_admin
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import AdminUser, Order, PaymentStatus
from app.db.session import get_session
from app.services import dispatch, order_updates, shadowfax_booking, shiprocket_booking
from app.services import kitchen as kitchen_service

log = get_logger(__name__)
router = APIRouter(prefix="/deliveries", tags=["admin"])

PAGE_SIZE = 50


@router.get("", name="admin_deliveries")
async def queue_page(
    request: Request,
    status: str | None = None,
    q: str | None = None,
    when: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    kitchens = await kitchen_service.active_kitchens(session)
    # The business's own days, never the first kitchen's zone (see orders.py).
    tz = _tz(settings.order_timezone)
    now = datetime.now(timezone.utc)
    status = listing.choice(status, set(dispatch.STATUSES) | set(dispatch.OWN_STATUSES), "")
    when = listing.choice(when, dispatch.WHEN, "")

    own = not dispatch.uses_uber()
    days = listing.day_range(request, getattr(tz, "key", "UTC"))
    every = await (dispatch.own_queue(session, now=now, between=days) if own
                   else dispatch.queue(session, now=now, between=days))
    # Tabs count what the search and date filter leave; the tab then narrows.
    searched = [r for r in every if dispatch.matches(r, query=q or "", when=when, now=now, tz=tz,
                                                     between=days)]
    dated = {"days": days, "days_on": listing.dates_on(),
             "day_shortcuts": listing.day_shortcuts(days, partial(listing.url_with, request))}
    rows = [r for r in searched if not status or r.status == status]
    pager = listing.Page.of(request.query_params.get("page"), PAGE_SIZE, len(rows), per=request)
    rows = rows[pager.offset:pager.offset + pager.size]
    if own:
        return render(request, "admin/own_deliveries.html", {
            "current_user": current_user,
            "rows": rows,
            "page": pager,
            "counts": dispatch.status_counts(searched),
            "statuses": dispatch.OWN_STATUSES,
            "searched": len(searched),
            "total": len(every),
            "status": status,
            "query": q or "",
            "when": when,
            "when_options": dispatch.WHEN,
            "filtering": bool(q or when or status or days.first or days.last),
            **dated,
            "url_with": partial(listing.url_with, request),
            "tz": tz,
            "now": now,
            "has_kitchen": bool(kitchens),
            # Mark ready books a Shiprocket rider when Shiprocket is connected.
            "shiprocket": shiprocket_booking.enabled(),
            "shadowfax": shadowfax_booking.enabled(),
            "awaits_rider": order_updates.awaits_ready,
            # Each kitchen's Shiprocket pickup location: Mark ready needs one.
            "pickups": {str(k.id): k.shiprocket_pickup for k in kitchens},
            "back": str(request.url),
        })
    return render(request, "admin/deliveries.html", {
        "current_user": current_user,
        "rows": rows,
        "page": pager,
        "counts": dispatch.status_counts(searched),
        "searched": len(searched),
        "total": len(every),
        "status": status,
        "query": q or "",
        "when": when,
        "when_options": dispatch.WHEN,
        "filtering": bool(q or when or status or days.first or days.last),
        **dated,
        "url_with": partial(listing.url_with, request),
        "tz": tz,
        "now": now,
        "hours_before": settings.uber_dispatch_hours_before,
        "uber_ready": bool(settings.uber_customer_id and settings.uber_client_id
                           and settings.uber_client_secret),
        # Kitchens Uber cannot collect from: the courier needs a number.
        "no_phone": [k.name for k in kitchens if not (k.phone or k.kitchen_whatsapp)],
        "has_kitchen": bool(kitchens),
        # Stripe on test keys: the job books nothing (dispatch.auto_booking_paused).
        "auto_paused": dispatch.auto_booking_paused(),
    })


@router.post("/{order_number}/send", name="admin_delivery_send")
async def send_now(
    request: Request,
    order_number: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Book the courier now instead of waiting for the send time."""
    url = str(request.url_for("admin_deliveries"))
    order = await _order(session, order_number)
    if order is None:
        return redirect(url, flash=("error", "That order no longer exists."))
    if order.uber_delivery_id and order.uber_delivery_status != "canceled":
        return redirect(url, flash=("warning", f"{order_number} already has a courier."))
    if order.payment_status != PaymentStatus.PAID or order.stage not in dispatch.AWAITING_COURIER:
        return redirect(url, flash=("warning", f"{order_number} is {order.stage}: no courier "
                                               "is needed."))
    order.uber_delivery_id = None          # a cancelled booking may be sent again
    booked = await dispatch.dispatch(session, order)
    log.info("admin_delivery_sent", order_number=order_number, booked=booked,
             by=current_user.email)
    if booked:
        return redirect(url, flash=("success", f"{order_number} sent to Uber - courier booked."))
    return redirect(url, flash=("error", f"{order_number}: Uber did not accept it - "
                                         f"{order.uber_dispatch_error}"))


@router.post("/{order_number}/cancel", name="admin_delivery_cancel")
async def cancel(
    request: Request,
    order_number: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    url = str(request.url_for("admin_deliveries"))
    order = await _order(session, order_number)
    if order is None or not order.uber_delivery_id:
        return redirect(url, flash=("error", "That order has no Uber booking."))
    cancelled = await dispatch.cancel(order)
    log.info("admin_delivery_cancelled", order_number=order_number, ok=cancelled,
             by=current_user.email)
    if cancelled:
        return redirect(url, flash=("success", f"{order_number}: Uber booking cancelled."))
    return redirect(url, flash=("error", f"{order_number}: {order.uber_dispatch_error}"))


async def _order(session: AsyncSession, order_number: str) -> Order | None:
    return (await session.execute(select(Order).where(Order.order_number == order_number))
            ).scalar_one_or_none()


def _tz(name: str | None):
    try:
        return ZoneInfo(name or settings.default_timezone)
    except ZoneInfoNotFoundError:
        return timezone.utc
