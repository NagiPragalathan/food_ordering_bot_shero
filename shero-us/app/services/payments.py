"""Payment orchestration (spec steps 15-17).

Covers the whole money path: create the payment link, send it on the approved
template, chase it at 15 minutes, expire it at 30 and release the slot, then
react to whatever the payment service reports.

The payment service is the business's own (integrations/payment_gateway.py):
Stripe Checkout for Shero US, Razorpay Payment Links for DST India. Both are
called through the same functions, so nothing below depends on which.

Every handler here is idempotent. Stripe and Razorpay retry webhooks and may
deliver the same event more than once, so each one checks the current state
first and returns early if the transition has already happened.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import locale
from app.core.config import settings
from app.core.exceptions import IntegrationError, PaymentError
from app.core.logging import get_logger
from app.db.models import (
    ConversationStep,
    Customer,
    LeadStage,
    Order,
    OrderStage,
    PaymentStatus,
)
from app.integrations.gallabox import template_status
from app.integrations.gallabox import templates as tpl
from app.integrations.gallabox.sender import current_sender
from app.integrations import payment_gateway
# Kept by this name: it is Shero US's checkout, and payment_gateway.current()
# returns this same module object for a Stripe business.
from app.integrations.stripe_gw import checkout  # noqa: F401
from app.services import (capi, crm_sync, dispatch, kitchen_alerts, order_alerts, orders,
                          loyalty, promotions, slots)
from app.services.customers import advance, get_or_create_conversation

log = get_logger(__name__)

CENTS = Decimal("0.01")


async def send_payment_confirmation(customer: Customer, order: Order,
                                    outlet_name: str) -> bool:
    """Tell the customer their payment went through (spec step 16). No
    invoice: it goes once the order is delivered (services/order_updates.py).
    If the template is not approved the client sends the same words as an
    ordinary message (gallabox/fallback.py). Returns True when a message was
    accepted."""
    try:
        await current_sender().send_template(
            customer.whatsapp_number, tpl.PAYMENT_SUCCESS, order.order_number,
            amount_text(order), outlet_name, order.slot_label or "your chosen slot")
        return True
    except IntegrationError as exc:
        log.error("payment_success_message_failed", order_number=order.order_number,
                  error=str(exc))
        return False


async def send_preparing_message(customer: Customer, order: Order,
                                 outlet_name: str) -> bool:
    """"Your order is being prepared", right after the confirmation
    (SEND_PREPARING_MESSAGE: DST India). As ever, the same words go as an
    ordinary message until the template is approved."""
    if not settings.send_preparing_message:
        return False
    try:
        await current_sender().send_template(
            customer.whatsapp_number, tpl.ORDER_PREPARING, order.order_number, outlet_name)
        return True
    except IntegrationError as exc:
        log.error("preparing_message_failed", order_number=order.order_number, error=str(exc))
        return False


def amount_text(order: Order) -> str:
    """The amount for a template's "$..." slot: "42.50", or with a coupon
    "42.50 (you saved $7.50 with SHERO10)" - one line, as Meta requires. The
    savings are in the business's currency (locale.money): "$7.50", "₹50.00"."""
    details = []
    loyalty_amount = Decimal(order.loyalty_discount or 0)
    coupon_amount = Decimal(order.discount or 0) - loyalty_amount
    if coupon_amount > 0 and order.promo_code:
        details.append(f"you saved {locale.money(coupon_amount)} with {order.promo_code}")
    if loyalty_amount > 0:
        details.append(f"{order.loyalty_points} points saved {locale.money(loyalty_amount)}")
    if order.loyalty_earned:
        details.append(f"earned {order.loyalty_earned} points")
    return f"{order.total:.2f}" + (f" ({'; '.join(details)})" if details else "")



def payment_short_url(order_number: str) -> str:
    """Short redirect used on the Pay Now button.

    Stripe checkout URLs are far too long for a WhatsApp button, so the button
    points here and this service 302s to the real session (spec section 3 note).
    """
    return f"{settings.pay_redirect_base_url.rstrip('/')}/{order_number}"


# --- creating the link -------------------------------------------------------
async def create_payment_link(session: AsyncSession, order: Order,
                              customer: Customer, *, with_summary: bool = False) -> str:
    """Create the payment link (a Stripe session, or a Razorpay link), store
    it, and send the payment template.

    `with_summary` (the web page) sends the full order summary with Pay Now,
    Change menu and Update location instead of the short payment_link.
    """
    if payment_gateway.test_payment_for(customer.whatsapp_number):
        # A test number with test payments on: the test page, no gateway.
        result = payment_gateway.mock_session(order.order_number)
        log.info("test_payment_link", order_number=order.order_number)
    else:
        result = await _gateway_link(order, customer)

    order.stripe_session_id = result["id"]
    order.checkout_url = result["url"]
    order.payment_link_expires_at = result["expires_at"]
    order.payment_status = PaymentStatus.LINK_SENT
    await session.flush()

    if with_summary:
        await send_order_summary(order, customer)
    else:
        await _send_payment_link(order, customer)

    await crm_sync.advance_stage(customer, LeadStage.PAYMENT_LINK_SENT)
    log.info("payment_link_sent", order_number=order.order_number)
    await capi.record(session, capi.CHECKOUT, f"checkout:{order.order_number}",
                      capi.click_of(customer), value=order.total, currency=order.currency,
                      order_id=order.order_number)
    return result["url"]


async def _gateway_link(order: Order, customer: Customer) -> dict:
    """The real payment link: a Stripe session, or a Razorpay link."""
    if settings.is_production and payment_gateway.mock_mode():
        # No key on the live site: the demo checkout would hand out free food.
        log.error("payment_key_missing", order_number=order.order_number,
                  gateway=payment_gateway.name())
        raise PaymentError(f"{payment_gateway.name()} is not connected: no payment link")
    return await payment_gateway.current().create_checkout_session(
        order_id=str(order.id),
        order_number=order.order_number,
        items=order.items or [],
        delivery_fee=Decimal(order.delivery_fee),
        taxes_and_fees=Decimal(order.extra_fees) + Decimal(order.tax),
        currency=order.currency,
        customer_email=customer.email,
        customer_phone=customer.whatsapp_number,
        discount=Decimal(order.discount or 0),
        discount_label=("Coupon + loyalty" if order.promo_code else "Loyalty rewards") if order.loyalty_discount else (f"Coupon {order.promo_code}" if order.promo_code else None),
    )


async def _send_payment_link(order: Order, customer: Customer) -> None:
    await current_sender().send_template(
        customer.whatsapp_number,
        tpl.PAYMENT_LINK,
        customer.greeting_name,
        order.order_number,
        amount_text(order),
        order.slot_label or "your chosen slot",
        button_value=order.order_number,
    )


async def send_order_summary(order: Order, customer: Customer) -> None:
    """The order_summary template, or payment_link while it is not approved.

    The customer must always get a way to pay. Approval is checked first,
    because Gallabox accepts a send for an unapproved template and it then
    fails silently; a send error falls back too. Either way the fallback is
    the approved payment_link - losing Change menu and Update location, not
    the order.
    """
    if not await template_status.is_approved(tpl.ORDER_SUMMARY.name):
        log.info("order_summary_not_approved_using_payment_link",
                 order_number=order.order_number)
        await _send_payment_link(order, customer)
        return
    try:
        await current_sender().send_template(
            customer.whatsapp_number,
            tpl.ORDER_SUMMARY,
            customer.greeting_name,
            order.order_number,
            summary_items(order.items or []),
            summary_address(order),
            order.slot_label or "your chosen slot",
            amount_text(order),
            button_value=order.order_number,
        )
    except IntegrationError as exc:
        log.warning("order_summary_template_failed", order_number=order.order_number,
                    error=str(exc))
        await _send_payment_link(order, customer)


# Meta caps a template parameter's length and refuses line breaks in one.
SUMMARY_ITEMS_LIMIT = 400


def summary_items(items: list[dict]) -> str:
    """ "2 x Drumstick Sambar, 1 x Beans Sambar" - one line, capped."""
    parts = [f"{int(line.get('quantity') or 1)} x {line.get('name') or 'Item'}"
             + (f" ({line['contents']})" if line.get("contents") else "")
             for line in items]
    text = ""
    for index, part in enumerate(parts):
        candidate = f"{text}, {part}" if text else part
        if len(candidate) > SUMMARY_ITEMS_LIMIT:
            return f"{text} and {len(parts) - index} more"
        text = candidate
    return " ".join(text.split()) or "your items"


def summary_address(order: Order) -> str:
    """Street, unit and ZIP on one line."""
    parts = [order.delivery_address, order.apartment_unit, order.postal_code]
    return " ".join(", ".join(p.strip() for p in parts if p and p.strip()).split()) \
        or "your saved address"


async def send_reminder(session: AsyncSession, order: Order,
                        customer: Customer) -> bool:
    """15-minute unpaid nudge (spec step 15).

    Switched off by default (`SEND_PAYMENT_REMINDER`). The guard is here, at
    the single place the reminder is sent, so no caller can route around it.
    Expiry is unaffected: an unpaid link still dies at 30 minutes and still
    releases its slot.
    """
    if not settings.send_payment_reminder:
        return False
    if order.payment_status != PaymentStatus.LINK_SENT or order.reminder_sent_at:
        return False

    await current_sender().send_template(
        customer.whatsapp_number,
        tpl.PAYMENT_REMINDER,
        customer.greeting_name,
        order.order_number,
        order.slot_label or "your chosen slot",
        button_value=order.order_number,
    )
    order.reminder_sent_at = datetime.now(timezone.utc)
    await session.flush()
    log.info("payment_reminder_sent", order_number=order.order_number)
    return True


# --- webhook outcomes --------------------------------------------------------
async def _claim_payment(session: AsyncSession, order: Order) -> bool:
    """Mark the order paid in one statement that only one caller can win: a
    webhook, its retry, the expiry job and the success page can all arrive at
    once, and only the winner confirms the order and tells everyone."""
    settled = (PaymentStatus.PAID, PaymentStatus.REFUNDED)
    if order.payment_status in settled:
        return False
    claimed = await session.execute(
        update(Order).where(Order.id == order.id, Order.payment_status.not_in(settled))
        .values(payment_status=PaymentStatus.PAID).returning(Order.id)
        .execution_options(synchronize_session=False))
    if claimed.first() is None:
        return False
    order.payment_status = PaymentStatus.PAID
    return True


# Rounding across line items can leave a cent or two between what the payment
# service charged and the order's total; more than this is another amount.
SHORT_BY = Decimal("0.10")


def payment_problem(order: Order, amount: Decimal | None, currency: str | None) -> str:
    """What does not match between a payment and its order, or "": a
    different currency, or less than the order's total (an older link paid
    after the order changed, say)."""
    paid_in = str(currency or "").upper()
    if paid_in and order.currency and paid_in != order.currency.upper():
        return f"paid in {paid_in}, the order is in {order.currency.upper()}"
    if amount is not None and Decimal(str(amount)) < Decimal(order.total or 0) - SHORT_BY:
        return f"paid {Decimal(str(amount)):.2f}, the order is {Decimal(order.total or 0):.2f}"
    return ""


async def handle_payment_success(session: AsyncSession, order: Order,
                                 customer: Customer,
                                 payment_intent_id: str | None = None, *,
                                 amount: Decimal | None = None,
                                 currency: str | None = None,
                                 method: str | None = None) -> bool:
    """Payment confirmed: book the slot, convert the lead, tell everyone.

    Idempotent - a duplicate `checkout.session.completed` returns False without
    double-booking the slot or filing a second Zoho order, even when two of
    them arrive at the same moment. `amount` and `currency` (what the payment
    service charged) are checked against the order: a mismatch is logged as
    an error for the team to check. The order is still confirmed - the money
    was taken, and a held order would leave the customer waiting unseen.
    """
    if not await _claim_payment(session, order):
        log.info("payment_success_duplicate", order_number=order.order_number)
        return False
    problem = payment_problem(order, amount, currency)
    if problem:
        log.error("payment_amount_mismatch", order_number=order.order_number,
                  problem=problem)

    if payment_intent_id:
        order.stripe_payment_intent_id = payment_intent_id
    # How they paid (UPI QR, UPI app, card...): best effort, never blocks.
    from app.services import payment_methods
    await payment_methods.record(order, method)
    await loyalty.paid(session, order)
    order.paid_at = datetime.now(timezone.utc)

    # 1. Convert the held slot into a booking (spec step 16). A payment that
    # lands after the link lapsed finds its hold released: claim the slot again.
    if not await slots.book_slot(session, order.id) and order.slot_id:
        await slots.book_after_late_payment(session, order)
    orders.set_stage(order, OrderStage.PAID_SLOT_BOOKED)
    # The chat was parked waiting for this payment. Close it, or the next
    # message the customer sends is told their payment link is still open.
    conversation = await get_or_create_conversation(session, customer)
    if conversation.step == str(ConversationStep.AWAIT_PAYMENT):
        advance(conversation, ConversationStep.COMPLETED)
    # The coupon has been spent on this order; the next order starts without it.
    if order.promo_code and promotions.stored_code(conversation) == order.promo_code:
        promotions.forget(conversation)
    if order.promotion_id:
        from app.services import ops_webhooks
        ops_webhooks.customer_event(session, customer, ops_webhooks.OFFER_REDEEMED, {
            "order_number": order.order_number, "code": order.promo_code,
            "offer_id": str(order.promotion_id),
            "discount_amount": f"{(order.discount or 0) - (order.loyalty_discount or 0):.2f}",
            "order_subtotal": f"{order.dish_total or 0:.2f}"})
    await session.flush()

    ctx = await crm_sync.order_context(session, order)
    outlet, outlet_name = ctx.outlet, ctx.outlet_name or "Shero"
    # Into the Uber queue: sent UBER_DISPATCH_HOURS_BEFORE the slot starts.
    order.uber_dispatch_due_at = dispatch.due_time(ctx.delivery_at)
    # Queue immediately; failed sends remain due for the retry worker.
    order.kitchen_notify_at = datetime.now(timezone.utc)

    # 2. Confirmation to the customer. The money is taken by now, so a
    # WhatsApp failure must not stop the CRM record and the kitchen alert.
    await send_payment_confirmation(customer, order, outlet_name)
    # DST India: "being prepared" follows straight away; the kitchen is told now too.
    await send_preparing_message(customer, order, outlet_name)

    # The team's WhatsApp alert (Settings > Order alerts). Never blocks the rest.
    try:
        await order_alerts.notify_new_order(order, customer, outlet_name)
    except Exception as exc:  # noqa: BLE001 - the order is paid and on the dashboard
        log.error("order_alerts_failed", order_number=order.order_number, error=str(exc))

    # Shero POS mode (SMO India): the order goes to the store's kitchen app.
    try:
        from app.pos import outbound as pos_outbound
        await pos_outbound.order_paid(session, order, customer)
    except Exception as exc:  # noqa: BLE001 - a paid order must never be undone by this
        log.error("pos_order_queue_failed", order_number=order.order_number, error=str(exc))

    # Notify the assigned partner independently from team-wide alert numbers.
    try:
        await kitchen_alerts.send_alert(session, order)
    except Exception as exc:  # a notification must never undo a paid order
        log.error("kitchen_alert_failed", order_number=order.order_number, error=str(exc))

    # 3. Lead -> Contact, the Order record and its Order Items (spec step 16).
    await crm_sync.convert_and_record_order(customer, order, ctx)

    # The kitchen alert worker retries any send that did not succeed.

    log.info("payment_success", order_number=order.order_number,
             total=str(order.total))
    if not is_test_payment(order):                    # a test payment is nobody's purchase
        await capi.record(session, capi.PURCHASE, f"purchase:{order.order_number}",
                          capi.click_of(customer), value=order.total, currency=order.currency,
                          order_id=order.order_number)
    return True


async def handle_payment_failed(session: AsyncSession, order: Order,
                                customer: Customer) -> bool:
    """Stripe reported a failure: offer a retry link (spec step 16)."""
    if order.payment_status in (PaymentStatus.PAID, PaymentStatus.FAILED):
        return False

    order.payment_status = PaymentStatus.FAILED
    await session.flush()

    await current_sender().send_template(
        customer.whatsapp_number,
        tpl.PAYMENT_FAILED,
        customer.greeting_name,
        order.order_number,
        button_value=order.order_number,
    )
    await crm_sync.advance_stage(customer, LeadStage.PAYMENT_FAILED)
    log.info("payment_failed", order_number=order.order_number)
    return True


# What Stripe calls a paid Checkout Session.
PAID_STATES = ("paid", "no_payment_required")


async def settle_lapsed_link(session: AsyncSession, order: Order,
                             customer: Customer) -> str:
    """An unpaid order whose link has run out: ask the payment service (Stripe
    or Razorpay) before expiring it.

    The expiry job is the safety net for a webhook that never arrived - so
    it must not trust our own "not paid" either. A link Stripe says was paid
    is confirmed as paid; a link still open is closed at Stripe first, so the
    customer cannot pay after their slot is given away. Returns "paid",
    "expired", "skipped" (already settled) or "unchecked" (Stripe could not
    be asked: left for the next run, never expired blind).
    """
    if order.stripe_session_id:
        try:
            gateway = payment_gateway.current()
            state = await gateway.session_state(order.stripe_session_id)
            if state and state["status"] == "open":
                await gateway.expire_session(order.stripe_session_id)
                state = await gateway.session_state(order.stripe_session_id)
        except PaymentError:
            log.warning("payment_expiry_unchecked", order_number=order.order_number)
            return "unchecked"
        if state and state["payment_status"] in PAID_STATES:
            log.warning("payment_found_paid_at_expiry", order_number=order.order_number)
            paid = await handle_payment_success(session, order, customer,
                                                payment_intent_id=state["payment_intent"])
            return "paid" if paid else "skipped"
    expired = await handle_payment_expired(session, order, customer)
    return "expired" if expired else "skipped"


async def handle_payment_expired(session: AsyncSession, order: Order,
                                 customer: Customer) -> bool:
    """Link lapsed unpaid: release the slot and re-engage (spec step 15)."""
    if order.payment_status in (PaymentStatus.PAID, PaymentStatus.EXPIRED):
        return False

    order.payment_status = PaymentStatus.EXPIRED
    await loyalty.release(session, order, reason="Payment link expired")
    # The whole point of the 30-minute expiry: give the window back.
    await slots.release_holds_for_order(session, order.id, reason="payment_expired")
    await _restore_cart(session, order, customer)
    await session.flush()

    await current_sender().send_template(
        customer.whatsapp_number,
        tpl.PAYMENT_EXPIRED,
        customer.greeting_name,
        button_value=order.order_number,
    )
    await crm_sync.advance_stage(customer, LeadStage.PAYMENT_ABANDONED)
    log.info("payment_expired", order_number=order.order_number)
    return True


async def _restore_cart(session: AsyncSession, order: Order,
                        customer: Customer) -> None:
    """Put an expired order's dishes back in the cart, unless it has new ones.

    The payment_expired message promises "your cart is still saved", and its
    Order Now button opens the menu on that cart.
    """
    from app.services import cart as cart_service
    from app.services.order_changes import as_cart

    conversation, lines = await cart_service.for_customer(session, customer)
    if not lines:
        conversation.set(cart=as_cart(order.items or []))


def is_test_payment(order: Order) -> bool:
    """Paid on the test payment page (Settings: Test payments): nobody was
    charged, so a refund moves no money either."""
    return ((order.stripe_session_id or "").startswith("mock_")
            and not order.stripe_payment_intent_id)


def real_payment():
    """The SQL form of "not is_test_payment": for the reports, which count
    money that was really paid."""
    from sqlalchemy import and_, func, not_
    # coalesce: an order with no Stripe session (Razorpay, SMO India) is a real
    # payment; without it SQL's NULL would leave such orders out of every figure.
    session_id = func.coalesce(Order.stripe_session_id, "")
    return and_(not_(and_(session_id.like(r"mock\_%", escape="\\"),
                          Order.stripe_payment_intent_id.is_(None))),
                Order.marked_test.is_not(True))


async def _refund_at_gateway(order: Order, amount: Decimal | None) -> dict:
    """{id, amount, status} from Stripe or Razorpay; for a test payment, the
    same shape with nothing sent anywhere."""
    if is_test_payment(order):
        left = Decimal(order.total or 0) - Decimal(order.refund_amount or 0)
        return {"id": f"test_refund_{uuid.uuid4().hex[:12]}",
                "amount": amount if amount is not None else left, "status": "test"}
    if not order.stripe_payment_intent_id:
        raise PaymentError(f"order {order.order_number} has no payment to refund")
    # One key per refund of this order: a repeated request makes it once.
    key = f"refund:{order.id}:{len(order.refunds or [])}"
    return await payment_gateway.current().create_refund(
        order.stripe_payment_intent_id, amount, idempotency_key=key)


def _record_refund(order: Order, refund: dict, reason: str | None) -> Decimal:
    """Add one refund to the order; returns its amount."""
    got = Decimal(str(refund["amount"])).quantize(CENTS)
    now = datetime.now(timezone.utc)
    order.stripe_refund_id = refund["id"]
    order.refund_amount = Decimal(order.refund_amount or 0) + got
    order.refunded_at = now
    if reason:
        order.refund_reason = reason[:300]
    order.refunds = [*(order.refunds or []),
                     {"amount": f"{got:.2f}", "reason": reason, "refund_id": refund["id"],
                      "at": now.isoformat().replace("+00:00", "Z"),
                      "test": refund.get("status") == "test"}]
    return got


async def record_outside_refund(session: AsyncSession, order: Order, refund_id: str,
                                amount: Decimal, when: datetime | None, *,
                                reason: str = "Refunded in the payment gateway's dashboard",
                                by: str = "Payment gateway") -> bool:
    """A refund made outside this service (the team in Razorpay's dashboard),
    told to us by the gateway: recorded once (by its refund id), dated when the
    gateway made it, as any other refund. All of what was paid back: the
    payment shows refunded, and an order not delivered moves to Refunded.
    No customer message: the gateway has already told them. 17 Dec 2026: two
    SMO India orders refunded in Razorpay on 6 Dec still read as paid."""
    if not refund_id or any(r.get("refund_id") == refund_id for r in (order.refunds or [])):
        return False
    from app.services import order_edit

    when = when or datetime.now(timezone.utc)
    got = Decimal(str(amount)).quantize(CENTS)
    order.stripe_refund_id = refund_id
    order.refund_amount = Decimal(order.refund_amount or 0) + got
    order.refunded_at = when
    order.refund_reason = reason[:300]
    order.refunds = [*(order.refunds or []),
                     {"amount": f"{got:.2f}", "reason": reason, "refund_id": refund_id,
                      "at": when.isoformat().replace("+00:00", "Z"), "test": False}]
    await loyalty.refund(session, order)
    if Decimal(order.refund_amount) >= Decimal(order.total or 0):
        order.payment_status = PaymentStatus.REFUNDED
        if order.stage != OrderStage.DELIVERED:
            order.cancelled_at = order.cancelled_at or when
            orders.set_stage(order, OrderStage.REFUNDED)
            try:
                await crm_sync.push_order_stage(order, OrderStage.REFUNDED)
            except Exception as exc:  # noqa: BLE001 - the refund is recorded whatever the CRM says
                log.error("outside_refund_crm_failed", order_number=order.order_number,
                          error=str(exc)[:200])
    order_edit.record(order, by, f"Refunded {got} outside the dashboard ({refund_id}): {reason}")
    await session.flush()
    log.info("outside_refund_recorded", order_number=order.order_number, amount=str(got),
             refund_id=refund_id)
    return True


async def refund_order(session: AsyncSession, order: Order, customer: Customer,
                       amount: Decimal | None = None, *, reason: str | None = None) -> bool:
    """Refund and notify (order stage Cancelled / Refunded)."""
    if order.payment_status == PaymentStatus.REFUNDED:
        return False
    # Claimed first, in one statement: two cancels at once refund once.
    was = order.payment_status
    claimed = await session.execute(
        update(Order).where(Order.id == order.id,
                            Order.payment_status != PaymentStatus.REFUNDED)
        .values(payment_status=PaymentStatus.REFUNDED).returning(Order.id)
        .execution_options(synchronize_session=False))
    if claimed.first() is None:
        return False
    try:
        refund = await _refund_at_gateway(order, amount)
    except Exception:
        # No money moved: the order is as it was.
        await session.execute(update(Order).where(Order.id == order.id)
                              .values(payment_status=was)
                              .execution_options(synchronize_session=False))
        raise

    order.payment_status = PaymentStatus.REFUNDED
    _record_refund(order, refund, reason)
    await loyalty.refund(session, order)
    orders.set_stage(order, OrderStage.REFUNDED)
    await slots.release_holds_for_order(session, order.id, reason="refunded")
    # The money has moved: keep the record whatever happens next.
    await session.commit()
    log.info("order_refunded", order_number=order.order_number,
             amount=str(order.refund_amount))

    try:
        await current_sender().send_template(
            customer.whatsapp_number,
            tpl.REFUND_PROCESSED,
            f"{order.refund_amount:.2f}",
            order.order_number,
        )
    except Exception as exc:  # noqa: BLE001 - the refund stands; the message is extra
        log.error("refund_message_failed", order_number=order.order_number, error=str(exc))
    try:
        await crm_sync.push_order_stage(order, OrderStage.REFUNDED)
    except Exception as exc:  # noqa: BLE001
        log.error("refund_crm_failed", order_number=order.order_number, error=str(exc))
    return True


class RefundRefused(Exception):
    """A refund the Ops API will not make; the message says why."""


# The same amount again this soon is a repeated request (a retry, a double
# tap), not a second refund: real money, so it is refused.
REPEAT_WINDOW = timedelta(minutes=2)


async def refund_delivered(session: AsyncSession, order: Order, customer: Customer,
                           amount: Decimal | None, reason: str) -> Decimal:
    """A refund after delivery (Ops API /refund): all that is left, or part of
    it, as often as needed up to what the customer paid. The order stays
    Delivered; once all of it is refunded its payment shows refunded. The
    customer gets the usual Refund Processed message. Returns the amount."""
    if order.stage != str(OrderStage.DELIVERED):
        raise RefundRefused(f"The order is {order.stage}. Before delivery, cancel it "
                            "instead (/cancel refunds it).")
    return await _refund_part(session, order, customer, amount, reason,
                              event="order_refunded_after_delivery")


async def refund_part(session: AsyncSession, order: Order, customer: Customer,
                      amount: Decimal, reason: str) -> Decimal:
    """Part of a paid order given back before delivery (a dish taken off: out
    of stock, or the customer asked). The order keeps its stage; the same
    guards, loyalty, webhook and Refund Processed message as after delivery
    (owner, 17 Dec 2026: an out-of-stock dish is refunded, the rest goes out)."""
    if order.stage in (str(OrderStage.CANCELLED), str(OrderStage.REFUNDED)):
        raise RefundRefused(f"The order is {order.stage}: there is nothing to refund.")
    return await _refund_part(session, order, customer, amount, reason,
                              event="order_part_refunded")


async def _refund_part(session: AsyncSession, order: Order, customer: Customer,
                       amount: Decimal | None, reason: str, *, event: str) -> Decimal:
    if order.payment_status not in (str(PaymentStatus.PAID), str(PaymentStatus.REFUNDED)):
        raise RefundRefused("The order was never paid.")
    left = Decimal(order.total or 0) - Decimal(order.refund_amount or 0)
    if left <= 0:
        raise RefundRefused("The order is already refunded in full.")
    amount = left if amount is None else Decimal(amount).quantize(CENTS)
    if amount > left:
        raise RefundRefused(f"At most {left:.2f} is left to refund on this order.")
    now = datetime.now(timezone.utc)
    last = (order.refunds or [])[-1] if order.refunds else None
    if last and last.get("amount") == f"{amount:.2f}":
        at = datetime.fromisoformat(str(last.get("at")).replace("Z", "+00:00"))
        if now - at < REPEAT_WINDOW:
            raise RefundRefused(f"{amount:.2f} was refunded on this order "
                                f"{int((now - at).total_seconds())} seconds ago. Wait two "
                                "minutes if a second refund of the same amount is meant.")

    refund = await _refund_at_gateway(order, amount)
    got = _record_refund(order, refund, reason)
    if order.refund_amount >= Decimal(order.total or 0):
        order.payment_status = PaymentStatus.REFUNDED
    await loyalty.refund(session, order)
    await session.flush()

    from app.services import ops_webhooks
    ops_webhooks.refunded(session, order, got, reason)
    try:
        await current_sender().send_template(customer.whatsapp_number, tpl.REFUND_PROCESSED,
                                             f"{got:.2f}", order.order_number)
    except Exception as exc:  # noqa: BLE001 - the money has moved; never fail on the message
        log.error("refund_message_failed", order_number=order.order_number, error=str(exc))
    log.info(event, order_number=order.order_number, amount=str(got),
             total_refunded=str(order.refund_amount), test=refund.get("status") == "test")
    return got
