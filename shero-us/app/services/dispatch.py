"""Booking the Uber courier for a paid order.

Orders are placed at least a day ahead (slots.earliest_bookable), so the
courier is not booked at payment time: an Uber booking made a day early
would expire. A job runs every few minutes and books each paid order whose
slot starts within UBER_DISPATCH_HOURS_BEFORE (2 hours by default, set on the
Settings page). The courier may collect from then on and must deliver inside
the slot:

    pickup   from now (booking time)      until the slot ends
    dropoff  from the slot start           until the slot ends

While Stripe is on test keys the job books nothing (auto_booking_paused):
with Uber live, a test payment would otherwise book a real, paid courier.

A failure is kept on the order and logged. One that can pass (Uber down,
credentials missing, a rate limit) is tried again on the next runs until the
slot is over, so a short outage does not lose a delivery. One Uber refuses
for good (the address beyond its radius, a field it rejects) is not: asking
again gets the same answer, so the job stops and the Uber queue shows Needs
attention until someone fixes it and sends it by hand.

Once booked, the `courier_tracking` job asks Uber every minute where the
courier is (`track`): picked up moves the order to Out for Delivery, delivered
to Delivered, each with the customer's usual WhatsApp message. The kitchen or
the Ops API can still mark either step first; a step already taken is not
repeated.

The dropoff is built exactly as the checkout quote's (services/
delivery_address.py), so Uber books the delivery it priced; the fee Uber
charges is kept beside the delivery fee the customer paid.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConfigurationError, IntegrationError
from app.core.logging import get_logger
from app.db.models import Customer, DeliverySlot, Order, OrderStage, Outlet, PaymentStatus
from app.integrations.uber import direct as uber
from app.integrations.zoho import fields as f
from app.services import order_updates
from app.services.delivery_address import AddressNotFound, uber_dropoff
from app.services.slots import as_utc

log = get_logger(__name__)

# Stages at which a paid order still needs its courier. Out for Delivery is
# one of them: the kitchen marking it by hand (Orders page) must not stop the
# booking - only a courier booked, or the order delivered, cancelled or
# refunded, does.
AWAITING_COURIER = (str(OrderStage.PAID_SLOT_BOOKED), str(OrderStage.SENT_TO_KITCHEN),
                    str(OrderStage.OUT_FOR_DELIVERY))


# Why the automatic booking is paused, or "" when it runs. With Uber live and
# Stripe on test keys, a test payment (a fake card) would book - and pay for -
# a real courier. So the job books nothing while Stripe is in test mode;
# Send to Uber now still books on purpose.
PAUSED_FOR_TEST_PAYMENTS = ("Stripe is in test mode, so couriers are not booked "
                            "automatically (a test payment would book a real, "
                            "paid Uber courier). Use Send to Uber now to book one.")


# Nor for an order paid with a test payment (Settings: Test payments, the
# test page) while Stripe is live: nobody paid, so nobody's courier is booked.
# Send to Uber now still books one on purpose.
NOT_TEST_PAYMENT = or_(Order.stripe_session_id.is_(None),
                       ~Order.stripe_session_id.startswith("mock_", autoescape=True),
                       Order.stripe_payment_intent_id.is_not(None))


def auto_booking_paused() -> str:
    # A restricted test key (rk_test) is a test key too: no real courier.
    key = settings.stripe_secret_key.strip()
    return PAUSED_FOR_TEST_PAYMENTS if key.startswith(("sk_test", "rk_test")) else ""


def uses_uber() -> bool:
    """Uber Direct carries this business's orders (Shero US). A business whose
    own staff deliver (DST India) books no courier at all: its Delivery queue
    lists the orders for its riders instead (`own_queue`)."""
    return settings.delivery_provider == "uber"


def due_time(slot_starts_at: datetime | None) -> datetime | None:
    """When an order is sent to Uber: UBER_DISPATCH_HOURS_BEFORE its slot.
    None for a business whose own staff deliver: there is nothing to send."""
    if slot_starts_at is None or not uses_uber():
        return None
    return as_utc(slot_starts_at) - timedelta(hours=settings.uber_dispatch_hours_before)


async def due_orders(session: AsyncSession, now: datetime | None = None) -> list[Order]:
    """Queued orders whose send time has come and whose slot has not ended.

    The send time is stored at payment; an order paid before that existed
    falls back to its slot start minus the dispatch window.
    """
    if not uses_uber():
        return []
    now = now or datetime.now(timezone.utc)
    window_end = now + timedelta(hours=settings.uber_dispatch_hours_before)
    rows = await session.execute(
        select(Order)
        .join(DeliverySlot, DeliverySlot.id == Order.slot_id)
        .where(Order.payment_status == str(PaymentStatus.PAID),
               Order.stage.in_(AWAITING_COURIER),
               Order.uber_delivery_id.is_(None),
               Order.uber_retry_stopped_at.is_(None),
               NOT_TEST_PAYMENT,
               or_(Order.uber_dispatch_due_at <= now,
                   Order.uber_dispatch_due_at.is_(None) & (DeliverySlot.starts_at <= window_end)),
               DeliverySlot.ends_at > now)
        .order_by(DeliverySlot.starts_at)
    )
    return list(rows.scalars())


async def reschedule(session: AsyncSession, now: datetime | None = None) -> int:
    """Move the send time of every order still waiting for its courier to the
    current UBER_DISPATCH_HOURS_BEFORE, after the setting changes.

    The send time is stored at payment, so without this a changed setting
    would only reach orders paid after it. The kitchen alert moves with it:
    the kitchen always hears before the courier is sent.
    """
    from app.services import kitchen_alerts     # kitchen_alerts imports this module

    now = now or datetime.now(timezone.utc)
    rows = (await session.execute(
        select(Order, DeliverySlot, Outlet)
        .join(DeliverySlot, DeliverySlot.id == Order.slot_id)
        .outerjoin(Outlet, Outlet.id == Order.outlet_id)
        .where(Order.payment_status == str(PaymentStatus.PAID),
               Order.stage.in_(AWAITING_COURIER),
               Order.uber_delivery_id.is_(None),
               DeliverySlot.ends_at > now))).all()
    for order, slot, outlet in rows:
        order.uber_dispatch_due_at = due_time(slot.starts_at)
        if order.kitchen_notified_at is None:
            order.kitchen_notify_at = kitchen_alerts.notify_time(slot.starts_at, outlet)
    await session.flush()
    log.info("uber_send_times_moved", orders=len(rows),
             hours_before=settings.uber_dispatch_hours_before)
    return len(rows)


# --- the admin's Uber queue ----------------------------------------------------
WAITING, BOOKED, RETRYING, MISSED, CANCELLED, NEEDS_ATTENTION = (
    "Waiting", "Booked", "Retrying", "Missed", "Cancelled", "Needs attention")


@dataclass
class QueueRow:
    order: Order
    customer: Customer | None
    slot_start: datetime | None
    slot_end: datetime | None
    send_at: datetime | None
    status: str


def _window(now: datetime, between) -> list:
    """Slots ending in the last two days onwards; a date range (SMO India's
    From/To) instead picks the slots starting inside it, before the limit."""
    if between is not None and (between.start or between.end):
        return between.where(DeliverySlot.starts_at)
    return [DeliverySlot.ends_at > now - timedelta(days=2)]


async def queue(session: AsyncSession, now: datetime | None = None,
                limit: int | None = None, between=None) -> list[QueueRow]:
    """Every paid order the courier matters for, soonest slot first: those
    still to deliver, and those whose slot ended in the last two days."""
    now = now or datetime.now(timezone.utc)
    rows = await session.execute(
        select(Order, DeliverySlot, Customer)
        .join(DeliverySlot, DeliverySlot.id == Order.slot_id)
        .join(Customer, Customer.id == Order.customer_id)
        .where(Order.payment_status == str(PaymentStatus.PAID), *_window(now, between))
        .order_by(DeliverySlot.starts_at)
        # No cap (owner, 21 Dec 2026: "list should be properly paginated"): a
        # cap of 100/200 dropped a busy month's latest days; the page pages.
        .limit(limit)
    )
    out = []
    for order, slot, customer in rows.all():
        start, end = as_utc(slot.starts_at), as_utc(slot.ends_at)
        out.append(QueueRow(order=order, customer=customer, slot_start=start, slot_end=end,
                            send_at=as_utc(order.uber_dispatch_due_at) if order.uber_dispatch_due_at
                            else due_time(start),
                            status=_status(order, end, now)))
    return out


def _status(order: Order, slot_end: datetime, now: datetime) -> str:
    if order.uber_delivery_id:
        return CANCELLED if (order.uber_delivery_status or "") == "canceled" else BOOKED
    if slot_end <= now:
        return MISSED
    if order.uber_retry_stopped_at:
        return NEEDS_ATTENTION
    return RETRYING if order.uber_dispatch_error else WAITING


async def cancel(order: Order) -> bool:
    """Cancel the booked courier (a test booking, or a cancelled order)."""
    if not order.uber_delivery_id:
        return False
    try:
        status = await uber.cancel_delivery(order.uber_delivery_id)
    except (IntegrationError, ConfigurationError) as exc:
        return _failed(order, f"cancel failed: {exc}")
    order.uber_delivery_status = status or "canceled"
    log.info("uber_delivery_cancelled", order_number=order.order_number,
             delivery_id=order.uber_delivery_id)
    return True


async def dispatch(session: AsyncSession, order: Order, *,
                   now: datetime | None = None) -> bool:
    """Book the courier for one order. True when Uber accepted it."""
    now = now or datetime.now(timezone.utc)
    slot = await session.get(DeliverySlot, order.slot_id) if order.slot_id else None
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    customer = await session.get(Customer, order.customer_id)
    problem = _missing(order, slot, outlet, customer)
    if problem:
        return _failed(order, problem)
    assert slot and outlet and customer          # checked by _missing

    starts, ends = as_utc(slot.starts_at), as_utc(slot.ends_at)
    try:
        delivery = await uber.create_delivery(
            pickup=uber.build_address(street=outlet.address_line1, city=outlet.city,
                                      state=outlet.state, zip_code=outlet.postal_code,
                                      country=outlet.country or "US"),
            pickup_name=outlet.name,
            pickup_phone=_e164(outlet.phone or outlet.kitchen_whatsapp),
            pickup_latitude=outlet.latitude, pickup_longitude=outlet.longitude,
            dropoff=await uber_dropoff(street=order.delivery_address,
                                       unit=order.apartment_unit,
                                       postal_code=order.postal_code, kitchen=outlet),
            dropoff_name=customer.name or "Shero customer",
            dropoff_phone=_e164(order.contact_number or customer.whatsapp_number),
            dropoff_latitude=_float(order.delivery_latitude),
            dropoff_longitude=_float(order.delivery_longitude),
            items=_manifest(order),
            external_id=order.order_number,
            # Pickup opens at the send time, not at the moment of booking:
            # an early "Send now" for tomorrow would otherwise ask Uber for a
            # day-long pickup window, which it caps and then refuses.
            pickup_ready_at=max(now, due_time(starts) or now), pickup_deadline_at=ends,
            dropoff_ready_at=max(now, starts), dropoff_deadline_at=ends,
            dropoff_notes=order.delivery_instructions,
        )
    except IntegrationError as exc:
        if uber.is_permanent(exc):
            # The same request gets the same refusal: no more automatic tries.
            order.uber_retry_stopped_at = now
        return _failed(order, _reason(exc))
    except AddressNotFound:
        # It was found at checkout, so the map lookup is down: the next run
        # tries again. Never booked to a guessed town.
        return _failed(order, "Could not look up the customer's city and state for Uber "
                              "just now; will try again.")
    except ConfigurationError as exc:
        return _failed(order, str(exc))

    order.uber_delivery_id = delivery.delivery_id
    order.uber_fee = delivery.fee if delivery.fee else None
    order.uber_retry_stopped_at = None
    order.uber_delivery_status = delivery.status or None
    order.uber_tracking_url = delivery.tracking_url
    order.uber_dispatched_at = now
    order.uber_dispatch_error = None
    log.info("uber_delivery_booked", order_number=order.order_number,
             delivery_id=delivery.delivery_id, slot_start=starts.isoformat(),
             uber_fee=str(order.uber_fee), charged=str(order.delivery_fee))
    return True


# --- following the courier ----------------------------------------------------
# Uber's delivery status -> the order stage it means. The courier has the food
# from pickup_complete on; "dropoff" (on the way) says the same.
PICKED_UP = {"pickup_complete", "dropoff"}
DONE = {"delivered", "canceled", "returned"}
# A courier is followed from its booking (UBER_DISPATCH_HOURS_BEFORE the slot)
# to a few hours past the slot. An older booking is our team's to close by hand:
# its customer must not get a "Delivered" message hours late.
TRACK_AFTER_BOOKING = timedelta(hours=4)


def track_for() -> timedelta:
    return timedelta(hours=settings.uber_dispatch_hours_before) + TRACK_AFTER_BOOKING


async def tracked_orders(session: AsyncSession, now: datetime | None = None) -> list[Order]:
    """Orders with a booked courier Uber has not finished with, booked
    recently enough to follow (track_for), that are not yet delivered,
    cancelled or refunded."""
    if not uses_uber():
        return []
    now = now or datetime.now(timezone.utc)
    rows = await session.execute(
        select(Order).where(
            Order.uber_delivery_id.is_not(None),
            or_(Order.uber_delivery_status.is_(None), Order.uber_delivery_status.not_in(DONE)),
            Order.payment_status == str(PaymentStatus.PAID),
            Order.stage.in_(AWAITING_COURIER),
            Order.uber_dispatched_at >= now - track_for())
        .order_by(Order.uber_dispatched_at))
    return list(rows.scalars())


async def track(session: AsyncSession, order: Order) -> str | None:
    """Ask Uber where the courier is and move the order with it: picked up ->
    Out for Delivery, delivered -> Delivered, each with the customer's usual
    message (order_updates.advance). Returns the stage it moved to, or None."""
    try:
        delivery = await uber.get_delivery(order.uber_delivery_id)
    except (IntegrationError, ConfigurationError) as exc:
        log.warning("uber_status_unavailable", order_number=order.order_number, error=str(exc))
        return None
    if delivery.status and delivery.status != order.uber_delivery_status:
        log.info("uber_status_changed", order_number=order.order_number,
                 old=order.uber_delivery_status, new=delivery.status)
        order.uber_delivery_status = delivery.status[:40]
    if delivery.tracking_url:
        order.uber_tracking_url = delivery.tracking_url
    if delivery.fee:
        order.uber_fee = delivery.fee
    await session.flush()

    if delivery.status == "delivered":
        # Straight to Delivered, one message: a pickup we never saw still
        # gets its time on the timeline.
        order.out_for_delivery_at = order.out_for_delivery_at or datetime.now(timezone.utc)
        target = OrderStage.DELIVERED
    elif delivery.status in PICKED_UP:
        target = OrderStage.OUT_FOR_DELIVERY
    else:
        return None
    if not await order_updates.advance(session, order, target):
        return None
    log.info("order_moved_by_uber", order_number=order.order_number, stage=str(target))
    return str(target)


# --- helpers -----------------------------------------------------------------
def _missing(order: Order, slot, outlet, customer) -> str | None:
    """Why this order cannot be sent to Uber, or None."""
    if order.payment_status != str(PaymentStatus.PAID) or order.stage not in AWAITING_COURIER:
        # Delivered, cancelled or refunded: a courier would be paid for nothing.
        return f"the order is {order.stage}, so it needs no courier"
    if slot is None:
        return "the order has no delivery slot"
    if outlet is None:
        return "the order has no kitchen"
    if customer is None:
        return "the customer no longer exists"
    if not (outlet.phone or outlet.kitchen_whatsapp):
        return "the kitchen has no phone number for the courier (Kitchens page)"
    if not order.delivery_address:
        return "the order has no delivery address"
    return None


def _failed(order: Order, reason: str) -> bool:
    order.uber_dispatch_error = reason[:500]
    log.error("uber_delivery_failed", order_number=order.order_number, error=reason)
    return False


def _reason(exc: IntegrationError) -> str:
    """Uber's refusal in words for the queue: its own explanation where it
    gives one ("outside the delivery radius ... 23.71 miles"), else the error."""
    payload = exc.payload if isinstance(exc.payload, dict) else {}
    details = (payload.get("metadata") or {}).get("details") if isinstance(
        payload.get("metadata"), dict) else None
    message = payload.get("message")
    if uber.is_undeliverable(exc):
        return f"Uber can't deliver to this address: {details or message or exc}"
    return str(exc)


def _manifest(order: Order) -> list[dict]:
    items = []
    for line in order.items or []:
        parsed = f.parse_line(line)
        if parsed:
            items.append({"name": parsed[1][:100], "quantity": parsed[2], "size": "small"})
    return items or [{"name": f"Shero order {order.order_number}", "quantity": 1,
                      "size": "small"}]


def _e164(number: str | None) -> str:
    digits = "".join(ch for ch in number or "" if ch.isdigit())
    return f"+{digits}" if digits else ""


def _float(value) -> float | None:
    return None if value is None else float(value)


# --- the Uber queue page's filters ------------------------------------------------
STATUSES = (WAITING, BOOKED, RETRYING, NEEDS_ATTENTION, MISSED, CANCELLED)
WHEN = {"today": "Today", "upcoming": "Upcoming", "past": "Past"}


def matches(row: QueueRow, *, query: str = "", when: str = "", now: datetime,
            tz: tzinfo = timezone.utc, between=None) -> bool:
    """Does this queue row pass the page's search and date filter?

    The search looks at the order number, the customer's name and number,
    and the delivery address and ZIP. "Today" is the kitchen's today.
    """
    if query:
        needle = query.strip().lower().lstrip("+")
        customer = row.customer
        haystack = " ".join(str(part or "") for part in (
            row.order.order_number, row.order.delivery_address, row.order.postal_code,
            customer.name if customer else "", customer.whatsapp_number if customer else "",
        )).lower()
        if needle not in haystack:
            return False
    # The From/To delivery dates (app.sft.periods.Range); a row without a slot
    # is outside any range.
    if between is not None and (between.start or between.end) and not between.has(row.slot_start):
        return False
    if when == "today":
        return row.slot_start is not None and row.slot_start.astimezone(tz).date() == \
            now.astimezone(tz).date()
    if when == "upcoming":
        return row.slot_end is not None and row.slot_end > now
    if when == "past":
        return row.slot_end is not None and row.slot_end <= now
    return True


def status_counts(rows: list[QueueRow]) -> dict[str, int]:
    """How many rows have each status (for the page's tabs)."""
    statuses = STATUSES if uses_uber() else OWN_STATUSES
    return {status: sum(1 for r in rows if r.status == status) for status in statuses}


# --- the business's own riders (DELIVERY_PROVIDER=own) ---------------------------
TO_DELIVER, ON_THE_WAY, DELIVERED = "To deliver", "Out for delivery", "Delivered"
OWN_STATUSES = (TO_DELIVER, ON_THE_WAY, DELIVERED, MISSED, CANCELLED)


async def own_queue(session: AsyncSession, now: datetime | None = None,
                    limit: int | None = None, between=None) -> list[QueueRow]:
    """Every paid order for the business's own riders, soonest slot first:
    those still to deliver, and those whose slot ended in the last two days.
    The riders' steps are the order's own stages (Out for Delivery, Delivered),
    set from here or the Orders page, which also message the customer."""
    now = now or datetime.now(timezone.utc)
    rows = await session.execute(
        select(Order, DeliverySlot, Customer)
        .join(DeliverySlot, DeliverySlot.id == Order.slot_id)
        .join(Customer, Customer.id == Order.customer_id)
        .where(Order.payment_status.in_((str(PaymentStatus.PAID), str(PaymentStatus.REFUNDED))),
               *_window(now, between))
        .order_by(DeliverySlot.starts_at)
        # No cap (owner, 21 Dec 2026: "list should be properly paginated"): a
        # cap of 100/200 dropped a busy month's latest days; the page pages.
        .limit(limit)
    )
    out = []
    for order, slot, customer in rows.all():
        start, end = as_utc(slot.starts_at), as_utc(slot.ends_at)
        out.append(QueueRow(order=order, customer=customer, slot_start=start, slot_end=end,
                            send_at=None, status=_own_status(order, end, now)))
    return out


def _own_status(order: Order, slot_end: datetime, now: datetime) -> str:
    stage = str(order.stage)
    if stage == str(OrderStage.DELIVERED):
        return DELIVERED
    if stage in (str(OrderStage.CANCELLED), str(OrderStage.REFUNDED))             or order.payment_status == str(PaymentStatus.REFUNDED):
        return CANCELLED
    if stage == str(OrderStage.OUT_FOR_DELIVERY):
        return ON_THE_WAY
    return MISSED if slot_end <= now else TO_DELIVER
