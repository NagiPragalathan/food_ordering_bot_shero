"""The calls we make to the Shero POS: {pos}/api/external/shero-smo/...

    order          3.1  a paid order, when the payment is confirmed (POS mode)
    order-status   3.2  READY_FOR_PICKUP (our team marked it ready), CANCELLED
                        (cancelled on our side)
    rider-status   3.3  RIDER_ASSIGNED, RIDER_CANCELLED (Shiprocket),
                        OUT_FOR_DELIVERY, DELIVERED

Each is written to the outbox (models/pos.PosOutbox) in the same transaction as
the change it reports and sent by the `pos_outbox` job with the x-api-token
header, in order for each order. No answer or a 5xx, 401, 403 or 429 is tried
again after 1, 2, 5, 10, 30, 60, 120 and 240 minutes, then every 6 hours, for
7 days; a 400, 404, 409 or 422 is not, and shows on the Shero POS page.

An order goes only while POS mode is on, to the store it was placed with, and
a test-payment order only when the Settings page says so (marked TEST). Its
later steps follow it whatever the switch says: the POS has the order. Once an
order is cancelled (either side), nothing after the cancellation is sent.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import object_session

from app.core.config import is_unset, settings
from app.core.logging import get_logger
from app.db.models import Customer, MenuItem, Order, OrderStage, Outlet
from app.db.models.pos import (OUT_FAILED, OUT_PENDING, OUT_SENT, PosOutbox, PosStore,
                               PosStoreItem)
from app.pos import live

log = get_logger(__name__)

SLUG = "shero-smo"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
BACKOFF_MINUTES = (1, 2, 5, 10, 30, 60, 120, 240)
GIVE_UP_AFTER = timedelta(days=7)
REFUSED = {400, 404, 409, 422}
BATCH = 50
CENTS = Decimal("0.01")
TEST_NOTE = "TEST ORDER: paid with a test payment, nobody was charged. Please do not cook."
CANCELLED_STAGES = {str(OrderStage.CANCELLED), str(OrderStage.REFUNDED)}


def connected() -> bool:
    """The POS's address and token are set (Settings page or .env)."""
    return not (is_unset(settings.pos_base_url) or is_unset(settings.pos_api_token))


def url(endpoint: str) -> str:
    return f"{settings.pos_base_url.rstrip('/')}/api/external/{SLUG}/{endpoint}"


def _money(value) -> float:
    return float(Decimal(str(value or 0)).quantize(CENTS, rounding=ROUND_HALF_UP))


def _ms(moment: datetime | None) -> int | None:
    if moment is None:
        return None
    moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def ten_digits(number: str | None) -> str:
    """An Indian mobile number as the POS wants it: 10 digits, no 91."""
    digits = re.sub(r"\D", "", number or "")
    return digits[-10:] if len(digits) >= 10 else digits


def is_test(order: Order) -> bool:
    """Paid with a test payment (nobody charged)."""
    return (order.stripe_session_id or "").startswith("mock_")


def _queue(session, order: Order, endpoint: str, kind: str, payload: dict) -> PosOutbox:
    now = datetime.now(timezone.utc)
    row = PosOutbox(id=uuid.uuid4(), endpoint=endpoint, order_number=order.order_number, kind=kind,
                    payload=payload, queued_at=now, status=OUT_PENDING, attempts=0,
                    next_attempt_at=now)
    session.add(row)
    log.info("pos_call_queued", endpoint=endpoint, kind=kind, order_number=order.order_number)
    return row


# --- 3.1 the order ----------------------------------------------------------------------------
async def order_paid(session: AsyncSession, order: Order, customer: Customer) -> PosOutbox | None:
    """The payment is confirmed: queue the order for its store (POS mode only)."""
    if not live.enabled() or order.pos_store_code:
        return None
    if is_test(order) and not settings.pos_test_orders_on:
        log.info("pos_test_order_not_sent", order_number=order.order_number)
        return None
    store = await live.store_of(session, order.outlet_id)
    if store is None:
        log.warning("pos_order_without_store", order_number=order.order_number)
        return None
    payload = await order_payload(session, order, customer, store)
    order.pos_store_code = store.store_code
    return _queue(session, order, "order", "order", payload)


def _split(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """`total` shared in proportion to `weights`, in paise, adding up exactly."""
    whole = sum(weights, Decimal("0"))
    if not weights or whole <= 0 or total <= 0:
        return [Decimal("0.00")] * len(weights)
    shares = [(total * w / whole).quantize(CENTS, rounding=ROUND_HALF_UP) for w in weights]
    shares[-1] += total - sum(shares, Decimal("0"))
    return shares


async def order_payload(session: AsyncSession, order: Order, customer: Customer,
                        store: PosStore) -> dict:
    """3.1 as agreed: the reference format with changes 1 to 4."""
    lines = [line for line in order.items or [] if int(line.get("quantity") or 0) > 0]
    retailer_ids = [str(line.get("retailer_id")) for line in lines]
    codes = dict((await session.execute(
        select(MenuItem.retailer_id, PosStoreItem.code)
        .join(PosStoreItem, PosStoreItem.menu_item_id == MenuItem.id)
        .where(PosStoreItem.store_id == store.id, MenuItem.retailer_id.in_(retailer_ids)))).all())

    totals = [Decimal(str(line.get("line_total") or 0)) for line in lines]
    # Priced in POS mode, a line carries its own tax and share of the discount
    # (services/pricing.py); an older order is shared out in proportion.
    if all("tax" in line for line in lines):
        taxes = [Decimal(str(line["tax"])) for line in lines]
        discounts = [Decimal(str(line.get("discount") or 0)) for line in lines]
    else:
        taxes = _split(Decimal(order.tax or 0), totals)
        discounts = _split(min(Decimal(order.discount or 0), sum(totals, Decimal("0"))), totals)

    items = []
    for line, line_total, tax, discount in zip(lines, totals, taxes, discounts):
        name = line.get("tax_name") or f"GST {settings.tax_percent:g}%"
        items.append({
            "itemId": codes.get(str(line.get("retailer_id")), str(line.get("retailer_id"))),
            "name": line.get("name") or "",
            "quantity": int(line.get("quantity") or 1),
            "unitPrice": _money(line.get("unit_price")),
            "subTotal": _money(line_total),
            "discount": _money(discount),
            "taxes": [{"name": name, "value": _money(tax)}],
            "total": _money(line_total - discount + tax),
        })

    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    first, _, last = (customer.name or customer.whatsapp_profile_name or "Customer").strip().partition(" ")
    # The customer's own number, never the bot's: the number they gave for this
    # delivery, else their WhatsApp number.
    phone = order.contact_number or customer.whatsapp_number
    asap = bool(order.slot_label) and f", next {settings.instant_lead_minutes} min" in order.slot_label
    info = {
        "orderId": order.order_number,
        "restId": store.store_code,
        "deliveryMode": "delivery",
        "createdAt": _ms(order.paid_at) or _ms(datetime.now(timezone.utc)),
        "subTotal": _money(order.dish_total),
        "totalPackingCharge": _money(order.extra_fees),
        "deliveryCharge": _money(order.delivery_fee),
        "totalTaxes": _money(order.tax),
        "discount": _money(order.discount),
        "discountCode": order.promo_code or None,
        "total": _money(order.total),
        "asap": asap,
        "deliveryWindow": {"from": _ms(order.slot_starts_at), "to": _ms(order.slot_ends_at)},
    }
    if is_test(order):
        info["instruction"] = TEST_NOTE
    address = ", ".join(p for p in (order.delivery_address, order.apartment_unit) if p)
    return {
        "orderInfo": info,
        "payment": {"mode": "online", "provider": "razorpay",
                    "reference": "TEST" if is_test(order) else order.stripe_payment_intent_id},
        "customer": {
            "firstName": first or "Customer", "lastName": last.strip(),
            "phoneNumber": ten_digits(phone),
            "location": {
                "address": address,
                "city": outlet.city if outlet else "",
                "state": outlet.state if outlet else "",
                "pinCode": order.postal_code or "",
                "instructions": order.delivery_instructions or "",
                "latitude": float(order.delivery_latitude) if order.delivery_latitude is not None else None,
                "longitude": float(order.delivery_longitude) if order.delivery_longitude is not None else None,
            },
        },
        "items": items,
    }


# --- 3.2 and 3.3: the order's later steps ------------------------------------------------------
def _session_of(order: Order):
    return object_session(order)


def stage_changed(order: Order, stage: OrderStage, previous: str | None) -> None:
    """From services/orders.set_stage: tell the POS when an order it has is
    cancelled on our side, picked up or delivered."""
    if not order.pos_store_code:
        return
    session = _session_of(order)
    if session is None:
        return
    if str(stage) in CANCELLED_STAGES:
        # Once: Cancelled then Refunded is one cancellation. Not when it was the
        # kitchen that cancelled (it knows).
        if previous in CANCELLED_STAGES or live.applying_pos_status():
            return
        _queue(session, order, "order-status", "CANCELLED",
               {"orderId": order.order_number, "status": "CANCELLED",
                "reason": "Cancelled by SMO India"})
    elif order.cancelled_at is not None:
        # Already cancelled (by us or by the kitchen): a later stage set on our
        # dashboard, e.g. Delivered to tidy up, is not a delivery the POS should hear of.
        log.info("pos_step_after_cancel_not_sent", order_number=order.order_number, stage=str(stage))
    elif stage == OrderStage.OUT_FOR_DELIVERY:
        _rider(session, order, "OUT_FOR_DELIVERY")
    elif stage == OrderStage.DELIVERED:
        _rider(session, order, "DELIVERED")


def ready(order: Order) -> None:
    """Our team marked the food ready (not the kitchen through the POS)."""
    if not order.pos_store_code or live.applying_pos_status():
        return
    session = _session_of(order)
    if session is not None:
        _queue(session, order, "order-status", "READY_FOR_PICKUP",
               {"orderId": order.order_number, "status": "READY_FOR_PICKUP"})


def rider(order: Order, status: str, *, name: str | None = None, phone: str | None = None) -> None:
    """A rider step from Shiprocket: RIDER_ASSIGNED, RIDER_CANCELLED."""
    if not order.pos_store_code:
        return
    session = _session_of(order)
    if session is not None:
        _rider(session, order, status, name=name, phone=phone)


def _rider(session, order: Order, status: str, *, name: str | None = None,
           phone: str | None = None) -> None:
    body: dict = {"orderId": order.order_number, "status": status}
    who = {k: v for k, v in (("name", name), ("phone", ten_digits(phone) if phone else None)) if v}
    if who:
        body["riderDetails"] = who
    _queue(session, order, "rider-status", status, body)


# --- sending ----------------------------------------------------------------------------------
class _Retry(Exception):
    def __init__(self, message: str, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


class _Refused(_Retry):
    pass


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
        return str(body.get("message") or response.text)[:250]
    except ValueError:
        return response.text[:250]


async def post(endpoint: str, payload: dict) -> tuple[int, dict]:
    headers = {"x-api-token": settings.pos_api_token, "content-type": "application/json",
               "accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.post(url(endpoint), json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise _Retry(f"POS not reachable: {exc.__class__.__name__}: {exc}"[:250]) from exc
    if response.status_code < 300:
        try:
            body = response.json()
        except ValueError:
            body = {}
        return response.status_code, body if isinstance(body, dict) else {}
    reason = f"POS answered {response.status_code}: {_message(response)}"
    if response.status_code in REFUSED:
        raise _Refused(reason, response.status_code)
    raise _Retry(reason, response.status_code)


def _backoff(attempts: int) -> timedelta:
    minutes = BACKOFF_MINUTES[attempts - 1] if attempts <= len(BACKOFF_MINUTES) else 360
    return timedelta(minutes=minutes)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


async def flush(session: AsyncSession, *, now: datetime | None = None, limit: int = BATCH) -> dict:
    """Send what is due, oldest first. An order whose earlier call is waiting
    to be tried again waits too, so the POS sees each order's steps in order."""
    counts = {"sent": 0, "retry": 0, "failed": 0}
    if not connected():
        return counts
    now = now or datetime.now(timezone.utc)
    rows = (await session.execute(
        select(PosOutbox).where(PosOutbox.status == OUT_PENDING, PosOutbox.next_attempt_at <= now)
        .order_by(PosOutbox.queued_at).limit(limit))).scalars().all()
    waiting = set((await session.execute(
        select(PosOutbox.order_number).where(PosOutbox.status == OUT_PENDING,
                                             PosOutbox.next_attempt_at > now))).scalars())
    for row in rows:
        if row.order_number in waiting:
            continue
        row.attempts += 1
        try:
            code, body = await post(row.endpoint, row.payload)
        except _Refused as exc:
            row.status, row.next_attempt_at = OUT_FAILED, None
            row.http_status, row.result = exc.http_status, str(exc)[:300]
            counts["failed"] += 1
            waiting.add(row.order_number)
            log.error("pos_call_refused", endpoint=row.endpoint, order_number=row.order_number,
                      error=str(exc))
        except _Retry as exc:
            row.http_status, row.result = exc.http_status, str(exc)[:300]
            if now - _aware(row.queued_at) > GIVE_UP_AFTER:
                row.status, row.next_attempt_at = OUT_FAILED, None
                counts["failed"] += 1
            else:
                row.next_attempt_at = now + _backoff(row.attempts)
                counts["retry"] += 1
            waiting.add(row.order_number)
            log.warning("pos_call_retry", endpoint=row.endpoint, order_number=row.order_number,
                        attempts=row.attempts, error=str(exc))
        else:
            row.status, row.sent_at, row.http_status = OUT_SENT, now, code
            row.result = str(body.get("message") or "")[:300] or None
            if row.endpoint == "order" and body.get("order_id") is not None:
                order = (await session.execute(select(Order).where(
                    Order.order_number == row.order_number))).scalar_one_or_none()
                if order is not None:
                    order.pos_order_id = str(body["order_id"])[:40]
            counts["sent"] += 1
        await session.flush()
    if any(counts.values()):
        log.info("pos_calls_flushed", **counts)
    return counts


async def retry_failed(session: AsyncSession) -> int:
    """Put every refused or abandoned call back in the queue (Shero POS page)."""
    rows = (await session.execute(select(PosOutbox).where(PosOutbox.status == OUT_FAILED))).scalars().all()
    now = datetime.now(timezone.utc)
    for row in rows:
        row.status, row.next_attempt_at, row.attempts = OUT_PENDING, now, 0
    await session.flush()
    return len(rows)


@dataclass
class Status:
    connected: bool
    address: str
    pending: int
    sent: int
    failed: int
    recent: list


async def status(session: AsyncSession, *, limit: int = 30) -> Status:
    counts = dict((await session.execute(
        select(PosOutbox.status, func.count()).group_by(PosOutbox.status))).all())
    recent = (await session.execute(
        select(PosOutbox).order_by(PosOutbox.queued_at.desc()).limit(limit))).scalars().all()
    return Status(connected=connected(),
                  address=url("…") if not is_unset(settings.pos_base_url) else "",
                  pending=int(counts.get(OUT_PENDING, 0)), sent=int(counts.get(OUT_SENT, 0)),
                  failed=int(counts.get(OUT_FAILED, 0)), recent=list(recent))
