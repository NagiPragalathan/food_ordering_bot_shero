"""Stripe webhook (spec step 16).

Signature is verified before anything is read. Each event type maps to one
idempotent service call, so Stripe's at-least-once delivery is safe.

The order is located from `metadata.order_id`, which we set when creating the
session, falling back to the session or payment-intent id.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.exceptions import PaymentError
from app.core.logging import get_logger
from app.db.models import Customer, Order
from app.db.session import get_session, session_scope
from app.integrations.stripe_gw.checkout import verify_webhook
from app.services import orders as order_service
from app.services import payments

log = get_logger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

HANDLED_EVENTS = {
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.expired",
    "checkout.session.async_payment_failed",
    "payment_intent.payment_failed",
    "charge.refunded",
}


@router.post("/stripe", status_code=status.HTTP_200_OK)
async def stripe_webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
) -> dict:
    payload = await request.body()
    try:
        event = verify_webhook(payload, stripe_signature)
    except PaymentError as exc:
        log.warning("stripe_webhook_rejected", error=str(exc))
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    event_type = event["type"]
    obj = event["data"]["object"]
    log.info("stripe_webhook_received", type=event_type, id=event.get("id"))

    if event_type not in HANDLED_EVENTS:
        return {"status": "ignored", "type": event_type}

    # A Shero Food Training checkout (app/sft/payments.py), not an order.
    from app.sft import payments as sft_payments

    if sft_payments.is_sft(obj):
        return await sft_payments.handle_stripe(session, event_type, obj)

    # A party order's checkout (app/party/payments.py), not an ordering-bot order.
    from app.party import payments as party_payments

    if party_payments.is_party(obj):
        return await party_payments.handle_stripe(session, event_type, obj)

    result = await _for_order(session, event_type, obj)
    if result.get("reason") == "order not found":
        # A business on this Stripe account (S&S USA on SMO US's) has one
        # webhook address, this one: its orders are looked for in its own database.
        for guest in _guests_on_this_account():
            with tenants.use(guest):
                async with session_scope() as own:
                    found = await _for_order(own, event_type, obj)
            if found.get("reason") != "order not found":
                return {**found, "business": guest.key}
        # Not ours, or a test event fired from the Stripe dashboard.
        log.warning("stripe_webhook_no_order", type=event_type)
    return result


def _guests_on_this_account() -> list:
    """The businesses on this business's number that use its Stripe account."""
    here_key = settings.stripe_secret_key
    found = []
    for guest in tenants.enabled():
        if guest.channel_of != tenants.current().key:
            continue
        with tenants.use(guest):
            if settings.stripe_secret_key == here_key:
                found.append(guest)
    return found


async def _for_order(session: AsyncSession, event_type: str, obj: dict) -> dict:
    """The event, for an order in this business's database."""
    order = await _find_order(session, obj)
    if order is None:
        return {"status": "ignored", "reason": "order not found"}

    # A top-up (dishes added to a paid order by the team: services/order_edit):
    # its checkout carries the order's id, so it must be caught here, before
    # the order's own paid flow, which would confirm the order a second time.
    meta = obj.get("metadata") or {}
    number = str(meta.get("order_number") or obj.get("client_reference_id") or "")
    if number.startswith(f"{order.order_number}-T"):
        from app.services import order_edit
        if event_type in ("checkout.session.completed", "checkout.session.async_payment_succeeded") \
                and obj.get("payment_status") in ("paid", "no_payment_required"):
            await order_edit.handle_top_up_paid(session, order, number,
                                                _as_id(obj.get("payment_intent")),
                                                _major(obj.get("amount_total")))
        elif event_type == "checkout.session.expired":
            await order_edit.top_up_expired(order, number)
        return {"status": "ok", "type": event_type, "top_up": number}

    customer = await session.get(Customer, order.customer_id)
    if customer is None:
        log.error("stripe_webhook_no_customer", order_number=order.order_number)
        return {"status": "ignored", "reason": "customer not found"}

    match event_type:
        case "checkout.session.completed" | "checkout.session.async_payment_succeeded":
            # A session can complete without being paid when it uses a delayed
            # payment method, so the payment status is what we trust.
            if obj.get("payment_status") in ("paid", "no_payment_required"):
                _remember_email(customer, obj)
                await payments.handle_payment_success(
                    session, order, customer,
                    payment_intent_id=_as_id(obj.get("payment_intent")),
                    amount=_major(obj.get("amount_total")), currency=obj.get("currency"),
                )
            else:
                log.info("stripe_session_completed_unpaid",
                         order_number=order.order_number,
                         payment_status=obj.get("payment_status"))

        case "checkout.session.expired":
            await payments.handle_payment_expired(session, order, customer)

        case "checkout.session.async_payment_failed" | "payment_intent.payment_failed":
            await payments.handle_payment_failed(session, order, customer)

        case "charge.refunded":
            # Refunds we initiate are already recorded; this covers a refund
            # issued from the Stripe dashboard by hand.
            await _record_dashboard_refund(session, order, obj)

    return {"status": "ok", "type": event_type}


async def _find_order(session: AsyncSession, obj: dict) -> Order | None:
    metadata = obj.get("metadata") or {}

    order_id = metadata.get("order_id")
    if order_id:
        order = await order_service.get_order(session, order_id)
        if order:
            return order

    order_number = metadata.get("order_number") or obj.get("client_reference_id")
    if order_number:
        order = await order_service.get_by_number(session, order_number)
        if order:
            return order

    object_type = obj.get("object")
    if object_type == "checkout.session" and obj.get("id"):
        return await order_service.get_by_stripe_session(session, obj["id"])

    intent_id = _as_id(obj.get("payment_intent")) or (
        obj.get("id") if object_type == "payment_intent" else None
    )
    if intent_id:
        return await order_service.get_by_payment_intent(session, intent_id)

    return None


async def _record_dashboard_refund(session: AsyncSession, order: Order,
                                   charge: dict) -> None:
    """Mirror a refund that was issued outside this service."""
    from decimal import Decimal

    from app.db.models import OrderStage, PaymentStatus

    refunded_minor = charge.get("amount_refunded") or 0
    cumulative = Decimal(refunded_minor) / 100
    if cumulative <= Decimal(order.refund_amount or 0):
        return
    order.refund_amount = cumulative
    # When: the dashboard's Refunded card counts a refund on this day.
    from datetime import datetime, timezone
    order.refunded_at = datetime.now(timezone.utc)
    from app.services import loyalty
    if order.stage == OrderStage.DELIVERED and cumulative < Decimal(order.total or 0):
        # Part of a delivered order (the Ops API's /refund, or by hand): the
        # order stays Delivered, as /refund leaves it.
        await loyalty.refund(session, order)
        await session.flush()
        log.info("partial_refund_recorded_from_stripe", order_number=order.order_number,
                 amount=str(order.refund_amount))
        return
    order.payment_status = PaymentStatus.REFUNDED
    await loyalty.refund(session, order)
    if order.stage != OrderStage.DELIVERED:
        order_service.set_stage(order, OrderStage.REFUNDED)
    await session.flush()
    log.info("refund_recorded_from_stripe", order_number=order.order_number,
             amount=str(order.refund_amount))


def _major(minor):
    """Stripe's amount in cents as dollars, or None when it sent none."""
    from decimal import Decimal, InvalidOperation
    try:
        return Decimal(str(minor)) / 100 if minor is not None else None
    except InvalidOperation:
        return None


def _as_id(value) -> str | None:
    """Stripe sends a reference as either a bare id or an expanded object."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("id")
    return None


def _remember_email(customer: Customer, session_obj: dict) -> None:
    """The email the customer typed at Stripe checkout, kept when we had none,
    so the order's customer carries it (the integration API)."""
    details = session_obj.get("customer_details") or {}
    email = str((details.get("email") if isinstance(details, dict) else None)
                or session_obj.get("customer_email") or "").strip()
    if email and "@" in email and not (customer.email or "").strip():
        customer.email = email[:255]
        log.info("customer_email_from_checkout", customer_id=str(customer.id))
