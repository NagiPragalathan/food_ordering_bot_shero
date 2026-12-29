"""Outlet operations API (spec steps 17-18), for the business's own systems.

The "backend" orders are marked in and the kitchen and menu switches are
flipped from, behind each business's shared `X-Ops-Key` header:

    GET  /ops/orders                              the kitchen queue
    POST /ops/orders/{n}/accepted                 the kitchen took it (a time)
    POST /ops/orders/{n}/preparing                the kitchen is cooking (a time)
    POST /ops/orders/{n}/notify-kitchen           send the kitchen's WhatsApp alert now
    POST /ops/orders/{n}/reassign                 move it to another kitchen
    POST /ops/orders/{n}/ready                    Food Ready (+ a Shiprocket rider)
    POST /ops/orders/{n}/out-for-delivery         Out for Delivery
    POST /ops/orders/{n}/delivered                Delivered
    POST /ops/orders/{n}/cancel                   cancel before delivery, refund in full
    POST /ops/orders/{n}/refund                   refund after delivery, all or part
    PUT  /ops/kitchens/{code}/active              a kitchen on or off
    PUT  /ops/menu/{sku}                          a dish on or off, its price
    PUT  /ops/kitchens/{code}/menu/{sku}          a dish on or off at one kitchen only (US)
    PUT  /ops/kitchens/{code}/menu                the same for up to 200 dishes (US)
    GET  /ops/kitchens/{code}/menu                every dish as that kitchen offers it (US)

Each stage change notifies the customer on the matching approved template,
mirrors the stage into Zoho and goes out on the status webhook
(services/ops_webhooks.py). Repeating a call changes nothing ("changed":
false) and sends nothing twice.

A shared key is adequate for a few trusted systems; if this ever becomes a
multi-user dashboard, move it behind real per-user auth.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import guards, tenants
from app.core.security import same_secret
from app.core.config import settings
from app.core.exceptions import PaymentError
from app.core.logging import get_logger
from app.db.models import Category, Customer, MenuItem, Order, OrderStage, Outlet, PaymentStatus
from app.db.session import get_session
from app.integrations.gallabox import templates as tpl
from app.integrations.gallabox.client import gallabox
from app.services import (crm_sync, dispatch, kitchen_admin, kitchen_alerts, kitchen_dishes,
                          loyalty, menu_admin, ops_webhooks, order_updates, shadowfax_booking,
                          shiprocket_booking, slots)
from app.integrations import payment_gateway
from app.services import kitchen as kitchen_service
from app.services import orders as order_service
from app.services import payments

log = get_logger(__name__)
router = APIRouter(prefix="/ops", tags=["ops"])

WITH_KITCHEN = (str(OrderStage.PAID_SLOT_BOOKED), str(OrderStage.SENT_TO_KITCHEN))
ENDED = (str(OrderStage.DELIVERED), str(OrderStage.CANCELLED), str(OrderStage.REFUNDED))


def require_ops_key(request: Request, x_ops_key: str | None = Header(default=None)) -> None:
    """Shared-key auth, compared in constant time; 20 wrong keys from one
    address in 15 minutes and it waits (429)."""
    if not settings.ops_api_key:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "OPS_API_KEY is not configured")
    who = "ops|" + guards.client_of(request)
    if guards.API_KEYS.blocked(who):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many wrong keys; wait")
    if not x_ops_key or not same_secret(x_ops_key, settings.ops_api_key):
        guards.API_KEYS.failed(who)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid ops key")


class OrderSummary(BaseModel):
    order_number: str
    stage: str
    payment_status: str
    outlet: str | None = None
    customer_name: str | None = None
    contact_number: str | None = None
    delivery_address: str | None = None
    apartment_unit: str | None = None
    delivery_instructions: str | None = None
    slot_label: str | None = None
    items: list[dict] = Field(default_factory=list)
    total: str
    currency: str


class CancelRequest(BaseModel):
    amount: Decimal | None = Field(
        default=None, gt=0,
        description="Partial refund amount; omit for a full refund.",
    )
    reason: str | None = Field(default=None, max_length=300,
                               description="Why it was cancelled (cancel_reason).")


# The name the cancel body had before it carried a reason.
RefundRequest = CancelRequest


class AfterDeliveryRefund(BaseModel):
    amount: Decimal | None = Field(
        default=None, gt=0, max_digits=10, decimal_places=2,
        description="The amount to refund; omit to refund all that is left.")
    reason: str = Field(min_length=1, max_length=300,
                        description="Why (refund_reason). Required.")


class ReassignRequest(BaseModel):
    kitchen_code: str = Field(min_length=1, max_length=60,
                              description="The kitchen to move the order to (its code).")


class KitchenActive(BaseModel):
    is_active: bool = Field(description="true: taking orders; false: paused.")


class DishUpdate(BaseModel):
    is_available: bool | None = Field(default=None, description="On sale or not.")
    price: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2,
                                  description="The customer's price (MRP).")

    @model_validator(mode="after")
    def _something(self) -> "DishUpdate":
        if self.is_available is None and self.price is None:
            raise ValueError("send is_available, price, or both")
        return self


class KitchenDish(BaseModel):
    is_available: bool = Field(description="false: this kitchen does not offer the dish; "
                                           "true: it offers it again (its own OFF is removed).")


class KitchenDishItem(KitchenDish):
    sku: str = Field(min_length=1, max_length=120)


class KitchenMenu(BaseModel):
    items: list[KitchenDishItem] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _once_each(self) -> "KitchenMenu":
        seen: set[str] = set()
        for entry in self.items:
            key = entry.sku.strip().lower()
            if key in seen:
                raise ValueError(f"sku {entry.sku} is listed twice")
            seen.add(key)
        return self


@router.get("/orders", response_model=list[OrderSummary],
            dependencies=[Depends(require_ops_key)])
async def list_kitchen_orders(
    outlet_code: str | None = None,
    stage: str | None = None,
    limit: int = 50,
    session: AsyncSession = Depends(get_session),
) -> list[OrderSummary]:
    """Paid orders for the kitchen queue, newest first."""
    query = select(Order).where(Order.payment_status == PaymentStatus.PAID)

    if stage:
        query = query.where(Order.stage == stage)
    if outlet_code:
        outlet = await session.execute(
            select(Outlet).where(Outlet.code == outlet_code)
        )
        found = outlet.scalar_one_or_none()
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown outlet code")
        query = query.where(Order.outlet_id == found.id)

    query = query.order_by(Order.created_at.desc()).limit(min(limit, 200))
    result = await session.execute(query)

    summaries = []
    for order in result.scalars():
        customer = await session.get(Customer, order.customer_id)
        outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
        summaries.append(_summarise(order, customer, outlet))
    return summaries


# --- the kitchen's steps ------------------------------------------------------------------
@router.post("/orders/{order_number}/accepted", dependencies=[Depends(require_ops_key)])
async def mark_accepted(order_number: str,
                        session: AsyncSession = Depends(get_session)) -> dict:
    """The kitchen accepted the order: kitchen_accepted_at. An order still at
    Paid & Slot Booked moves to Sent to Kitchen (it is with the kitchen)."""
    order, _ = await _load(session, order_number)
    _with_kitchen(order, "accept")
    now = datetime.now(timezone.utc)
    changed = order.kitchen_accepted_at is None
    order.kitchen_accepted_at = order.kitchen_accepted_at or now
    changed |= await _to_kitchen(session, order)
    return {"order_number": order.order_number, "stage": order.stage, "changed": changed,
            "kitchen_accepted_at": _iso(order.kitchen_accepted_at)}


@router.post("/orders/{order_number}/preparing", dependencies=[Depends(require_ops_key)])
async def mark_preparing(order_number: str,
                         session: AsyncSession = Depends(get_session)) -> dict:
    """The kitchen started cooking: preparing_at (and kitchen_accepted_at, if
    /accepted was skipped). The stage stays Sent to Kitchen."""
    order, _ = await _load(session, order_number)
    _with_kitchen(order, "start preparing")
    now = datetime.now(timezone.utc)
    changed = order.preparing_at is None
    order.kitchen_accepted_at = order.kitchen_accepted_at or now
    order.preparing_at = order.preparing_at or now
    changed |= await _to_kitchen(session, order)
    return {"order_number": order.order_number, "stage": order.stage, "changed": changed,
            "kitchen_accepted_at": _iso(order.kitchen_accepted_at),
            "preparing_at": _iso(order.preparing_at)}


@router.post("/orders/{order_number}/notify-kitchen", dependencies=[Depends(require_ops_key)])
async def notify_kitchen(order_number: str,
                         session: AsyncSession = Depends(get_session)) -> dict:
    """Send the kitchen its WhatsApp order alert now: the first time, or
    again. An order at Paid & Slot Booked moves to Sent to Kitchen."""
    order, _ = await _load(session, order_number)
    _with_kitchen(order, "notify the kitchen about")
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    if outlet is None or not outlet.kitchen_whatsapp:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "The order's kitchen has no WhatsApp number (Kitchens page).")
    if not await kitchen_alerts.send_alert(session, order, again=True):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            "WhatsApp did not take the kitchen's message; try again.")
    return {"order_number": order.order_number, "stage": order.stage,
            "kitchen_code": outlet.code, "kitchen_notified_at": _iso(order.kitchen_notified_at)}


@router.post("/orders/{order_number}/reassign", dependencies=[Depends(require_ops_key)])
async def reassign_kitchen(order_number: str, body: ReassignRequest,
                           session: AsyncSession = Depends(get_session)) -> dict:
    """Move the order to another kitchen, before the food is ready.

    A courier already booked from the old kitchen is cancelled and booked
    again from the new one. A kitchen that already had the alert: the new
    one gets it now; otherwise it goes at its usual time, to the new one.
    The old kitchen is not messaged.
    """
    order, _ = await _load(session, order_number)
    _with_kitchen(order, "move")
    if order.ready_at:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "The food is already marked ready at its kitchen.")
    if order.pos_store_code:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"The order is with Shero POS store {order.pos_store_code}.")
    new = await _kitchen(session, body.kitchen_code)
    old = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    if old is not None and old.id == new.id:
        return {"order_number": order.order_number, "kitchen_code": new.code, "changed": False}

    had_courier = bool(order.uber_delivery_id) and (
        order.uber_delivery_status or "") not in dispatch.DONE
    if had_courier and not await dispatch.cancel(order):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            "Uber did not cancel the courier booked from the old kitchen, so "
                            f"the order stays there: {order.uber_dispatch_error}")
    if shiprocket_booking.can_cancel(order):
        released = await shiprocket_booking.cancel_booking(session, order)
        if not released.ok:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                                f"Shiprocket did not cancel the rider: {released.message}")
    if shadowfax_booking.can_cancel(order):
        released = await shadowfax_booking.cancel_booking(session, order)
        if not released.ok:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                                f"Shadowfax did not cancel the rider: {released.message}")

    order.outlet_id = new.id
    await session.flush()
    log.info("order_kitchen_changed", order_number=order.order_number,
             old=old.code if old else None, new=new.code)

    courier = None
    if had_courier:
        order.uber_delivery_id = None
        order.uber_delivery_status = order.uber_tracking_url = None
        order.uber_fee = order.uber_dispatch_error = order.uber_retry_stopped_at = None
        booked = await dispatch.dispatch(session, order)
        courier = "booked" if booked else f"not booked: {order.uber_dispatch_error}"

    if order.kitchen_notified_at:
        alert = ("sent" if await kitchen_alerts.send_alert(session, order, again=True)
                 else "not sent; call /notify-kitchen to try again")
    else:
        alert = "goes at its usual time" if order.kitchen_notify_at else "not scheduled"
    ops_webhooks.kitchen_changed(session, order, old.code if old else None, new.code)
    await session.flush()
    return {"order_number": order.order_number, "stage": order.stage, "changed": True,
            "previous_kitchen_code": old.code if old else None, "kitchen_code": new.code,
            "kitchen_active": new.is_active, "kitchen_alert": alert, "courier": courier}


@router.post("/orders/{order_number}/ready",
             dependencies=[Depends(require_ops_key)])
async def mark_food_ready(
    order_number: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The kitchen's food is ready: the customer hears (Food Ready); with
    Shiprocket connected a rider is booked too (order_updates.mark_ready)."""
    order, _ = await _load(session, order_number)
    result = await order_updates.mark_ready(session, order)
    if not result.ok:
        raise HTTPException(status.HTTP_409_CONFLICT, result.message)
    return {"order_number": order.order_number, "stage": order.stage,
            "ready_at": order.ready_at.isoformat() if order.ready_at else None,
            "message": result.message}


@router.post("/orders/{order_number}/out-for-delivery",
             dependencies=[Depends(require_ops_key)])
async def mark_out_for_delivery(
    order_number: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Step 18: outlet marks the order out for delivery. With Uber, its
    courier's pickup does this by itself (dispatch.track)."""
    return await _transition(
        session, order_number, OrderStage.OUT_FOR_DELIVERY)


@router.post("/orders/{order_number}/delivered",
             dependencies=[Depends(require_ops_key)])
async def mark_delivered(
    order_number: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Step 18: outlet marks the order delivered. With Uber, its courier's
    drop-off does this by itself (dispatch.track).

    The feedback request is not sent here - the scheduler sends it 30 minutes
    later (spec step 19).
    """
    return await _transition(
        session, order_number, OrderStage.DELIVERED)


@router.post("/orders/{order_number}/cancel",
             dependencies=[Depends(require_ops_key)])
async def cancel_order(
    order_number: str,
    body: CancelRequest | None = None,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Cancel an order before delivery and refund it (in full, or `amount`).
    A booked Uber courier or Shiprocket rider is cancelled too. A delivered
    order is refunded with /refund instead."""
    order, customer = await _load(session, order_number)
    if order.stage in (str(OrderStage.CANCELLED), str(OrderStage.REFUNDED)):
        return {"order_number": order.order_number, "stage": order.stage,
                "refunded": order.payment_status == PaymentStatus.REFUNDED, "changed": False}
    if order.stage == str(OrderStage.DELIVERED):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "The order is delivered: refund it with /refund instead.")
    reason = (body.reason or "").strip() if body else ""

    if reason:
        order.cancel_reason = reason[:300]
    order_service.set_stage(order, OrderStage.CANCELLED)
    await session.flush()

    # 1. The courier is not needed any more: Uber's (Shero US), Shiprocket's
    # or Shadowfax's. One that could not be cancelled is said in the answer:
    # a rider may still turn up.
    courier_ok = True
    if order.uber_delivery_id and (order.uber_delivery_status or "") not in dispatch.DONE:
        cancelled = await dispatch.cancel(order)
        courier_ok = courier_ok and cancelled
        log.info("cancel_uber_released", order_number=order_number, ok=cancelled)
    if shiprocket_booking.can_cancel(order):
        released = await shiprocket_booking.cancel_booking(session, order)
        courier_ok = courier_ok and released.ok
        log.info("cancel_shiprocket_released", order_number=order_number, ok=released.ok,
                 message=released.message)
    if shadowfax_booking.can_cancel(order):
        released = await shadowfax_booking.cancel_booking(session, order)
        courier_ok = courier_ok and released.ok
        log.info("cancel_shadowfax_released", order_number=order_number, ok=released.ok,
                 message=released.message)
    if not courier_ok:
        log.error("cancel_courier_not_released", order_number=order_number)

    # 2. The money. Not paid: close the link so it cannot be paid now, and
    # give back the points and the slot it held.
    refunded = False
    link_closed = None
    if order.payment_status == PaymentStatus.PAID:
        # The cancel (and the courier's) stands even if the refund fails.
        await session.commit()
        try:
            refunded = await payments.refund_order(
                session, order, customer, body.amount if body else None,
                reason=reason or "Order cancelled")
        except PaymentError as exc:
            log.error("cancel_refund_failed", order_number=order_number,
                      error=str(exc))
            raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                                f"order cancelled but refund failed: {exc}") from exc
    elif order.payment_status != PaymentStatus.REFUNDED:
        link_closed = await _close_unpaid(session, order)

    # 3. Then tell the customer and Zoho; neither undoes the cancel.
    try:
        await gallabox.send_template(
            customer.whatsapp_number, tpl.ORDER_CANCELLED, order.order_number)
    except Exception as exc:  # noqa: BLE001
        log.error("cancel_message_failed", order_number=order_number, error=str(exc))
    try:
        await crm_sync.push_order_stage(order, OrderStage(order.stage))
    except Exception as exc:  # noqa: BLE001
        log.error("cancel_crm_failed", order_number=order_number, error=str(exc))
    answer = {"order_number": order.order_number, "stage": order.stage,
              "refunded": refunded, "changed": True,
              "refund_amount": f"{order.refund_amount:.2f}" if order.refund_amount else None,
              "cancel_reason": order.cancel_reason,
              "courier": "released" if courier_ok else "cancel_failed"}
    if link_closed is not None:
        answer["payment_link"] = "closed" if link_closed else "close_failed"
    return answer


async def _close_unpaid(session: AsyncSession, order) -> bool:
    """A cancelled order nobody paid for: its payment link closed, its loyalty
    points and slot hold given back. False when the link could not be closed."""
    closed = True
    if order.stripe_session_id:
        try:
            await payment_gateway.current().expire_session(order.stripe_session_id)
        except Exception as exc:  # noqa: BLE001 - the cancel stands; said in the answer
            closed = False
            log.error("cancel_link_not_closed", order_number=order.order_number, error=str(exc))
    order.payment_status = PaymentStatus.EXPIRED
    await loyalty.release(session, order, reason="Order cancelled")
    await slots.release_holds_for_order(session, order.id, reason="cancelled")
    await session.flush()
    return closed


@router.post("/orders/{order_number}/refund", dependencies=[Depends(require_ops_key)])
async def refund_after_delivery(order_number: str, body: AfterDeliveryRefund,
                                session: AsyncSession = Depends(get_session)) -> dict:
    """Refund a delivered order, all that is left or part of it (`amount`),
    as often as needed up to what the customer paid. The order stays
    Delivered; the customer gets the Refund Processed message. Real money:
    the same amount again within two minutes is refused as a repeat. An order
    paid with a test payment is refunded on paper only (`test`: true)."""
    order, customer = await _load(session, order_number)
    try:
        amount = await payments.refund_delivered(session, order, customer, body.amount,
                                                 body.reason.strip())
    except payments.RefundRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except PaymentError as exc:
        log.error("refund_after_delivery_failed", order_number=order_number, error=str(exc))
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"refund failed: {exc}") from exc
    last = (order.refunds or [{}])[-1]
    return {"order_number": order.order_number, "stage": order.stage,
            "payment_status": str(order.payment_status), "refunded": f"{amount:.2f}",
            "refund_amount": f"{order.refund_amount:.2f}",
            "left_to_refund": f"{Decimal(order.total or 0) - order.refund_amount:.2f}",
            "refund_id": last.get("refund_id"), "refund_reason": order.refund_reason,
            "test": bool(last.get("test"))}


# --- kitchens and dishes ------------------------------------------------------------------
@router.put("/kitchens/{code}/active", dependencies=[Depends(require_ops_key)])
async def set_kitchen_active(code: str, body: KitchenActive,
                             session: AsyncSession = Depends(get_session)) -> dict:
    """Pause a kitchen (no new customer is matched to it) or resume it, as the
    Kitchens page's Taking orders switch does. Its paid orders carry on."""
    _not_pos_mode()
    kitchen = await _kitchen(session, code)
    changed = bool(kitchen.is_active) != body.is_active
    await kitchen_admin.set_active(session, kitchen, body.is_active)
    taking = len(await kitchen_service.active_kitchens(session))
    log.info("ops_kitchen_active", outlet=kitchen.code, active=body.is_active, changed=changed)
    return {"kitchen_code": kitchen.code, "name": kitchen.name, "is_active": kitchen.is_active,
            "changed": changed, "kitchens_taking_orders": taking}


@router.put("/menu/{sku}", dependencies=[Depends(require_ops_key)])
async def update_dish(sku: str, body: DishUpdate,
                      session: AsyncSession = Depends(get_session)) -> dict:
    """A dish on or off (is_available) and/or its price, as the Menu page
    does; Zoho's Product follows. Carts already paid keep their price."""
    _not_pos_mode()
    item = (await session.execute(
        select(MenuItem).options(selectinload(MenuItem.category).selectinload(Category.cuisine))
        .where(func.lower(MenuItem.retailer_id) == sku.strip().lower()))).scalar_one_or_none()
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No dish with that sku.")
    before = (item.is_available, Decimal(item.price))
    try:
        await menu_admin.update_item(
            session, item, is_available=body.is_available,
            price=f"{body.price:.2f}" if body.price is not None else None)
    except menu_admin.MenuEditError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    changed = before != (item.is_available, Decimal(item.price))
    if changed:
        await _mirror_to_zoho(item)
    log.info("ops_dish_updated", sku=item.retailer_id, available=item.is_available,
             price=str(item.price), changed=changed)
    return {"sku": item.retailer_id, "name": item.name, "is_available": item.is_available,
            "price": f"{item.price:.2f}", "currency": (item.currency or settings.currency).upper(),
            "changed": changed}


# --- one dish at one kitchen (Shero USA, 22 Dec 2026; services/kitchen_dishes) ---------------
@router.put("/kitchens/{code}/menu/{sku}", dependencies=[Depends(require_ops_key)])
async def set_kitchen_dish(code: str, sku: str, body: KitchenDish,
                           session: AsyncSession = Depends(get_session)) -> dict:
    """Switch one dish off at one kitchen only, or on again there. The dish's
    own switch (PUT /ops/menu/{sku}) still decides first: an ON here never
    overrides its OFF. Orders already placed are not changed."""
    _us_only()
    _not_pos_mode()
    kitchen = await _kitchen(session, code)
    item = await _dish(session, sku)
    changed = await kitchen_dishes.set_available(session, kitchen, item, body.is_available)
    now = await kitchen_dishes.state(session, kitchen, item)
    log.info("ops_kitchen_dish", outlet=kitchen.code, sku=item.retailer_id,
             available=body.is_available, changed=changed)
    return {"kitchen": kitchen.code, "sku": item.retailer_id, "name": item.name,
            "is_available": body.is_available, "global_available": now.global_available,
            "effective": now.effective, "changed": changed}


@router.put("/kitchens/{code}/menu", dependencies=[Depends(require_ops_key)])
async def set_kitchen_menu(code: str, body: KitchenMenu,
                           session: AsyncSession = Depends(get_session)) -> dict:
    """The same for up to 200 dishes at once. All or nothing: one unknown sku
    and nothing is changed (404, listing them)."""
    _us_only()
    _not_pos_mode()
    kitchen = await _kitchen(session, code)
    keys = [entry.sku.strip().lower() for entry in body.items]
    items = {i.retailer_id.lower(): i for i in (await session.execute(
        select(MenuItem).where(func.lower(MenuItem.retailer_id).in_(keys)))).scalars()}
    unknown = [entry.sku for entry, key in zip(body.items, keys) if key not in items]
    if unknown:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "No dish with these skus (nothing was changed): "
                            + ", ".join(unknown[:50]))
    results = []
    for entry, key in zip(body.items, keys):
        item = items[key]
        changed = await kitchen_dishes.set_available(session, kitchen, item, entry.is_available)
        now = await kitchen_dishes.state(session, kitchen, item)
        results.append({"sku": item.retailer_id, "name": item.name,
                        "is_available": entry.is_available,
                        "global_available": now.global_available,
                        "effective": now.effective, "changed": changed})
    count = sum(1 for r in results if r["changed"])
    log.info("ops_kitchen_menu", outlet=kitchen.code, items=len(results), changed=count)
    return {"kitchen": kitchen.code, "items": results, "changed": count}


@router.get("/kitchens/{code}/menu", dependencies=[Depends(require_ops_key)])
async def kitchen_menu(code: str, session: AsyncSession = Depends(get_session)) -> dict:
    """Every dish as this kitchen offers it. kitchen_available is false when
    the kitchen has switched the dish off, null when it follows the dish's own
    switch; effective is whether a customer can order it there."""
    _us_only()
    kitchen = await _kitchen(session, code)
    return {"kitchen": kitchen.code, "name": kitchen.name, "is_active": kitchen.is_active,
            "items": [d.as_json() for d in await kitchen_dishes.menu_of(session, kitchen)]}


# --- internals ---------------------------------------------------------------
async def _transition(session: AsyncSession, order_number: str,
                      stage: OrderStage) -> dict:
    order, _ = await _load(session, order_number)
    if order.stage != str(stage):
        # Out for delivery / Delivered only for a paid order still on its way:
        # never an unpaid, cancelled or refunded one (the customer would be
        # told their food is coming, and asked for feedback).
        if order.payment_status != PaymentStatus.PAID:
            raise HTTPException(status.HTTP_409_CONFLICT, "The order is not paid.")
        if order.stage not in (*WITH_KITCHEN, str(OrderStage.OUT_FOR_DELIVERY)):
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"The order is {order.stage}: it cannot be {stage} now.")

    # Idempotent: a tablet double-tap must not send two notifications.
    changed = await order_updates.advance(session, order, stage)
    if changed:
        log.info("ops_stage_set", order_number=order.order_number, stage=str(stage))
    return {"order_number": order.order_number, "stage": order.stage,
            "changed": changed}


async def _load(session: AsyncSession,
                order_number: str) -> tuple[Order, Customer]:
    order = await order_service.get_by_number(session, order_number.upper())
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown order")

    customer = await session.get(Customer, order.customer_id)
    if customer is None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "order has no linked customer")
    return order, customer


def _with_kitchen(order: Order, doing: str) -> None:
    """Only a paid order not yet out of the kitchen."""
    if order.payment_status != PaymentStatus.PAID:
        raise HTTPException(status.HTTP_409_CONFLICT, "The order is not paid.")
    if order.stage not in WITH_KITCHEN:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"The order is {order.stage}: too late to {doing} it.")


async def _to_kitchen(session: AsyncSession, order: Order) -> bool:
    """Paid & Slot Booked -> Sent to Kitchen, when the kitchen says it has it."""
    if not order_service.set_stage(order, OrderStage.SENT_TO_KITCHEN):
        await session.flush()
        return False
    await session.flush()
    await crm_sync.push_order_stage(order, OrderStage.SENT_TO_KITCHEN)
    return True


async def _kitchen(session: AsyncSession, code: str) -> Outlet:
    kitchen = (await session.execute(select(Outlet).where(
        func.lower(Outlet.code) == code.strip().lower()))).scalar_one_or_none()
    if kitchen is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No kitchen with that code.")
    return kitchen


async def _dish(session: AsyncSession, sku: str) -> MenuItem:
    item = (await session.execute(select(MenuItem).where(
        func.lower(MenuItem.retailer_id) == sku.strip().lower()))).scalar_one_or_none()
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No dish with that sku.")
    return item


def _us_only() -> None:
    """The per-kitchen dish switch is Shero USA's (SMO US, and S&S USA at
    /ssus/ops/...); SMO India's kitchens take their dishes from the Shero POS."""
    if tenants.current().india:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not available for this business.")


def _not_pos_mode() -> None:
    from app.pos import live as pos_live

    if pos_live.enabled():
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "POS mode is on: the Shero POS runs the kitchens, dishes and "
                            "prices, so change them there.")


async def _mirror_to_zoho(item: MenuItem) -> None:
    """Keep the dish's Zoho Product current. Best effort, as on the Menu page."""
    from app.services import catalogue_sync, zoho_connect

    if not zoho_connect.is_connected():
        return
    try:
        await catalogue_sync.ensure_product(item)
    except Exception as exc:  # noqa: BLE001 - the dish is saved; Zoho catches up later
        log.warning("ops_dish_zoho_failed", sku=item.retailer_id, error=str(exc))


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _summarise(order: Order, customer: Customer | None,
               outlet: Outlet | None) -> OrderSummary:
    return OrderSummary(
        order_number=order.order_number,
        stage=order.stage,
        payment_status=order.payment_status,
        outlet=outlet.name if outlet else None,
        customer_name=customer.name if customer else None,
        contact_number=order.contact_number,
        delivery_address=order.delivery_address,
        apartment_unit=order.apartment_unit,
        delivery_instructions=order.delivery_instructions,
        slot_label=order.slot_label,
        items=order.items or [],
        total=f"{order.total:.2f}",
        currency=order.currency,
    )
