"""Edit an order (owner, 16 Dec 2026): delivery details, status, slot, dishes
and amounts, and the test mark, on one page (services/order_edit.py).

Nothing here messages the customer except money they must see, and only
after the page has shown the amount and the team pressed Confirm: a refund
(the usual "refund processed" message) and the payment link for dishes
added to a paid order. Money (refunds, payment links) is for admins; an
executive sees those buttons greyed out with the reason.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.deps import redirect, render, require_admin
from app.core.logging import get_logger
from app.db.models import AdminUser, Customer, MenuItem, Order, Outlet
from app.db.session import get_session
from app.services import order_edit
from app.services import orders as order_service

log = get_logger(__name__)
router = APIRouter(prefix="/orders", tags=["admin"])


def _who(user: AdminUser) -> str:
    return user.email or user.name or "admin"


def _amount(value) -> Decimal | None:
    try:
        got = Decimal(str(value or "").replace("$", "").replace(",", "").strip())
    except InvalidOperation:
        return None
    return order_edit.money(got) if got.is_finite() else None


async def _load(session: AsyncSession, order_number: str):
    order = await order_service.get_by_number(session, (order_number or "").upper())
    if order is None:
        return None, None
    customer = await session.get(Customer, order.customer_id) if order.customer_id else None
    return order, customer


def _edit_url(request: Request, order: Order, tab: str = "") -> str:
    url = str(request.url_for("admin_order_edit", order_number=order.order_number))
    return f"{url}?tab={tab}" if tab else url


def _quantities(form) -> tuple[dict[str, int], list[tuple[str, int]]]:
    """qty_<retailer id> for the order's dishes; add_id/add_qty pairs for new ones."""
    quantities = {}
    for key, value in form.multi_items():
        if key.startswith("qty_"):
            try:
                quantities[key[4:]] = max(0, int(str(value or 0)))
            except ValueError:
                raise order_edit.EditError("Quantities must be whole numbers.")
    adds = []
    for rid, qty in zip(form.getlist("add_id"), form.getlist("add_qty")):
        try:
            adds.append((str(rid or ""), max(0, int(str(qty or 0) or 0))))
        except ValueError:
            raise order_edit.EditError("Quantities must be whole numbers.")
    return quantities, adds


async def _page(request: Request, session: AsyncSession, order: Order, customer, user,
                **extra):
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    menu = (await session.execute(
        select(MenuItem.retailer_id, MenuItem.name, MenuItem.price)
        .where(MenuItem.is_available.is_(True)).order_by(MenuItem.name))).all()
    left = order_edit.money(Decimal(order.total or 0) - Decimal(order.refund_amount or 0))
    tab = extra.pop("tab", None) or request.query_params.get("tab") or "details"
    return render(request, "admin/order_edit.html", {
        "order": order, "customer": customer, "outlet": outlet,
        "tab": tab if tab in ("details", "status", "dishes", "test", "history") else "details",
        "stages": order_edit.STAGES, "slots": await order_edit.slot_choices(session, order),
        "menu": menu, "paid": order_edit.is_paid(order), "left": left,
        "can_money": user.is_admin, "rider_booked": order_edit.rider_booked(order),
        "edits": list(reversed(order.edits or [])), "top_ups": order.top_ups or [],
        "current_user": user, **extra,
    })


@router.get("/{order_number}/edit", name="admin_order_edit")
async def edit_page(request: Request, order_number: str,
                    session: AsyncSession = Depends(get_session),
                    current_user: AdminUser = Depends(require_admin)):
    order, customer = await _load(session, order_number)
    if order is None:
        return redirect(str(request.url_for("admin_orders")),
                        flash=("error", f"Order {order_number} not found."))
    return await _page(request, session, order, customer, current_user)


async def _done(request, session, order, tab, notes, ok):
    await session.commit()
    if notes:
        return redirect(_edit_url(request, order, tab), flash=("warning", ok + " " + " ".join(notes)))
    return redirect(_edit_url(request, order, tab), flash=("success", ok))


@router.post("/{order_number}/edit/details", name="admin_order_edit_details")
async def edit_details(request: Request, order_number: str,
                       session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    order, customer = await _load(session, order_number)
    if order is None:
        return redirect(str(request.url_for("admin_orders")), flash=("error", "Order not found."))
    form = await request.form()
    notes = await order_edit.edit_details(session, order, customer, dict(form), _who(current_user))
    if notes == ["Nothing changed."]:
        return redirect(_edit_url(request, order, "details"), flash=("success", "Nothing changed."))
    return await _done(request, session, order, "details", notes, "Delivery details saved.")


@router.post("/{order_number}/edit/status", name="admin_order_edit_status")
async def edit_status(request: Request, order_number: str,
                      session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    order, _ = await _load(session, order_number)
    if order is None:
        return redirect(str(request.url_for("admin_orders")), flash=("error", "Order not found."))
    form = await request.form()
    try:
        notes = await order_edit.set_status(session, order, str(form.get("stage") or ""),
                                            _who(current_user))
    except order_edit.EditError as exc:
        return redirect(_edit_url(request, order, "status"), flash=("error", str(exc)))
    if notes and notes[0].startswith("The order is already"):
        return redirect(_edit_url(request, order, "status"), flash=("success", notes[0]))
    return await _done(request, session, order, "status", notes,
                       f"Status is now {order.stage}. The customer was not messaged.")


@router.post("/{order_number}/edit/slot", name="admin_order_edit_slot")
async def edit_slot(request: Request, order_number: str,
                    session: AsyncSession = Depends(get_session),
                    current_user: AdminUser = Depends(require_admin)):
    order, _ = await _load(session, order_number)
    if order is None:
        return redirect(str(request.url_for("admin_orders")), flash=("error", "Order not found."))
    form = await request.form()
    try:
        notes = await order_edit.change_slot(session, order, str(form.get("slot_id") or ""),
                                             _who(current_user), overbook=bool(form.get("overbook")))
    except order_edit.EditError as exc:
        return redirect(_edit_url(request, order, "status"), flash=("error", str(exc)))
    if notes and notes[0].startswith("The order is already"):
        return redirect(_edit_url(request, order, "status"), flash=("success", notes[0]))
    return await _done(request, session, order, "status", notes,
                       f"Moved to {order.slot_label}. The customer was not messaged.")


@router.post("/{order_number}/edit/refund", name="admin_order_edit_refund")
async def edit_refund(request: Request, order_number: str,
                      session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """First press shows the amount to confirm; Confirm makes the refund."""
    order, customer = await _load(session, order_number)
    if order is None:
        return redirect(str(request.url_for("admin_orders")), flash=("error", "Order not found."))
    if not current_user.is_admin:
        return redirect(_edit_url(request, order, "status"),
                        flash=("error", "Only an admin can refund."))
    form = await request.form()
    amount = _amount(form.get("amount"))
    reason = " ".join(str(form.get("reason") or "").split())[:300]
    if amount is None:
        return redirect(_edit_url(request, order, "status"), flash=("error", "Enter the amount to refund."))
    if not reason:
        return redirect(_edit_url(request, order, "status"), flash=("error", "Say why it is refunded."))
    if form.get("confirm") != "1":
        return await _page(request, session, order, customer, current_user, tab="status",
                           confirm_refund={"amount": amount, "reason": reason})
    try:
        got = await order_edit.refund(session, order, customer, amount, reason, _who(current_user))
    except order_edit.EditError as exc:
        return redirect(_edit_url(request, order, "status"), flash=("error", str(exc)))
    except Exception as exc:                   # the gateway refused: no money moved
        log.error("order_edit_refund_failed", order_number=order.order_number, error=str(exc)[:300])
        await session.rollback()
        return redirect(_edit_url(request, order, "status"),
                        flash=("error", f"The refund did not go through: {str(exc)[:200]}"))
    return await _done(request, session, order, "status", [],
                       f"Refunded {got}. The customer gets the usual refund message.")


@router.post("/{order_number}/edit/dishes", name="admin_order_edit_dishes")
async def edit_dishes(request: Request, order_number: str,
                      session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """Check shows the new bill and what it means for money; Confirm saves it
    (and refunds or sends the payment link for the difference)."""
    order, customer = await _load(session, order_number)
    if order is None:
        return redirect(str(request.url_for("admin_orders")), flash=("error", "Order not found."))
    form = await request.form()
    try:
        quantities, adds = _quantities(form)
        bill = await order_edit.quote_dishes(session, order, quantities, adds)
    except order_edit.EditError as exc:
        return redirect(_edit_url(request, order, "dishes"), flash=("error", str(exc)))
    if not bill.changes:
        return redirect(_edit_url(request, order, "dishes"), flash=("success", "Nothing changed."))
    money_step = bill.paid and bill.difference != 0
    if money_step and not current_user.is_admin:
        return redirect(_edit_url(request, order, "dishes"), flash=(
            "error", "This changes what the customer pays: only an admin can save it."))
    if form.get("confirm") != "1":
        return await _page(request, session, order, customer, current_user, tab="dishes",
                           quote=bill, quote_fields=[(k, v) for k, v in form.multi_items()
                                                     if k != "confirm"])
    # The bill must still be the one the team confirmed.
    if str(bill.difference) != str(form.get("expect") or ""):
        return redirect(_edit_url(request, order, "dishes"), flash=(
            "error", "The order changed while you were looking: check the new bill again."))
    who = _who(current_user)
    if not bill.paid:
        notes = await order_edit.save_unpaid_dishes(session, order, bill, who)
        return await _done(request, session, order, "dishes", notes,
                           f"Dishes saved. New total {bill.total}.")
    if bill.difference < 0:
        try:
            order_edit.apply_bill(order, bill, who)
            got = await order_edit.refund(session, order, customer, -bill.difference,
                                          "Dishes taken off the order", who)
        except Exception as exc:
            log.error("order_edit_dishes_refund_failed", order_number=order.order_number,
                      error=str(exc)[:300])
            await session.rollback()
            return redirect(_edit_url(request, order, "dishes"), flash=(
                "error", f"Nothing was saved: the refund did not go through ({str(exc)[:200]})."))
        return await _done(request, session, order, "dishes", [],
                           f"Dishes saved and {got} refunded to the customer.")
    if bill.difference > 0:
        try:
            order_edit.apply_bill(order, bill, who)
            entry = await order_edit.send_top_up(session, order, customer, bill.difference, who)
        except Exception as exc:
            log.error("order_edit_top_up_failed", order_number=order.order_number,
                      error=str(exc)[:300])
            await session.rollback()
            return redirect(_edit_url(request, order, "dishes"), flash=(
                "error", f"Nothing was saved: the payment link could not be sent ({str(exc)[:200]})."))
        return await _done(request, session, order, "dishes", [],
                           f"Dishes saved. Payment link for {entry['amount']} sent on WhatsApp "
                           f"({entry['number']}).")
    order_edit.apply_bill(order, bill, who)
    return await _done(request, session, order, "dishes", [], "Dishes saved; the bill is the same.")


@router.post("/{order_number}/edit/test", name="admin_order_edit_test")
async def edit_test(request: Request, order_number: str,
                    session: AsyncSession = Depends(get_session),
                    current_user: AdminUser = Depends(require_admin)):
    order, _ = await _load(session, order_number)
    if order is None:
        return redirect(str(request.url_for("admin_orders")), flash=("error", "Order not found."))
    form = await request.form()
    flag = form.get("marked_test") == "1"
    order_edit.mark_test(order, flag, _who(current_user))
    return await _done(request, session, order, "test", [],
                       "Marked as a test order: left out of every figure." if flag
                       else "Counted in the figures again.")
