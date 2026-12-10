"""Order lifecycle.

Creation of the draft order at summary time (spec step 14), then the stage
transitions that run from payment through delivery (steps 16-19).
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Customer, Order, OrderStage, Outlet, PaymentStatus
from app.services.pricing import PricedOrder

log = get_logger(__name__)

ORDER_PREFIX = "SHO"
# Crockford-style alphabet: no I, L, O, U, so an order number read aloud over
# the phone cannot be mistyped.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
SUFFIX_LENGTH = 5
MAX_NUMBER_ATTEMPTS = 8


def generate_order_number() -> str:
    """e.g. SHO-260922-K4T9P (date + random suffix)."""
    stamp = datetime.now(timezone.utc).strftime("%y%m%d")
    suffix = "".join(secrets.choice(ALPHABET) for _ in range(SUFFIX_LENGTH))
    # Each business's own prefix: SHO for Shero US, DST for DST India.
    prefix = getattr(settings, "order_number_prefix", "") or ORDER_PREFIX
    return f"{prefix}-{stamp}-{suffix}"


async def allocate_order_number(session: AsyncSession) -> str:
    """A number not already used.

    Collisions are vanishingly unlikely (32^5 per day) but a duplicate would
    break the Stripe link and the WhatsApp templates, so it is checked.
    """
    for _ in range(MAX_NUMBER_ATTEMPTS):
        candidate = generate_order_number()
        exists = await session.execute(
            select(Order.id).where(Order.order_number == candidate)
        )
        if exists.scalar_one_or_none() is None:
            return candidate
    raise RuntimeError("could not allocate a unique order number")


async def create_draft_order(
    session: AsyncSession,
    *,
    customer: Customer,
    outlet: Outlet,
    priced: PricedOrder,
    slot_id: uuid.UUID | str | None = None,
    slot_starts_at: datetime | None = None,
    slot_ends_at: datetime | None = None,
    slot_label: str | None = None,
    distance_km: float | None = None,
) -> Order:
    """Create the unpaid order behind the summary message."""
    # Never silently move a priced order to another kitchen: its pickup quote,
    # coupon and chosen window belong to this partner. Re-selection must reprice.
    from app.core.exceptions import NoSlotsAvailableError
    from app.integrations.geo.geocoder import GeoPoint
    from app.services.kitchen import coverage
    from app.services import slots

    point = (GeoPoint(latitude=customer.latitude, longitude=customer.longitude)
             if customer.latitude is not None and customer.longitude is not None else None)
    if not outlet.is_active or not coverage([outlet], point, customer.postal_code or "")[0].is_serviceable:
        raise NoSlotsAvailableError("kitchen no longer eligible", customer_message=(
            "This kitchen is no longer available for your address. Please update your location and choose a new slot."))
    if slot_id:
        # Checked on what is being bought: a dish cooked to order keeps its notice.
        await slots.for_cart(session, [line.retailer_id for line in priced.lines])
        slot = await slots.get_slot(session, slot_id)
        if (slot is None or slot.outlet_id != outlet.id or not slot.is_available
                or not slots.is_bookable(slot.starts_at, slot.ends_at)
                # Set delivery times (FIXED_SLOTS) follow the cart being bought.
                or not await slots.fits_cart(session, outlet, slot)):
            raise NoSlotsAvailableError("kitchen slot unavailable", customer_message=(
                "That kitchen's delivery slot is no longer available. Please choose another slot."))

    order = Order(
        order_number=await allocate_order_number(session),
        customer_id=customer.id,
        outlet_id=outlet.id,
        slot_id=uuid.UUID(str(slot_id)) if slot_id else None,
        items=priced.items_as_dicts(),
        item_count=priced.item_count,
        dish_total=priced.dish_total,
        delivery_fee=priced.delivery_fee,
        extra_fees=priced.extra_fees,
        tax=priced.tax,
        discount=priced.discount + priced.loyalty_discount,
        loyalty_discount=priced.loyalty_discount,
        loyalty_points=priced.loyalty_points,
        loyalty_policy=priced.loyalty_policy,
        promotion_id=priced.promotion.id if priced.discount > 0 and priced.promotion else None,
        promo_code=priced.promo_code,
        promo_title=priced.promo_title,
        total=priced.total,
        currency=priced.currency,
        delivery_address=customer.address_line1,
        apartment_unit=customer.apartment_unit,
        delivery_instructions=customer.delivery_instructions,
        contact_number=customer.contact_number or customer.whatsapp_number,
        postal_code=customer.postal_code,
        delivery_latitude=customer.latitude,
        delivery_longitude=customer.longitude,
        distance_km=distance_km if distance_km is not None else customer.distance_km,
        slot_starts_at=slot_starts_at,
        slot_ends_at=slot_ends_at,
        slot_label=slot_label,
        payment_status=PaymentStatus.NOT_STARTED,
        stage=OrderStage.PENDING_PAYMENT,
        stage_timestamps={str(OrderStage.PENDING_PAYMENT): _now_iso()},
        uber_quote_id=priced.uber_quote_id,
        uber_quote_raw=priced.uber_quote_raw,
        # The Shiprocket rider price the customer was charged (DST India).
        courier={"quote": priced.rider_quote} if priced.rider_quote else {},
    )
    from app.services import loyalty
    async with session.begin_nested():
        session.add(order)
        await session.flush()
        await loyalty.reserve(session, order)
    log.info("order_created", order_number=order.order_number,
             total=str(order.total), outlet=outlet.code,
             coupon=order.promo_code, discount=str(order.discount))
    from app.services import capi
    await capi.record(session, capi.ORDER, f"order:{order.order_number}", capi.click_of(customer),
                      value=order.total, currency=order.currency, order_id=order.order_number)
    return order


def set_stage(order: Order, stage: OrderStage) -> bool:
    """Move the order to a new stage, stamping the transition time.

    Returns True only on a real change, so the caller does not re-notify the
    customer or re-push to Zoho for a repeated webhook.
    """
    if order.stage == str(stage):
        return False

    previous = order.stage
    order.stage = str(stage)
    now = datetime.now(timezone.utc)
    order.stage_timestamps = {**(order.stage_timestamps or {}), str(stage): _now_iso()}

    # Keep the dedicated columns in step for reporting and for Zoho.
    match stage:
        case OrderStage.PAID_SLOT_BOOKED:
            order.paid_at = order.paid_at or now
        case OrderStage.SENT_TO_KITCHEN:
            order.sent_to_kitchen_at = order.sent_to_kitchen_at or now
        case OrderStage.OUT_FOR_DELIVERY:
            order.out_for_delivery_at = order.out_for_delivery_at or now
        case OrderStage.DELIVERED:
            order.delivered_at = order.delivered_at or now
        case OrderStage.CANCELLED | OrderStage.REFUNDED:
            order.cancelled_at = order.cancelled_at or now

    log.info("order_stage_changed", order_number=order.order_number, stage=str(stage))
    # An order the Shero POS has (SMO India): it hears of a cancellation on our
    # side, the pick-up and the delivery (app/pos/outbound.py).
    if order.pos_store_code:
        from app.pos import outbound as pos_outbound
        pos_outbound.stage_changed(order, stage, previous)
    # The status webhook, when one is set up (services/ops_webhooks.py).
    from app.services import ops_webhooks
    ops_webhooks.stage_changed(order, stage, previous)
    return True


# --- lookups -----------------------------------------------------------------
async def get_order(session: AsyncSession, order_id: str | uuid.UUID) -> Order | None:
    try:
        return await session.get(Order, uuid.UUID(str(order_id)))
    except ValueError:
        return None


async def get_by_number(session: AsyncSession, order_number: str) -> Order | None:
    result = await session.execute(
        select(Order).where(Order.order_number == order_number)
    )
    return result.scalar_one_or_none()


async def get_by_stripe_session(session: AsyncSession, session_id: str) -> Order | None:
    result = await session.execute(
        select(Order).where(Order.stripe_session_id == session_id)
    )
    return result.scalar_one_or_none()


async def get_by_payment_intent(session: AsyncSession,
                                payment_intent_id: str) -> Order | None:
    result = await session.execute(
        select(Order).where(Order.stripe_payment_intent_id == payment_intent_id)
    )
    return result.scalar_one_or_none()


async def get_latest_for_customer(session: AsyncSession,
                                  customer_id: uuid.UUID) -> Order | None:
    result = await session.execute(
        select(Order)
        .where(Order.customer_id == customer_id)
        .order_by(Order.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def find_orders_for_reminder(session: AsyncSession,
                                   now: datetime | None = None) -> list[Order]:
    """Unpaid orders whose reminder is due (spec step 15, 15 minutes)."""
    from datetime import timedelta

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=settings.payment_reminder_minutes)
    result = await session.execute(
        select(Order).where(
            Order.payment_status == PaymentStatus.LINK_SENT,
            Order.stage == OrderStage.PENDING_PAYMENT,
            Order.reminder_sent_at.is_(None),
            Order.created_at <= cutoff,
            Order.payment_link_expires_at > now,
        )
    )
    return list(result.scalars())


async def find_expired_orders(session: AsyncSession,
                              now: datetime | None = None) -> list[Order]:
    """Unpaid orders whose payment link has lapsed (spec step 15).

    A cancelled order (changed by the customer, or never sent) is not
    "abandoned" and gets no message.
    """
    now = now or datetime.now(timezone.utc)
    result = await session.execute(
        select(Order).where(
            Order.payment_status == PaymentStatus.LINK_SENT,
            Order.stage == OrderStage.PENDING_PAYMENT,
            Order.payment_link_expires_at <= now,
        )
    )
    return list(result.scalars())


async def find_orders_for_feedback(session: AsyncSession,
                                   now: datetime | None = None) -> list[Order]:
    """Delivered orders due a feedback request (spec step 19)."""
    from datetime import timedelta

    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=settings.feedback_delay_minutes)
    result = await session.execute(
        select(Order).where(
            Order.stage == OrderStage.DELIVERED,
            Order.delivered_at <= cutoff,
            Order.feedback_requested_at.is_(None),
        )
    )
    return list(result.scalars())


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
