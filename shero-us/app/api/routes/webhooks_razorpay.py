"""Razorpay webhook: DST India's payments.

Set up in the Razorpay Dashboard -> Accounts & Settings -> Webhooks:

    URL     https://<domain>/dst/webhooks/razorpay     (the business's own prefix)
    Secret  the value of DST_RAZORPAY_WEBHOOK_SECRET
    Events  payment_link.paid and refund.processed (payment_link.expired and
            .cancelled optional). refund.processed records a refund the team
            made in Razorpay's own dashboard (17 Dec 2026: without it, two
            orders refunded there on 6 Dec still read as paid here).

The URL is under the business that uses Razorpay (app/core/tenants.py), so its
own settings and database answer it. A business on Stripe refuses every call
here, and so does a bad signature: nothing is read before the signature
checks out.

The order is found by the payment link's id (stored when the link was made),
else by the order number in the link's notes. Paying is idempotent, so
Razorpay's retries - and the customer's own signed return to /pay/success,
which may confirm first - are safe. An expired or cancelled link goes through
the same check as the expiry job, which asks Razorpay itself.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.exceptions import PaymentError
from app.core.logging import get_logger
from app.db.models import Customer, Order, PaymentStatus
from app.db.session import get_session, session_scope
from app.integrations import payment_gateway
from app.integrations.razorpay_gw import checkout as razorpay_checkout
from app.services import orders as order_service
from app.services import payment_methods, payments

log = get_logger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

PAID_EVENTS = {"payment_link.paid"}
CLOSED_EVENTS = {"payment_link.expired", "payment_link.cancelled"}
REFUND_EVENTS = {"refund.processed"}


@router.post("/razorpay", name="razorpay_webhook", status_code=status.HTTP_200_OK)
async def razorpay_webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
    signature: str | None = Header(default=None, alias="X-Razorpay-Signature"),
) -> dict:
    if not payment_gateway.uses_razorpay():
        # This business pays through Stripe: Razorpay has nothing to say here.
        log.warning("razorpay_webhook_refused", reason="business does not use Razorpay")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Razorpay is not used here")

    payload = await request.body()
    try:
        event = razorpay_checkout.verify_webhook(payload, signature)
    except PaymentError as exc:
        log.warning("razorpay_webhook_rejected", error=str(exc))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc

    kind = str(event.get("event") or "")
    log.info("razorpay_webhook_received", kind=kind)
    if kind not in PAID_EVENTS | CLOSED_EVENTS | REFUND_EVENTS:
        return {"status": "ignored", "type": kind}

    body = event.get("payload") or {}
    result = await _apply(session, kind, body)
    if result.get("reason") == "order not found":
        # One Razorpay account, one webhook URL: a business on this one's
        # WhatsApp number with the same account (S&S India on SMO India's)
        # has its orders in its own database.
        for guest in _guests_on_this_account():
            with tenants.use(guest):
                async with session_scope() as own:
                    found = await _apply(own, kind, body)
            if found.get("reason") != "order not found":
                return {**found, "business": guest.key}
    return result


def _guests_on_this_account() -> list:
    here_key = settings.razorpay_key_id
    found = []
    for guest in tenants.enabled():
        if guest.channel_of != tenants.current().key:
            continue
        with tenants.use(guest):
            if settings.razorpay_key_id == here_key:
                found.append(guest)
    return found


async def _apply(session: AsyncSession, kind: str, body: dict) -> dict:
    """The event, for an order in this business's database."""
    if kind in REFUND_EVENTS:
        return await _refund(session, (body.get("refund") or {}).get("entity") or {})
    link = (body.get("payment_link") or {}).get("entity") or {}
    payment = (body.get("payment") or {}).get("entity") or {}

    order = await find_order(session, link)
    if order is None:
        # Not ours, or a test event fired from the Razorpay dashboard.
        log.warning("razorpay_webhook_no_order", link_id=link.get("id"))
        return {"status": "ignored", "reason": "order not found"}
    customer = await session.get(Customer, order.customer_id)
    if customer is None:
        log.error("razorpay_webhook_no_customer", order_number=order.order_number)
        return {"status": "ignored", "reason": "customer not found"}

    if kind in PAID_EVENTS:
        amount = payment.get("amount")
        paid = await payments.handle_payment_success(
            session, order, customer, payment_intent_id=payment.get("id") or None,
            amount=Decimal(str(amount)) / 100 if isinstance(amount, int) else None,
            currency=payment.get("currency"), method=payment_methods.from_razorpay(payment))
        return {"status": "ok", "type": kind, "paid": paid}

    # Expired or cancelled at Razorpay. The link is closed for good, but ask
    # Razorpay before giving the slot away, exactly as the expiry job does -
    # a payment can land in the same moment. Already settled: nothing to do.
    if order.payment_status in (PaymentStatus.PAID, PaymentStatus.EXPIRED,
                                PaymentStatus.REFUNDED):
        return {"status": "ok", "type": kind, "outcome": "skipped"}
    outcome = await payments.settle_lapsed_link(session, order, customer)
    return {"status": "ok", "type": kind, "outcome": outcome}


async def find_order(session: AsyncSession, link: dict) -> Order | None:
    """The order a payment link belongs to: by the link id we stored, else by
    the order number in its notes."""
    link_id = str(link.get("id") or "")
    if link_id:
        found = await order_service.get_by_stripe_session(session, link_id)
        if found is not None:
            return found
    number = str((link.get("notes") or {}).get("order_number") or "")
    if number:
        return await order_service.get_by_number(session, number)
    return None


async def _refund(session: AsyncSession, refund: dict) -> dict:
    """A refund Razorpay processed, whoever made it. One made here is already
    recorded under its id, so only one made in Razorpay's dashboard is added."""
    payment_id = str(refund.get("payment_id") or "")
    order = await order_service.get_by_payment_intent(session, payment_id) if payment_id else None
    if order is None:
        log.warning("razorpay_refund_no_order", refund_id=refund.get("id"))
        return {"status": "ignored", "reason": "order not found"}
    amount = refund.get("amount")
    if not isinstance(amount, int):
        return {"status": "ignored", "reason": "no amount"}
    created = refund.get("created_at")
    when = datetime.fromtimestamp(created, timezone.utc) if isinstance(created, int) else None
    added = await payments.record_outside_refund(
        session, order, str(refund.get("id") or ""), Decimal(amount) / 100, when,
        reason="Refunded in Razorpay's dashboard", by="Razorpay")
    return {"status": "ok", "type": "refund.processed", "recorded": added}
