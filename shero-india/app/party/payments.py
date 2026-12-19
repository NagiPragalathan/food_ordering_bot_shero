"""A party order's payment: the Pay Now message, the Razorpay link behind the
pay page, and what happens once it is paid.

The WhatsApp message carries one stable link, the pay page
(/party/pay/<token>). The Razorpay payment link is made when the customer
taps Pay there, at the order's total as it then stands, and reused while it
is open. Paying is confirmed three ways, each of them safe to repeat:
Razorpay's webhook, the customer's signed return to the page, and the
follow-up job asking Razorpay before it lets a link lapse.

A test payment (Test mode, test payments on, a test number) skips Razorpay:
the pay page's button marks the order paid and nobody is charged. Without
Razorpay keys nobody else can pay online: the order goes to an executive.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import IntegrationError, PaymentError
from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.integrations import payment_gateway
from app.integrations.razorpay_gw import checkout as razorpay
from app.party import content as c
from app.party import config as party_config
from app.party import orders, rules, sending
from app.party.config import PartyConfig
from app.party.orders import aware, now

log = get_logger(__name__)

NOT_STARTED, LINK_SENT, PAID, EXPIRED = "not_started", "link_sent", "paid", "expired"
CANCELLED = "cancelled"
STATUSES = {NOT_STARTED: "Not requested", LINK_SENT: "Waiting for payment", PAID: "Paid",
            EXPIRED: "Link expired", CANCELLED: "Link cancelled"}
PAID_EVENTS = {"payment_link.paid"}
CLOSED_EVENTS = {"payment_link.expired", "payment_link.cancelled"}
# A try that failed (a declined card, a UPI payment not approved): the flow
# image's "Payment failure" row, for an executive at once.
FAILED_EVENTS = {"payment.failed"}
# In PartyOrder.nudges_sent: a failed try was handed to an executive; when
# Razorpay was last asked about failed tries (epoch seconds).
FAILED_FLAG, FAILED_CHECKED = "payment:failed", "payment:checked"
# Razorpay is asked about an open link's failed tries at most this often.
FAILED_CHECK_MINUTES = 15


def gateway_ready() -> bool:
    """This business takes Razorpay payments (it has the keys)."""
    return payment_gateway.uses_razorpay() and not razorpay.mock_mode()


def is_test(order: PartyOrder, cfg: PartyConfig) -> bool:
    """This order pays with a test payment: nobody is charged."""
    return (cfg.mode == party_config.TEST and cfg.test_payments
            and cfg.is_test_number(order.whatsapp_number))


def can_pay(order: PartyOrder, cfg: PartyConfig) -> bool:
    return is_test(order, cfg) or gateway_ready()


def link_open(order: PartyOrder) -> bool:
    """Pay Now was sent and has not lapsed."""
    expires = aware(order.payment_link_expires_at)
    return (order.payment_status == LINK_SENT and expires is not None and expires > now())


async def request(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, *,
                  quote: bool = False) -> bool:
    """Send Pay Now (the pay page's link) for the order's total as it stands."""
    if order.total <= 0:
        raise PaymentError(f"the total of {order.number} is not above zero")
    await _cancel_link(order)
    order.payment_status = LINK_SENT
    order.payment_requested_at = now()
    order.payment_link_expires_at = now() + timedelta(hours=cfg.payment_link_hours)
    order.step = c.PAY
    order.followup_at = None
    await orders.move(session, order, c.QUOTE_SENT if quote else c.PAYMENT_PENDING)
    order.retarget_tag = c.RT_QUOTE if quote else c.RT_PAYMENT
    key = "quote" if quote else "payment"
    note = f"\n\n_{order.quote_note}_" if quote and order.quote_note else ""
    body = c.say(cfg, key, first=orders.first(order), number=order.number,
                 summary=rules.summary(order), total=rules.show(order.total),
                 hours=cfg.payment_link_hours, note=note)
    sent = await sending.pay_request(session, order, cfg, key, body,
                                     label=c.VIEW_QUOTE if quote else c.PAY_NOW)
    await orders.event(session, order, "payment",
                       f"Payment requested: {order.currency} {order.total}"
                       + (" (quote)" if quote else ""))
    return sent


async def checkout_url(session: AsyncSession, order: PartyOrder, cfg: PartyConfig) -> str:
    """Razorpay's page for this order: the open link, else a new one."""
    if not gateway_ready():
        raise PaymentError("Razorpay is not set up for this business")
    if order.checkout_url and order.payment_link_id:
        return order.checkout_url
    expires = max(aware(order.payment_link_expires_at) or now(),
                  now() + timedelta(minutes=razorpay.MIN_EXPIRY_MINUTES))
    contact = orders.digits(order.whatsapp_number)
    customer = {"contact": f"+{contact}"} if contact else {}
    if order.customer_name:
        customer["name"] = order.customer_name
    if order.email:
        customer["email"] = order.email
    body = {
        "amount": razorpay.to_paise(order.total),
        "currency": (order.currency or settings.currency or "INR").upper(),
        "accept_partial": False,
        "expire_by": int(expires.timestamp()) + 60,
        # Unique per link: a second link for the same order gets its own.
        "reference_id": f"{order.number}-{int(now().timestamp())}"[:razorpay.REFERENCE_LIMIT],
        "description": _describe(order),
        "customer": customer,
        # WhatsApp carries the link; Razorpay sends no SMS or email of its own.
        "notify": {"sms": False, "email": False},
        "reminder_enable": False,
        "notes": {"party_order": order.number},
        "callback_url": f"{sending.pay_url(order)}/done",
        "callback_method": "get",
    }
    try:
        created = await razorpay._api("POST", "/payment_links", json_body=body)
    except IntegrationError as exc:
        log.error("party_link_failed", number=order.number, error=str(exc))
        raise PaymentError(f"Razorpay payment link failed: {exc}") from exc
    link_id, url = (created or {}).get("id"), (created or {}).get("short_url")
    if not link_id or not url:
        raise PaymentError(f"Razorpay returned no link for {order.number}")
    order.payment_link_id, order.checkout_url = link_id, url
    await orders.event(session, order, "payment", "Opened Razorpay's checkout",
                       data={"link_id": link_id})
    # A quote they went to pay: the journey's next stage.
    await orders.move(session, order, c.PAYMENT_PENDING, forward_only=True)
    log.info("party_link_created", number=order.number, link_id=link_id)
    from app.services import capi
    await capi.record(session, capi.CHECKOUT, f"party-checkout:{order.number}",
                      order.ctwa_clid or "", value=order.total, currency=order.currency,
                      order_id=order.number, content="Party order")
    return url


def _describe(order: PartyOrder) -> str:
    parts = [f"{line['quantity']} x {line['name']}" for line in rules.lines(order)]
    text = f"{settings.business_name} party order {order.number}"
    event = orders.event_line(order)
    if event:
        text += f" ({event})"
    if order.discount and order.discount > 0:
        parts.append(f"{'Coupon ' + order.promo_code if order.promo_code else 'Discount'} "
                     f"-{rules.show(order.discount)}")
    if parts:
        text += ": " + " · ".join(parts)
    return text[:razorpay.DESCRIPTION_LIMIT]


async def _cancel_link(order: PartyOrder) -> None:
    """Close an earlier Razorpay link, so nobody pays an old total."""
    if order.payment_link_id:
        await razorpay.expire_session(order.payment_link_id)
    order.payment_link_id = None
    order.checkout_url = None


async def withdraw(session: AsyncSession, order: PartyOrder, why: str) -> None:
    """Close Pay Now unpaid (the customer said No): nobody can pay it later."""
    if order.paid_at is not None:
        return
    try:
        await _cancel_link(order)
    except (PaymentError, IntegrationError) as exc:   # unreachable: it lapses anyway
        log.warning("party_link_cancel_failed", number=order.number, error=str(exc))
        order.payment_link_id, order.checkout_url = None, None
    if order.payment_status == LINK_SENT:
        order.payment_status = CANCELLED
    await orders.event(session, order, "payment", f"Payment link cancelled: {why}")


async def payment_failed(session: AsyncSession, order: PartyOrder, cfg: PartyConfig,
                         detail: str = "") -> bool:
    """A try to pay failed: an executive verifies it and helps them pay (once
    per order; Pay Now stays open for another try). True when handed over."""
    if order.paid_at is not None or (order.nudges_sent or {}).get(FAILED_FLAG):
        return False
    order.nudges_sent = {**(order.nudges_sent or {}), FAILED_FLAG: 1}
    reason = "Payment failed" + (f": {detail}" if detail else "")
    await orders.event(session, order, "payment", reason)
    order.retarget_tag = c.RT_PAYMENT
    if await orders.need_executive(session, order, reason):
        await sending.alert_team(session, order, cfg, "payment failed: please help them pay")
    return True


async def check_failed(session: AsyncSession, order: PartyOrder, cfg: PartyConfig,
                       at=None) -> bool:
    """Ask Razorpay whether a try on the open link failed (no webhook needed),
    at most every FAILED_CHECK_MINUTES. True when it went to an executive."""
    at = at or now()
    sent = order.nudges_sent or {}
    if order.payment_status != LINK_SENT or not order.payment_link_id \
            or sent.get(FAILED_FLAG) or not gateway_ready() \
            or order.payment_link_id.startswith(razorpay.MOCK_SESSION_PREFIX):
        return False
    last = int(sent.get(FAILED_CHECKED) or 0)
    if last and at.timestamp() - last < FAILED_CHECK_MINUTES * 60:
        return False
    order.nudges_sent = {**sent, FAILED_CHECKED: int(at.timestamp())}
    try:
        link = await razorpay._api("GET", f"/payment_links/{order.payment_link_id}")
    except IntegrationError as exc:
        log.warning("party_failed_check_skipped", number=order.number, error=str(exc))
        return False
    tries = [str(p.get("status") or "").lower() for p in (link or {}).get("payments") or []]
    if "failed" in tries and not any(t in ("captured", "authorized") for t in tries):
        return await payment_failed(session, order, cfg, "Razorpay shows a failed try")
    return False


async def mark_paid(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, *,
                    payment_id: str | None = None, amount: Decimal | None = None,
                    test: bool = False, by: str | None = None,
                    report: dict | None = None) -> bool:
    """The order is paid: confirm it and tell the customer and the team.
    False when it already was (webhook and return page may both arrive).
    `report["told"]` says whether the confirmation reached WhatsApp."""
    if order.paid_at is not None:
        return False
    # Razorpay's webhook and the customer's return page arrive together, each
    # in its own request: the database lets one of them have the order, so
    # the confirmation and the team alert go once.
    paid_at = now()
    claimed = await session.execute(
        update(PartyOrder).where(PartyOrder.id == order.id, PartyOrder.paid_at.is_(None))
        .values(paid_at=paid_at).returning(PartyOrder.id)
        .execution_options(synchronize_session=False))
    if claimed.first() is None:
        await session.refresh(order)
        return False
    if by:
        # Paid outside the gateway (bank transfer, cash): the Pay Now link is
        # closed, so the customer cannot pay the same order a second time.
        try:
            await _cancel_link(order)
        except Exception as exc:  # noqa: BLE001 - the payment is still recorded
            log.warning("party_link_not_closed", number=order.number, error=str(exc))
    order.paid_at = paid_at
    order.payment_status = PAID
    order.payment_id = payment_id or order.payment_id
    order.amount_paid = rules.money(amount if amount is not None else order.total)
    order.test_payment = test
    order.step = c.PAID
    order.with_team = False
    order.followup_at = None
    order.retarget_tag = None
    order.response_tag = c.RESP_YES
    if order.closed_at is not None:
        # Paid after it was closed (a late payment): it is an order again.
        order.closed_at, order.closed_reason = None, None
    orders.touch(order)
    await orders.move(session, order, c.CONFIRMED)
    how = "test payment" if test else (f"marked paid by {by}" if by else "Razorpay")
    await orders.event(session, order, "payment",
                       f"Paid {order.currency} {order.amount_paid} ({how})",
                       data={"payment_id": order.payment_id, "test": test})
    await orders.resolve(session, order, "paid", by=by or "the customer")
    # Party loyalty (app/party/loyalty.py): the points it used are taken and
    # the points it earned are given. A slip there never undoes a payment.
    try:
        from app.party import loyalty
        async with session.begin_nested():
            await loyalty.on_paid(session, order)
    except Exception as exc:  # noqa: BLE001
        log.error("party_points_not_moved", number=order.number, error=str(exc))
    # A quote may be paid days after their last message: after WhatsApp's 24
    # hours the confirmation goes as the template chosen for it.
    told = await sending.update(session, order, cfg, "paid", c.say(
        cfg, "paid", first=orders.first(order), number=order.number,
        event=orders.event_line(order), total=rules.show(order.amount_paid)))
    if report is not None:
        report["told"] = bool(told)
    await sending.alert_team(session, order, cfg, "PAID - confirm the kitchen")
    log.info("party_order_paid", number=order.number, test=test)
    if not test:                                      # a test payment is nobody's purchase
        from app.services import capi
        await capi.record(session, capi.PURCHASE, f"party-purchase:{order.number}",
                          order.ctwa_clid or "", value=order.amount_paid or order.total,
                          currency=order.currency, order_id=order.number, content="Party order")
    return True


async def confirm_from_gateway(session: AsyncSession, order: PartyOrder,
                               cfg: PartyConfig) -> bool:
    """Ask Razorpay whether the order's link was paid. True when it is paid."""
    if order.paid_at is not None:
        return True
    if not order.payment_link_id or not gateway_ready():
        return False
    try:
        state = await razorpay.session_state(order.payment_link_id)
    except PaymentError:
        return False
    if state and state.get("payment_status") == "paid":
        await mark_paid(session, order, cfg, payment_id=state.get("payment_intent"))
        return True
    return False


async def confirm_from_return(session: AsyncSession, order: PartyOrder, cfg: PartyConfig,
                              params) -> bool:
    """The customer came back from Razorpay: their signed return says paid,
    else Razorpay is asked."""
    if order.paid_at is not None:
        return True
    if (razorpay.verify_callback(params)
            and str(params.get("razorpay_payment_link_id")) == (order.payment_link_id or "")
            and str(params.get("razorpay_payment_link_status")).lower() == "paid"):
        await mark_paid(session, order, cfg,
                        payment_id=str(params.get("razorpay_payment_id") or "") or None)
        return True
    return await confirm_from_gateway(session, order, cfg)


async def find_for_link(session: AsyncSession, link: dict) -> PartyOrder | None:
    """The party order a Razorpay payment link belongs to, if it is one."""
    link_id = str(link.get("id") or "")
    if link_id:
        found = (await session.execute(
            select(PartyOrder).where(PartyOrder.payment_link_id == link_id))).scalars().first()
        if found is not None:
            return found
    number = str((link.get("notes") or {}).get("party_order") or "")
    return await orders.by_number(session, number) if number else None


async def handle_webhook(session: AsyncSession, kind: str, link: dict,
                         payment: dict) -> dict | None:
    """Razorpay's webhook for a party order's link; None when the link is not
    a party order's (the ordering bot's webhook carries on)."""
    if kind in FAILED_EVENTS:
        # A failed try names the order in its notes (copied from the link's).
        number = str((payment.get("notes") or {}).get("party_order") or "")
        order = await orders.by_number(session, number) if number else None
        if order is None:
            return None
        cfg = await party_config.load(session)
        reason = str(payment.get("error_description") or "").strip()[:120]
        await payment_failed(session, order, cfg, reason)
        return {"status": "ok", "type": kind, "party_order": order.number}
    order = await find_for_link(session, link)
    if order is None:
        return None
    cfg = await party_config.load(session)
    if kind in PAID_EVENTS:
        amount = _rupees(payment.get("amount"))
        problem = _not_the_orders_total(order, amount, payment.get("currency"))
        if problem and order.paid_at is None:
            # Money came in, but not what this order costs (an older link paid
            # after the quote changed, say). A person decides: confirming it
            # would send the kitchen an order that is not paid for.
            if order.executive_reason != problem[:300]:
                await orders.event(session, order, "payment", problem,
                                   data={"payment_id": payment.get("id") or None})
                order.needs_executive = False
                await orders.need_executive(session, order, problem)
                await sending.alert_team(session, order, cfg, "PAYMENT TO CHECK - " + problem)
            return {"status": "ok", "type": kind, "party_order": order.number,
                    "paid": False, "check": True}
        paid = await mark_paid(session, order, cfg, payment_id=payment.get("id") or None,
                               amount=amount)
        return {"status": "ok", "type": kind, "party_order": order.number, "paid": paid}
    if kind in CLOSED_EVENTS and order.paid_at is None \
            and str(link.get("id") or "") == (order.payment_link_id or ""):
        # That link is closed for good; Pay on the page makes a new one
        # while Pay Now itself is still open.
        order.payment_link_id, order.checkout_url = None, None
    return {"status": "ok", "type": kind, "party_order": order.number}


def _not_the_orders_total(order: PartyOrder, amount: Decimal | None, currency) -> str:
    """What is wrong with a payment Razorpay reports, or "" when it is the
    order's own total (or Razorpay gave no amount to compare)."""
    paid_in = str(currency or "").upper()
    if paid_in and order.currency and paid_in != order.currency.upper():
        return (f"Razorpay took a payment in {paid_in}, but {order.number} is in "
                f"{order.currency}. Check it before confirming.")
    if amount is not None and rules.money(amount) != rules.money(order.total):
        return (f"Razorpay took {rules.show(amount)}, but {order.number} costs "
                f"{rules.show(order.total)}. Check it, then mark it paid or refund it.")
    return ""


def _rupees(paise) -> Decimal | None:
    try:
        return Decimal(str(paise)) / 100 if paise is not None else None
    except ArithmeticError:
        return None


async def lapse(session: AsyncSession, order: PartyOrder, cfg: PartyConfig) -> str:
    """Pay Now has passed its time unpaid: ask Razorpay first, then close the
    link and give the order to an executive. Returns "paid" or "expired"."""
    if await confirm_from_gateway(session, order, cfg):
        return "paid"
    await _cancel_link(order)
    order.payment_status = EXPIRED
    order.response_tag = c.RESP_NONE
    order.retarget_tag = c.RT_PAYMENT
    await orders.event(session, order, "payment", "Payment link expired unpaid")
    if await orders.need_executive(session, order, "Payment link expired unpaid"):
        await sending.alert_team(session, order, cfg, "payment link expired unpaid")
    return "expired"
