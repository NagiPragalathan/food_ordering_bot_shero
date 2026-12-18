"""Paying for a Sweet & Snacks cycle (a one-time order is one cycle).

As Party Orders' payments (app/party/payments.py): WhatsApp carries one stable
link, the pay page (/snacks/pay/<token>), which pays the subscription's open
cycle. The Razorpay payment link is made when the customer taps Pay there,
at the cycle's total as it then stands. Paying is confirmed by Razorpay's
webhook, the customer's signed return, or the cycle job asking Razorpay;
each is safe to repeat. A cycle is confirmed only after a verified payment
(flow image, H): only then are its deliveries made.

A test payment (Test mode, test payments on, a test number) skips Razorpay.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import IntegrationError, PaymentError
from app.core.logging import get_logger
from app.db.models import SnackCycle, SnackDelivery, SnackSubscription
from app.integrations import payment_gateway
from app.integrations.razorpay_gw import checkout as razorpay
from app.snacks import config as snacks_config
from app.snacks import content as c
from app.snacks import rules, sending, subs
from app.snacks.config import SnacksConfig
from app.snacks.subs import aware, now

log = get_logger(__name__)

NOT_STARTED, LINK_SENT, PAID, EXPIRED = "not_started", "link_sent", "paid", "expired"
STATUSES = {NOT_STARTED: "Not requested", LINK_SENT: "Waiting for payment", PAID: "Paid",
            EXPIRED: "Link expired"}
PAID_EVENTS = {"payment_link.paid"}
CLOSED_EVENTS = {"payment_link.expired", "payment_link.cancelled"}
NOTE = "snacks_cycle"


def gateway_ready() -> bool:
    return payment_gateway.uses_razorpay() and not razorpay.mock_mode()


def is_test(sub: SnackSubscription, cfg: SnacksConfig) -> bool:
    return (cfg.mode == snacks_config.TEST and cfg.test_payments
            and cfg.is_test_number(sub.whatsapp_number))


def can_pay(sub: SnackSubscription, cfg: SnacksConfig) -> bool:
    return is_test(sub, cfg) or gateway_ready()


def link_open(cycle: SnackCycle) -> bool:
    expires = aware(cycle.payment_link_expires_at)
    return cycle.payment_status == LINK_SENT and expires is not None and expires > now()


def message_key(sub: SnackSubscription) -> str:
    """The Pay Now message: the plan (signing up), a one-time order, or a later cycle."""
    if sub.kind == "one_time":
        return "order_payment"
    return "payment" if sub.status == "lead" else "cycle_pay_link"


async def request(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle,
                  cfg: SnacksConfig, *, key: str = "payment", send: bool = True,
                  **values) -> bool:
    """The cycle is confirmed: Pay Now goes to WhatsApp (message `key`)."""
    if cycle.total <= 0:
        raise PaymentError(f"the total of {sub.number} is not above zero")
    await _cancel_link(cycle)
    cycle.status = "confirmed"
    cycle.confirmed_at = cycle.confirmed_at or now()
    cycle.payment_status = LINK_SENT
    cycle.payment_requested_at = now()
    hours = cfg.payment_link_hours
    if cycle.starts_on:
        # Never open past the first delivery day: then the cycle is skipped.
        until = (cycle.starts_on - now().astimezone(cfg.tz).date()).days * 24
        hours = max(1, min(hours, until)) if until > 0 else hours
    cycle.payment_link_expires_at = now() + timedelta(hours=hours)
    sub.step = c.PAY
    await subs.move(session, sub, c.PAYMENT, "payment requested")
    await subs.event(session, sub, "payment",
                     f"Payment requested for cycle {cycle.seq}: {cycle.currency} {cycle.total}")
    if not send:
        return True
    body = c.say(cfg, key, first=subs.first(sub), number=sub.number,
                 summary=rules.summary(cycle.items, bill_of(cycle), kind=sub.kind),
                 total=rules.show(cycle.total), hours=hours,
                 date=rules.day(cycle.starts_on), **values)
    return await sending.pay_link(session, sub, cfg, body, what=key,
                                  total=rules.show(cycle.total))


def bill_of(cycle: SnackCycle) -> rules.Bill:
    """The bill a cycle was priced at, for the messages."""
    return rules.Bill(box_total=cycle.box_total, deliveries=max(1, len(cycle.dates or [])),
                      subtotal=cycle.subtotal, plan_discount=cycle.plan_discount,
                      plan_percent=(cycle.plan_discount * 100 / cycle.subtotal).quantize(
                          Decimal("1")) if cycle.subtotal and cycle.plan_discount else Decimal(0),
                      discount=cycle.discount, promo_code=cycle.promo_code,
                      promo_title=cycle.promo_title, points_used=cycle.points_used,
                      points_value=cycle.points_value, delivery_fee=cycle.delivery_fee,
                      total=cycle.total)


async def checkout_url(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle,
                       cfg: SnacksConfig) -> str:
    if not gateway_ready():
        raise PaymentError("Razorpay is not set up for this business")
    if cycle.checkout_url and cycle.payment_link_id:
        return cycle.checkout_url
    expires = max(aware(cycle.payment_link_expires_at) or now(),
                  now() + timedelta(minutes=razorpay.MIN_EXPIRY_MINUTES))
    contact = subs.digits(sub.whatsapp_number)
    customer = {"contact": f"+{contact}"} if contact else {}
    if sub.customer_name:
        customer["name"] = sub.customer_name
    if sub.email:
        customer["email"] = sub.email
    what = "one-time order" if sub.kind == c.ONE_TIME else f"cycle {cycle.seq}"
    body = {
        "amount": razorpay.to_paise(cycle.total),
        "currency": (cycle.currency or settings.currency or "INR").upper(),
        "accept_partial": False,
        "expire_by": int(expires.timestamp()) + 60,
        "reference_id": f"{sub.number}-{cycle.seq}-{int(now().timestamp())}"[
            :razorpay.REFERENCE_LIMIT],
        "description": (f"{settings.business_name} Sweet & Snacks {sub.number}, {what}: "
                        + ", ".join(f"{i['quantity']} x {i['name']} {i.get('pack_label', '')}"
                                    for i in cycle.items))[:razorpay.DESCRIPTION_LIMIT],
        "customer": customer,
        "notify": {"sms": False, "email": False},
        "reminder_enable": False,
        "notes": {NOTE: str(cycle.id), "snacks": sub.number},
        "callback_url": f"{sending.pay_url(sub)}/done",
        "callback_method": "get",
    }
    try:
        created = await razorpay._api("POST", "/payment_links", json_body=body)
    except IntegrationError as exc:
        log.error("snacks_link_failed", number=sub.number, error=str(exc))
        raise PaymentError(f"Razorpay payment link failed: {exc}") from exc
    link_id, url = (created or {}).get("id"), (created or {}).get("short_url")
    if not link_id or not url:
        raise PaymentError(f"Razorpay returned no link for {sub.number}")
    cycle.payment_link_id, cycle.checkout_url = link_id, url
    await subs.event(session, sub, "payment", "Opened Razorpay's checkout",
                     data={"link_id": link_id, "cycle": cycle.seq})
    return url


async def _cancel_link(cycle: SnackCycle) -> None:
    if cycle.payment_link_id:
        await razorpay.expire_session(cycle.payment_link_id)
    cycle.payment_link_id = None
    cycle.checkout_url = None


async def mark_paid(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle,
                    cfg: SnacksConfig, *, payment_id: str | None = None,
                    amount: Decimal | None = None, test: bool = False,
                    by: str | None = None) -> bool:
    """The cycle is paid: its deliveries are made and the customer told.
    False when it already was (webhook and return page may both arrive)."""
    if cycle.paid_at is not None:
        return False
    paid_at = now()
    claimed = await session.execute(
        update(SnackCycle).where(SnackCycle.id == cycle.id, SnackCycle.paid_at.is_(None))
        .values(paid_at=paid_at).returning(SnackCycle.id)
        .execution_options(synchronize_session=False))
    if claimed.first() is None:
        await session.refresh(cycle)
        return False
    if by:
        try:
            await _cancel_link(cycle)
        except Exception as exc:  # noqa: BLE001 - the payment is still recorded
            log.warning("snacks_link_not_closed", number=sub.number, error=str(exc))
    cycle.paid_at = paid_at
    cycle.status = "paid"
    cycle.payment_status = PAID
    cycle.payment_id = payment_id or cycle.payment_id
    cycle.amount_paid = rules.money(amount if amount is not None else cycle.total)
    cycle.test_payment = test
    made = await make_deliveries(session, sub, cycle, test=test)
    first_time = sub.status == "lead"
    if first_time:
        sub.status = "active"
        sub.activated_at = paid_at
        sub.first_delivery_on = made[0].deliver_on if made else cycle.starts_on
    if sub.closed_at is not None:
        sub.closed_at, sub.closed_reason = None, None
    sub.step = c.ACTIVE_STEP
    sub.with_team = False
    upcoming = [d.deliver_on for d in made]
    sub.next_delivery_on = min(upcoming) if upcoming else sub.next_delivery_on
    if sub.kind == c.SUBSCRIPTION:
        from app.snacks import cycles
        sub.next_review_on = cycles.next_review(sub, cfg, after=cycle.ends_on)
    else:
        sub.next_review_on = None
    subs.touch(sub)
    await subs.move(session, sub, c.ACTIVE, "paid")
    how = "test payment" if test else (f"marked paid by {by}" if by else "Razorpay")
    await subs.event(session, sub, "payment",
                     f"Cycle {cycle.seq} paid: {cycle.currency} {cycle.amount_paid} ({how})",
                     data={"payment_id": cycle.payment_id, "test": test, "cycle": cycle.seq})
    await subs.resolve(session, sub, "paid", by=by or "the customer")
    try:
        from app.snacks import loyalty
        async with session.begin_nested():
            await loyalty.on_paid(session, sub, cycle)
    except Exception as exc:  # noqa: BLE001 - points never undo a payment
        log.error("snacks_points_not_moved", number=sub.number, error=str(exc))
    await tell_paid(session, sub, cycle, cfg, made, first_time=first_time)
    await sending.alert_team(session, sub, cfg,
                             f"PAID {rules.show(cycle.amount_paid)}: "
                             f"{len(made)} deliver{'y' if len(made) == 1 else 'ies'} from "
                             f"{rules.day(cycle.starts_on)}")
    log.info("snacks_cycle_paid", number=sub.number, cycle=cycle.seq, test=test)
    return True


async def make_deliveries(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle, *,
                          test: bool = False) -> list[SnackDelivery]:
    """One delivery per day of the paid cycle, numbered SNS-O-2001..."""
    days = sorted({date.fromisoformat(d) for d in cycle.dates or []}) or (
        [cycle.starts_on] if cycle.starts_on else [])
    if not days:
        return []
    share = rules.money(cycle.total / len(days))
    kitchen = rules.kitchen_total(cycle.items)
    made: list[SnackDelivery] = []
    seq = await subs.new_delivery_seq(session)
    for index, day in enumerate(days):
        amount = share if index < len(days) - 1 else rules.money(
            cycle.total - share * (len(days) - 1))
        delivery = SnackDelivery(
            subscription_id=sub.id, cycle_id=cycle.id, seq=seq + index,
            number=f"SNS-O-{seq + index}", deliver_on=day, time_slot=cycle.time_slot,
            status="confirmed", status_times={"confirmed": now().isoformat()},
            outlet_id=sub.outlet_id, outlet_name=sub.outlet_name, items=list(cycle.items),
            address=sub.address, amount=amount, kitchen_amount=kitchen, test=test)
        session.add(delivery)
        made.append(delivery)
    await session.flush()
    await subs.event(session, sub, "delivery",
                     "Deliveries made: " + ", ".join(f"{d.number} on {rules.day(d.deliver_on)}"
                                                    for d in made))
    return made


async def tell_paid(session, sub: SnackSubscription, cycle: SnackCycle, cfg: SnacksConfig,
                    made: list[SnackDelivery], *, first_time: bool) -> bool:
    """13 Subscription Confirmed (the first cycle), else 17 Order Confirmed."""
    head = made[0] if made else None
    values = {"first": subs.first(sub), "number": sub.number, "plan": subs.plan_text(sub),
              "first_delivery": rules.long_day(head.deliver_on) if head else "",
              "next_review": rules.long_day(sub.next_review_on) if sub.next_review_on else "-",
              "order": head.number if head else sub.number,
              "date": rules.long_day(head.deliver_on) if head else "",
              "slot": (head.time_slot if head else cycle.time_slot) or "-",
              "total": rules.show(cycle.amount_paid or cycle.total),
              "more": ("Also: " + ", ".join(f"{d.number} on {rules.day(d.deliver_on)}"
                                             for d in made[1:])) if len(made) > 1 else ""}
    if sub.kind == c.ONE_TIME:
        body = c.say(cfg, "one_time_confirmed", **values)
    elif first_time:
        body = c.say(cfg, "activated", **values)
    else:
        body = c.say(cfg, "order_confirmed", **values)
    if not sending.in_window(sub):
        return await sending.update(session, sub, cfg, "paid", body)
    if sub.kind == c.SUBSCRIPTION and first_time:
        return await sending.buttons(session, sub, body, [c.B_VIEW, c.B_CONTACT], what="paid")
    return await sending.link(session, sub, body, url=sending.page_url(sub),
                              label=c.VIEW_ORDER, what="paid")


async def confirm_from_gateway(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle,
                               cfg: SnacksConfig) -> bool:
    if cycle.paid_at is not None:
        return True
    if not cycle.payment_link_id or not gateway_ready():
        return False
    try:
        state = await razorpay.session_state(cycle.payment_link_id)
    except PaymentError:
        return False
    if state and state.get("payment_status") == "paid":
        await mark_paid(session, sub, cycle, cfg, payment_id=state.get("payment_intent"))
        return True
    return False


async def confirm_from_return(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle,
                              cfg: SnacksConfig, params) -> bool:
    if cycle.paid_at is not None:
        return True
    if (razorpay.verify_callback(params)
            and str(params.get("razorpay_payment_link_id")) == (cycle.payment_link_id or "")
            and str(params.get("razorpay_payment_link_status")).lower() == "paid"):
        await mark_paid(session, sub, cycle, cfg,
                        payment_id=str(params.get("razorpay_payment_id") or "") or None)
        return True
    return await confirm_from_gateway(session, sub, cycle, cfg)


async def _find(session: AsyncSession, link: dict) -> SnackCycle | None:
    found = await subs.cycle_by_link(session, str(link.get("id") or ""))
    if found is not None:
        return found
    cycle_id = str((link.get("notes") or {}).get(NOTE) or "")
    if not cycle_id:
        return None
    import uuid
    try:
        return await session.get(SnackCycle, uuid.UUID(cycle_id))
    except ValueError:
        return None


async def handle_webhook(session: AsyncSession, kind: str, link: dict,
                         payment: dict) -> dict | None:
    """Razorpay's webhook for a snack cycle's link; None when it is not one."""
    cycle = await _find(session, link)
    if cycle is None:
        return None
    sub = await session.get(SnackSubscription, cycle.subscription_id)
    if sub is None:
        return None
    cfg = await snacks_config.load(session)
    if kind in PAID_EVENTS:
        amount = _rupees(payment.get("amount"))
        if amount is not None and rules.money(amount) != rules.money(cycle.total) \
                and cycle.paid_at is None:
            problem = (f"Razorpay took {rules.show(amount)}, but {sub.number} cycle "
                       f"{cycle.seq} costs {rules.show(cycle.total)}. Check it, then mark it "
                       "paid or refund it.")
            await subs.event(session, sub, "payment", problem)
            if await subs.need_team(session, sub, problem):
                await sending.alert_team(session, sub, cfg, "PAYMENT TO CHECK")
            return {"status": "ok", "type": kind, "snacks": sub.number, "paid": False,
                    "check": True}
        paid = await mark_paid(session, sub, cycle, cfg, payment_id=payment.get("id") or None,
                               amount=amount)
        return {"status": "ok", "type": kind, "snacks": sub.number, "paid": paid}
    if kind in CLOSED_EVENTS and cycle.paid_at is None \
            and str(link.get("id") or "") == (cycle.payment_link_id or ""):
        cycle.payment_link_id, cycle.checkout_url = None, None
    return {"status": "ok", "type": kind, "snacks": sub.number}


def _rupees(paise) -> Decimal | None:
    try:
        return Decimal(str(paise)) / 100 if paise is not None else None
    except ArithmeticError:
        return None
