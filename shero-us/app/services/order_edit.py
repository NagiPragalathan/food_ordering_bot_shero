"""The team's corrections to an SMO order, from the admin (owner, 16 Dec 2026):
delivery details, status, delivery slot, dishes and amounts, and the team's
test mark. Each change is written to the order's history (`order.edits`).

What it never does (owner's choice): message the customer about an edit.
The two exceptions are money the customer must see: a refund (the usual
"refund processed" message, as every refund sends) and the payment link for
dishes added to a paid order, each sent only after the team confirms the
amount on the page.

Money on a paid order:
- `total` stays what the customer was charged. Dishes taken off come back as
  a part refund (refunds[] / refund_amount, as any part refund), so revenue
  (total - refunded) is the new bill.
- Dishes added make a top-up: a payment link for the difference, kept in
  `top_ups`; when it is paid `total` grows by it (handle_top_up_paid).
- Existing dishes keep the price they were sold at; added dishes take
  today's menu price. The delivery fee stays as charged (no new courier
  quote), and tax follows the same rule as checkout (pricing._settle).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import (Customer, DeliverySlot, MenuItem, Order, OrderStage, Outlet,
                           PaymentStatus, SlotHold, SlotHoldStatus)
from app.services import orders as order_service

log = get_logger(__name__)

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
# Stages the team may set by hand. Refunded only comes from a refund.
STAGES = [str(s) for s in (OrderStage.PENDING_PAYMENT, OrderStage.PAID_SLOT_BOOKED,
                           OrderStage.SENT_TO_KITCHEN, OrderStage.OUT_FOR_DELIVERY,
                           OrderStage.DELIVERED, OrderStage.CANCELLED)]
DETAIL_FIELDS = {
    "delivery_address": ("Address", 255), "apartment_unit": ("Apartment / unit", 120),
    "postal_code": ("ZIP", 20), "contact_number": ("Phone", 32),
    "delivery_instructions": ("Delivery instructions", 500),
}


class EditError(ValueError):
    """Said to the team as it is; nothing was saved."""


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def record(order: Order, who: str, what: str) -> None:
    """One line in the order's history."""
    order.edits = [*(order.edits or []),
                   {"at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "by": who or "admin", "what": what[:1000]}]
    log.info("order_edited", order_number=order.order_number, by=who, what=what[:200])


def is_paid(order: Order) -> bool:
    return order.paid_at is not None and str(order.payment_status) in (
        str(PaymentStatus.PAID), str(PaymentStatus.REFUNDED))


def rider_booked(order: Order) -> bool:
    """A rider booking stands: an AWB, a Shiprocket order not cancelled, or a
    rider booked outside. A cancelled or failed booking only leaves its status
    behind ("Cancelled on Shiprocket"), which used to count as booked forever."""
    courier = order.courier or {}
    return bool(order.uber_delivery_id or courier.get("awb") or courier.get("order_id")
                or courier.get("outside"))


# Stages where the rider is history (kept on record), not a booking to move.
_CLOSED = {str(OrderStage.DELIVERED), str(OrderStage.CANCELLED), str(OrderStage.REFUNDED)}


def rider_in_the_way(order: Order) -> bool:
    """A live rider booking that moving the delivery would leave on the old time."""
    return rider_booked(order) and order.stage not in _CLOSED


def rider_summary(order: Order) -> str:
    """Who has the booking, for the page: "Shiprocket · AWB 123", "Outside · Ravi"."""
    courier = order.courier or {}
    if courier.get("outside"):
        return "Booked outside" + (f" · {courier['rider']}" if courier.get("rider") else "")
    who = courier.get("courier_name") or str(courier.get("provider") or "Courier").title()
    if courier.get("awb"):
        return f"{who} · AWB {courier['awb']}"
    if courier.get("order_id"):
        return f"{who} · waiting for an AWB"
    return "Uber" if order.uber_delivery_id else who


# --- delivery details -------------------------------------------------------------------

async def edit_details(session: AsyncSession, order: Order, customer: Customer | None,
                       form: dict, who: str) -> list[str]:
    """Name, phone, address, apartment, ZIP and instructions. Returns notes
    for the team (e.g. a rider already booked to the old address)."""
    changes: list[str] = []
    for key, (label, limit) in DETAIL_FIELDS.items():
        if key not in form:
            continue
        new = " ".join(str(form.get(key) or "").split())[:limit] or None
        if key == "delivery_instructions":
            new = (str(form.get(key) or "").strip()[:limit]) or None
        if new != getattr(order, key):
            changes.append(f"{label}: {getattr(order, key) or '-'} -> {new or '-'}")
            setattr(order, key, new)
    if customer is not None and "customer_name" in form:
        name = " ".join(str(form.get("customer_name") or "").split())[:120] or None
        if name != customer.name:
            changes.append(f"Customer name: {customer.name or '-'} -> {name or '-'}")
            customer.name = name
    if not changes:
        return ["Nothing changed."]
    record(order, who, "Details: " + "; ".join(changes))
    notes = []
    if rider_in_the_way(order) and any(c.startswith(("Address", "Apartment", "ZIP")) for c in changes):
        notes.append("A rider is already booked to the old address: cancel the booking and book again.")
    return notes


# --- status -------------------------------------------------------------------------------

async def set_status(session: AsyncSession, order: Order, stage: str, who: str) -> list[str]:
    """Any stage by hand, with no message to the customer. Cancelling a paid
    order does not refund it: refund_and_cancel does, after a confirm."""
    if stage not in STAGES:
        raise EditError("Choose one of the listed statuses.")
    if stage == order.stage:
        return ["The order is already at that status."]
    if stage != str(OrderStage.PENDING_PAYMENT) and stage != str(OrderStage.CANCELLED) \
            and not is_paid(order):
        raise EditError("This order was never paid: it can only be Pending Payment or Cancelled.")
    before = order.stage
    order_service.set_stage(order, OrderStage(stage))
    record(order, who, f"Status: {before} -> {stage}")
    await _push_stage(order, OrderStage(stage))
    notes = []
    if stage == str(OrderStage.DELIVERED):
        from app.services import order_updates
        if order_updates.skip_late_feedback(order):
            record(order, who, "No feedback request: set Delivered more than "
                   f"{order_updates.COURIER_MESSAGE_HOURS} hours after the order was due")
            notes.append("The customer will not be asked for feedback: this was set Delivered "
                         f"more than {order_updates.COURIER_MESSAGE_HOURS} hours after it was due.")
    if stage == str(OrderStage.CANCELLED) and is_paid(order) and \
            Decimal(order.refund_amount or 0) < Decimal(order.total or 0):
        notes.append("Cancelled without a refund: the customer was charged "
                     f"{money(Decimal(order.total or 0) - Decimal(order.refund_amount or 0))}. "
                     "Use Refund on this page if they should get it back.")
    if stage == str(OrderStage.CANCELLED):
        from app.services import slots
        await slots.release_holds_for_order(session, order.id, reason="admin_cancelled",
                                            include_booked=True)
    return notes


# --- step times -----------------------------------------------------------------------------

# The steps whose time the team may set by hand (owner, 19 Dec 2026: "delivery
# date option not available": an order pressed Delivered days late kept the
# press as its delivery time). Paid is the payment's own record: never edited.
TIME_STEPS = (("sent_to_kitchen_at", "Sent to kitchen"), ("ready_at", "Ready"),
              ("out_for_delivery_at", "Out for delivery"), ("delivered_at", "Delivered"))
_SLACK = 5 * 60       # seconds a typed time may run ahead of the clock


def _utc(when: datetime | None) -> datetime | None:
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def parse_local(text: str, tz: str) -> datetime | None:
    """A datetime-local value ("2026-12-18T19:40") in the business's zone, as UTC."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise EditError(f"Not a date and time: {text}") from exc
    return moment.replace(tzinfo=ZoneInfo(tz), second=0, microsecond=0).astimezone(timezone.utc)


def set_times(order: Order, form: dict, tz: str, who: str,
              now: datetime | None = None, *, deliver: bool = False) -> list[str]:
    """Set when each step happened (no message to anyone). A blank box clears
    a step's time, but a Delivered order keeps a delivery time; the Delivered
    time is only for an order at Delivered, or one being set Delivered with it
    (deliver: save_times). Times run in step order, after the order was placed
    and not in the future. Everything is checked before anything is set.
    Returns what changed."""
    now = now or datetime.now(timezone.utc)
    delivered = order.stage == str(OrderStage.DELIVERED) or deliver
    wanted = {}
    for column, label in TIME_STEPS:
        if column not in form:
            continue
        value = parse_local(str(form.get(column) or ""), tz)
        if column == "delivered_at":
            if value is not None and not delivered:
                raise EditError("Set the status to Delivered first, then its delivery time.")
            if value is None and delivered:
                raise EditError("A delivered order needs its delivery time.")
        wanted[column] = value
    placed = _utc(order.created_at)
    times = {column: _utc(getattr(order, column)) for column, _ in TIME_STEPS}
    times.update(wanted)
    previous = placed
    for column, label in TIME_STEPS:
        at = times[column]
        if at is None:
            continue
        if (at - now).total_seconds() > _SLACK:
            raise EditError(f"{label} cannot be in the future.")
        if previous is not None and at < previous:
            raise EditError(f"{label} cannot be before the step above it"
                            f"{' (or before the order was placed)' if previous == placed else ''}.")
        previous = at
    changed = []
    zone = ZoneInfo(tz)

    def shown(at):
        return at.astimezone(zone).strftime("%d %b %H:%M %Z") if at else "none"
    for column, label in TIME_STEPS:
        if column in wanted and wanted[column] != _utc(getattr(order, column)):
            before = _utc(getattr(order, column))
            setattr(order, column, wanted[column])
            changed.append(f"{label} time: {shown(before)} -> {shown(wanted[column])}")
            record(order, who, changed[-1])
    # The feedback job asks every Delivered order with a delivery time and no
    # request yet: an old time given now would send "how was your food?" days
    # late (an order delivered with no time recorded had never been asked).
    from app.services import order_updates
    at = _utc(order.delivered_at)
    if "delivered_at" in wanted and delivered and order.feedback_requested_at is None and at \
            and now - at > timedelta(hours=order_updates.COURIER_MESSAGE_HOURS):
        order.feedback_requested_at = now
        record(order, who, "No feedback request: the delivery time set is more than "
               f"{order_updates.COURIER_MESSAGE_HOURS} hours ago")
        changed.append("The customer will not be asked for feedback: the delivery time is more "
                       f"than {order_updates.COURIER_MESSAGE_HOURS} hours ago.")
    return changed


async def refund(session: AsyncSession, order: Order, customer: Customer, amount: Decimal,
                 reason: str, who: str) -> Decimal:
    """Give money back on a paid order (the team confirmed the amount).
    The whole of what is left cancels the order, as every full refund does;
    less is a part refund and the order keeps its status."""
    from app.services import payments
    left = money(Decimal(order.total or 0) - Decimal(order.refund_amount or 0))
    amount = money(amount)
    if not is_paid(order):
        raise EditError("This order was never paid: there is nothing to refund.")
    if amount <= 0 or amount > left:
        raise EditError(f"The refund must be more than 0 and at most {left}.")
    if order.stage == str(OrderStage.DELIVERED):
        # As the Ops API's /refund: the order stays Delivered.
        amount = await payments.refund_delivered(session, order, customer, amount, reason)
    elif amount == left:
        await payments.refund_order(session, order, customer, amount=None, reason=reason)
    else:
        # A part refund before delivery: guarded, loyalty and webhook kept in
        # step, and the customer told (it once went to the gateway alone).
        amount = await payments.refund_part(session, order, customer, amount, reason)
    record(order, who, f"Refunded {amount}: {reason}")
    return amount


async def _push_stage(order: Order, stage: OrderStage) -> None:
    """Zoho follows the order's status (as the order queue's own buttons do).
    Never fatal: the correction is saved whatever Zoho says."""
    try:
        from app.services import crm_sync
        await crm_sync.push_order_stage(order, stage, delivered_at=order.delivered_at)
    except Exception as exc:          # a CRM outage must not undo the edit
        log.warning("order_edit_crm_failed", order_number=order.order_number, error=str(exc)[:200])


# --- slot -----------------------------------------------------------------------------------

async def save_times(session: AsyncSession, order: Order, form: dict, tz: str, who: str,
                     now: datetime | None = None) -> list[str]:
    """The Delivery timeline's Save (owner, 21 Dec 2026: the Delivered box was
    locked behind "Set the status to Delivered first"). A delivery time typed
    for an order not yet Delivered also sets it Delivered, as the Status tab
    would: nobody is messaged, and the feedback request is skipped when the
    time is more than COURIER_MESSAGE_HOURS ago. Every check runs before
    anything changes - the request's session commits even after an error."""
    deliver = bool(str(form.get("delivered_at") or "").strip()) \
        and order.stage != str(OrderStage.DELIVERED)
    if deliver:
        if order.stage in _CLOSED or order.stage == str(OrderStage.PENDING_PAYMENT):
            raise EditError(f"This order is {order.stage}: it cannot be given a delivery time.")
        if not is_paid(order):
            raise EditError("This order was never paid: it cannot be set Delivered.")
    changed = set_times(order, form, tz, who, now, deliver=deliver)
    if deliver:
        changed = [*changed, *await set_status(session, order, str(OrderStage.DELIVERED), who),
                   "The order is now Delivered."]
    return changed


async def slot_choices(session: AsyncSession, order: Order, limit: int = 60) -> list[dict]:
    """The order's kitchen's coming slots, with places left."""
    if order.outlet_id is None:
        return []
    outlet = await session.get(Outlet, order.outlet_id)
    tz = ZoneInfo(getattr(outlet, "timezone", None) or settings.default_timezone)
    rows = (await session.execute(
        select(DeliverySlot).where(DeliverySlot.outlet_id == order.outlet_id,
                                   DeliverySlot.is_active.is_(True),
                                   DeliverySlot.starts_at >= datetime.now(timezone.utc))
        .order_by(DeliverySlot.starts_at).limit(limit))).scalars().all()
    return [{"id": str(s.id), "label": s.label(tz),
             "left": max(0, int(s.capacity or 0) - int(s.reserved_count or 0)),
             "current": s.id == order.slot_id} for s in rows]


def _no_rider_in_the_way(order: Order) -> None:
    """Moving a booked order left the rider on the old time with only a note
    (21 Dec 2026): the booking is cancelled first, then the delivery moved."""
    if rider_in_the_way(order):
        raise EditError(f"A rider is booked for the current time ({rider_summary(order)}): "
                        "cancel the booking first, then move the delivery.")


async def change_slot(session: AsyncSession, order: Order, slot_id: str, who: str,
                      *, overbook: bool = False) -> list[str]:
    """Move the order to another slot of its kitchen: the new place is taken,
    the old one given back, and the kitchen and courier times move with it.
    A full slot is refused unless the team chose to overbook it."""
    from app.services import slots
    try:
        slot = await slots.get_slot(session, slot_id)
    except ValueError:
        slot = None
    if slot is None or slot.outlet_id != order.outlet_id:
        raise EditError("Choose one of this kitchen's slots.")
    if slot.id == order.slot_id:
        return ["The order is already in that slot."]
    _no_rider_in_the_way(order)
    if not overbook and int(slot.reserved_count or 0) >= int(slot.capacity or 0):
        raise EditError("That slot is full. Tick 'Book it even though it is full' to add it anyway.")
    return await _move_to(session, order, slot, who, " (overbooked)" if overbook else "")


async def _move_to(session: AsyncSession, order: Order, slot: DeliverySlot, who: str,
                   note: str = "", *, reschedule: bool = True) -> list[str]:
    """Put the order in this slot: its place taken, the old one given back,
    and (reschedule) the kitchen and courier times moved with it."""
    from app.services import slots
    outlet = await session.get(Outlet, order.outlet_id)
    tz = ZoneInfo(getattr(outlet, "timezone", None) or settings.default_timezone)
    before = order.slot_label or "-"
    await slots.release_holds_for_order(session, order.id, reason="admin_moved",
                                        include_booked=True)
    slot.reserved_count = int(slot.reserved_count or 0) + 1
    session.add(SlotHold(slot_id=slot.id, order_id=order.id,
                         status=SlotHoldStatus.BOOKED if is_paid(order) else SlotHoldStatus.HELD,
                         expires_at=order.payment_link_expires_at or datetime.now(timezone.utc)))
    order.slot_id = slot.id
    order.slot_starts_at, order.slot_ends_at = slot.starts_at, slot.ends_at
    order.slot_label = slot.label(tz)
    # The kitchen and the courier are told relative to the slot.
    if reschedule:
        try:
            from app.services import dispatch, kitchen_alerts
            order.uber_dispatch_due_at = dispatch.due_time(order.slot_starts_at)
            if order.kitchen_notified_at is None:
                order.kitchen_notify_at = kitchen_alerts.notify_time(order.slot_starts_at, outlet)
        except Exception as exc:
            log.warning("order_edit_reschedule_failed", order_number=order.order_number,
                        error=str(exc)[:200])
    record(order, who, f"Slot: {before} -> {order.slot_label}{note}")
    # A live booking was refused before this (_no_rider_in_the_way); a delivered
    # order's rider is history and stays as it was.
    return []


def window_values(order: Order, outlet: Outlet | None) -> dict:
    """The order's delivery window as the form's day / start / end, in the kitchen's time."""
    zone = ZoneInfo(getattr(outlet, "timezone", None) or settings.default_timezone)
    starts, ends = _utc(order.slot_starts_at), _utc(order.slot_ends_at)
    if starts is None:
        return {"day": "", "start": "", "end": "", "zone": zone.key}
    starts = starts.astimezone(zone)
    ends = ends.astimezone(zone) if ends else starts + timedelta(hours=1)
    return {"day": starts.strftime("%Y-%m-%d"), "start": starts.strftime("%H:%M"),
            "end": ends.strftime("%H:%M"), "zone": zone.key}


async def set_delivery_window(session: AsyncSession, order: Order, day: str, start: str,
                              end: str, who: str, *, now: datetime | None = None) -> list[str]:
    """Any delivery date and time, past or future (owner, 19 Dec 2026: "make the
    delivery date editable"). The window is in the kitchen's own time. It goes
    into the kitchen's slot with exactly these times, or into a new slot made
    for this order alone (inactive: never offered to a customer), so the
    courier, kitchen alert, Orders list and Dashboard all follow it. A window
    already over moves the date only: no kitchen alert or courier is set off."""
    if order.outlet_id is None:
        raise EditError("This order has no kitchen: choose its kitchen first.")
    outlet = await session.get(Outlet, order.outlet_id)
    zone = ZoneInfo(getattr(outlet, "timezone", None) or settings.default_timezone)
    try:
        date_ = datetime.strptime((day or "").strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise EditError("Choose the delivery date.") from exc
    try:
        from_t = datetime.strptime((start or "").strip(), "%H:%M").time()
        to_t = datetime.strptime((end or "").strip(), "%H:%M").time()
    except ValueError as exc:
        raise EditError("Give the delivery window's start and end times.") from exc
    if to_t <= from_t:
        raise EditError("The window must end after it starts (same day).")
    starts = datetime.combine(date_, from_t, zone).astimezone(timezone.utc)
    ends = datetime.combine(date_, to_t, zone).astimezone(timezone.utc)
    now = now or datetime.now(timezone.utc)
    if abs((starts - now).days) > 366:
        raise EditError("Choose a date within a year of today.")
    if _utc(order.slot_starts_at) == starts and _utc(order.slot_ends_at) == ends:
        return ["The order already has that delivery time."]
    _no_rider_in_the_way(order)
    # The kitchen's own slot with these exact times, if it has one.
    rows = (await session.execute(
        select(DeliverySlot).where(DeliverySlot.outlet_id == order.outlet_id,
                                   DeliverySlot.starts_at >= starts - timedelta(minutes=1),
                                   DeliverySlot.starts_at <= starts + timedelta(minutes=1))
    )).scalars().all()
    slot = next((s for s in rows if _utc(s.starts_at) == starts and _utc(s.ends_at) == ends), None)
    note = ""
    if slot is None:
        slot = DeliverySlot(outlet_id=order.outlet_id, starts_at=starts, ends_at=ends,
                            capacity=0, reserved_count=0, is_active=False)
        session.add(slot)
        await session.flush()
        note = " (a time set by hand)"
    return await _move_to(session, order, slot, who, note, reschedule=ends > now)


# --- dishes -------------------------------------------------------------------------------

@dataclass
class Bill:
    items: list[dict]
    dish_total: Decimal
    tax: Decimal
    total: Decimal                  # the new bill
    charged: Decimal                # the bill as it stands, before this change
    difference: Decimal             # new bill - charged: > 0 owed, < 0 to refund
    changes: list[str] = field(default_factory=list)
    paid: bool = False
    # For the confirm screen: both bills line by line, the coupon's rate and
    # each dish taken off explained (removed_explained).
    now: "BillParts | None" = None
    new: "BillParts | None" = None
    coupon_rate: Decimal | None = None
    off_dishes: bool = True
    tax_percent: Decimal = ZERO
    removed: list[dict] = field(default_factory=list)


async def quote_dishes(session: AsyncSession, order: Order, quantities: dict[str, int],
                       adds: list[tuple[str, int]]) -> Bill:
    """The order's bill with these quantities (0 takes a dish off) and these
    added dishes, without saving anything."""
    lines = [dict(line) for line in (order.items or []) if isinstance(line, dict)]
    by_id = {str(line.get("retailer_id")): line for line in lines}
    changes = []
    for rid, qty in quantities.items():
        line = by_id.get(rid)
        if line is None:
            continue
        qty = max(0, int(qty))
        old = int(line.get("quantity") or 0)
        if qty != old:
            changes.append(f"{line.get('name') or rid}: {old} -> {qty}")
            line["quantity"] = qty
    wanted = [(rid.strip(), int(q)) for rid, q in adds if rid and rid.strip() and int(q or 0) > 0]
    if wanted:
        dishes = {d.retailer_id: d for d in (await session.execute(
            select(MenuItem).where(MenuItem.retailer_id.in_([r for r, _ in wanted])))).scalars()}
        for rid, qty in wanted:
            dish = dishes.get(rid)
            if dish is None:
                raise EditError(f"No dish {rid} on the menu.")
            if rid in by_id:
                line = by_id[rid]
                old = int(line.get("quantity") or 0)
                line["quantity"] = old + qty
                changes.append(f"{dish.name}: {old} -> {old + qty}")
                continue
            line = {"retailer_id": rid, "name": dish.name, "quantity": qty,
                    "unit_price": f"{money(dish.price)}"}
            if dish.cost_price is not None:
                line["unit_ppp"] = f"{money(dish.cost_price)}"
            lines.append(line)
            by_id[rid] = line
            changes.append(f"{dish.name}: added {qty}")
    kept = []
    for line in lines:
        qty = int(line.get("quantity") or 0)
        if qty <= 0:
            continue
        line["line_total"] = f"{money(Decimal(str(line.get('unit_price') or 0)) * qty)}"
        kept.append(line)
    if not kept:
        raise EditError("An order needs at least one dish: cancel it instead.")
    # The bill as it stands, worked out the same way: it must give back the
    # order's own dishes total and tax, or this order was priced some other
    # way (Shero POS per-dish GST) and is not re-priced here.
    current = [line for line in (order.items or []) if isinstance(line, dict)
               and int(line.get("quantity") or 0) > 0]
    off_dishes = _discount_rule(order, current)
    if off_dishes is None:
        raise EditError("This order's bill cannot be worked out again here (its tax does not "
                        "follow the usual rule): change it in the kitchen's system instead.")
    rate = await _coupon_rate(session, order)
    now = _parts(order, current, off_dishes, rate)
    new = _parts(order, kept, off_dishes, rate)
    paid = is_paid(order)
    # The difference is new bill - bill as it stands, so an earlier goodwill
    # refund is never taken back by a dish change.
    return Bill(items=kept, dish_total=new.dishes, tax=new.tax, total=new.total, charged=now.total,
                difference=money(new.total - now.total), changes=changes, paid=paid,
                now=now, new=new, coupon_rate=rate, off_dishes=off_dishes,
                tax_percent=Decimal(str(settings.tax_percent)),
                removed=removed_explained(order, kept, rate, off_dishes) if not wanted else [])


@dataclass
class BillParts:
    """One bill, line by line, as the confirm screen explains it."""
    dishes: Decimal          # dishes at their list price
    coupon: Decimal          # the coupon's part of the discount
    loyalty: Decimal         # the loyalty points' part
    delivery: Decimal        # delivery fee plus any extra fees
    taxable: Decimal         # what the tax is worked out on
    tax: Decimal
    total: Decimal


def _parts(order: Order, lines: list[dict], off_dishes: bool,
           coupon_rate: Decimal | None = None) -> BillParts:
    """The bill for these lines, as checkout works it out (pricing._settle):
    a dish discount lowers what is taxed, free delivery does not. A
    percentage coupon (`coupon_rate`, e.g. 0.30) follows the dishes, never
    above what it took off at checkout, so a dish taken off gives back what
    the customer paid for it; any other coupon stays what it was, at most
    the dishes."""
    dish_total = money(sum((money(Decimal(str(line.get("unit_price") or 0))
                                  * int(line.get("quantity") or 0)) for line in lines), ZERO))
    # An order's `discount` is the coupon plus the loyalty points (orders.create);
    # loyalty_discount is the points' part. Each is taken off once.
    loyalty = money(order.loyalty_discount)
    coupon = min(max(ZERO, money(order.discount) - loyalty), dish_total)
    if coupon_rate is not None:
        coupon = min(coupon, money(dish_total * coupon_rate))
    taxable = max(ZERO, (dish_total - coupon if off_dishes else dish_total) - loyalty)
    tax = money(taxable * Decimal(str(settings.tax_percent)) / Decimal("100"))
    delivery = money(order.delivery_fee) + money(order.extra_fees)
    total = money(dish_total + delivery + tax - coupon - loyalty)
    return BillParts(dish_total, coupon, loyalty, delivery, taxable, tax, total)


def _bill(order: Order, lines: list[dict], off_dishes: bool,
          coupon_rate: Decimal | None = None) -> tuple[Decimal, Decimal, Decimal]:
    """(dishes, tax, total) for these lines (_parts)."""
    p = _parts(order, lines, off_dishes, coupon_rate)
    return p.dishes, p.tax, p.total


def removed_explained(order: Order, kept: list[dict], coupon_rate: Decimal | None,
                      off_dishes: bool) -> list[dict]:
    """Each dish taken off (or fewer of it), as what the customer paid for
    it: list price, its share of a percentage coupon, then the tax on what
    is left. These add up to the refund but for a paisa of rounding."""
    pct = Decimal(str(settings.tax_percent)) / Decimal("100")
    left = {str(line.get("retailer_id")): int(line.get("quantity") or 0) for line in kept}
    out = []
    for line in order.items or []:
        if not isinstance(line, dict):
            continue
        before = int(line.get("quantity") or 0)
        units = before - left.get(str(line.get("retailer_id")), 0)
        if units <= 0:
            continue
        price = money(Decimal(str(line.get("unit_price") or 0)) * units)
        share = money(price * coupon_rate) if coupon_rate is not None else ZERO
        paid = price - share
        tax = money((paid if off_dishes else price) * pct)
        out.append({"name": str(line.get("name") or line.get("retailer_id")), "units": units,
                    "price": price, "coupon": share, "paid": paid, "tax": tax,
                    "refund": paid + tax})
    return out


async def _coupon_rate(session: AsyncSession, order: Order) -> Decimal | None:
    """The order's coupon as a share of the dishes when it is a percentage
    coupon (SHERO30: 0.30), else None (flat, free delivery, none, or the
    promotion since deleted: the coupon then stays what it was)."""
    if not order.promotion_id:
        return None
    from app.db.models.promotion import DiscountType, Promotion
    promo = await session.get(Promotion, order.promotion_id)
    if promo is None or promo.discount_type != DiscountType.PERCENT:
        return None
    return Decimal(str(promo.discount_value or 0)) / Decimal("100")


def _discount_rule(order: Order, current: list[dict]) -> bool | None:
    """Whether the order's discount came off the dishes (True) or the
    delivery (False): the one that gives back its own tax. None: neither."""
    if order.tax is None:
        return True
    for off_dishes in (True, False):
        dishes, tax, _ = _bill(order, current, off_dishes)
        if tax == money(order.tax) and (order.dish_total is None or dishes == money(order.dish_total)):
            return off_dishes
    return None


def note_reason(order: Order, who: str, reason: str) -> None:
    """Why the dishes change (e.g. "Out of stock: Poornam Boorelu"), in the history."""
    if reason:
        record(order, who, f"Reason: {reason}")


def apply_bill(order: Order, bill: Bill, who: str) -> None:
    """Save the new dishes and bill. On a paid order `total` stays what was
    charged; the refund or top-up settles the difference."""
    order.items = bill.items
    order.item_count = sum(int(line.get("quantity") or 0) for line in bill.items)
    order.dish_total, order.tax = bill.dish_total, bill.tax
    if not bill.paid:
        order.total = bill.total
    record(order, who, "Dishes: " + "; ".join(bill.changes or ["re-priced"])
           + f" (bill {bill.charged} -> {bill.total})")


async def save_unpaid_dishes(session: AsyncSession, order: Order, bill: Bill, who: str) -> list[str]:
    """An unpaid order: new bill, and its old payment link closed so the
    customer cannot pay the old amount."""
    from app.integrations import payment_gateway
    apply_bill(order, bill, who)
    if order.stripe_session_id and str(order.payment_status) in (
            str(PaymentStatus.LINK_SENT), str(PaymentStatus.NOT_STARTED)):
        try:
            await payment_gateway.current().expire_session(order.stripe_session_id)
        except Exception as exc:
            log.warning("order_edit_link_expire_failed", order_number=order.order_number,
                        error=str(exc)[:200])
        order.payment_status = str(PaymentStatus.EXPIRED)
        order.checkout_url = None
        return ["The old payment link is closed. The customer gets a new one when they pay from WhatsApp."]
    return []


async def send_top_up(session: AsyncSession, order: Order, customer: Customer,
                      amount: Decimal, who: str) -> dict:
    """A payment link for dishes added to a paid order, sent on WhatsApp with
    the approved payment_link template (the team confirmed the amount)."""
    from app.integrations import payment_gateway
    from app.integrations.gallabox import templates as tpl
    from app.integrations.gallabox.sender import current_sender

    amount = money(amount)
    if amount <= 0:
        raise EditError("Nothing more to pay.")
    if payment_gateway.uses_razorpay():
        # Only the Stripe webhook settles a top-up (webhooks_stripe).
        raise EditError("Payment links for added dishes work with Stripe only: make a new order "
                        "for the extra dishes instead.")
    n = len(order.top_ups or []) + 1
    number = f"{order.order_number}-T{n}"
    session_info = await payment_gateway.current().create_checkout_session(
        order_id=str(order.id), order_number=number,
        items=[{"name": f"Dishes added to order {order.order_number}", "quantity": 1,
                "unit_price": f"{amount}", "line_total": f"{amount}"}],
        delivery_fee=ZERO, taxes_and_fees=ZERO, currency=order.currency,
        customer_email=customer.email, customer_phone=customer.whatsapp_number)
    entry = {"n": n, "number": number, "amount": f"{amount}", "session_id": session_info["id"],
             "url": session_info["url"], "status": "sent",
             "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
    order.top_ups = [*(order.top_ups or []), entry]
    await current_sender().send_template(
        customer.whatsapp_number, tpl.PAYMENT_LINK, customer.greeting_name, number,
        f"{amount}", order.slot_label or "your chosen slot", button_value=number)
    record(order, who, f"Payment link for {amount} sent ({number})")
    return entry


def top_up_for(order: Order, number: str) -> dict | None:
    return next((t for t in (order.top_ups or []) if t.get("number") == number), None)


async def handle_top_up_paid(session: AsyncSession, order: Order, number: str,
                             payment_intent: str | None, amount: Decimal | None) -> bool:
    """A top-up's payment came in (the Stripe webhook): the order's charged
    total grows by it. Never the order's own paid flow: no second
    confirmation, kitchen alert or Meta purchase event. Idempotent."""
    entry = top_up_for(order, number)
    if entry is None or entry.get("status") == "paid":
        return False
    got = money(amount if amount is not None else entry["amount"])
    order.top_ups = [{**t, "status": "paid", "payment_intent": payment_intent,
                      "paid_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
                     if t.get("number") == number else t for t in order.top_ups]
    order.total = money(Decimal(order.total or 0) + got)
    record(order, "customer", f"Paid {got} for {number}")
    return True


async def top_up_expired(order: Order, number: str) -> None:
    order.top_ups = [{**t, "status": "expired"} if t.get("number") == number
                     and t.get("status") == "sent" else t for t in (order.top_ups or [])]


# --- test mark ----------------------------------------------------------------------------

def mark_test(order: Order, flag: bool, who: str) -> None:
    if bool(order.marked_test) == flag:
        return
    order.marked_test = flag
    record(order, who, "Marked as the team's test order: left out of every figure" if flag
           else "No longer a test order: counted in the figures again")

