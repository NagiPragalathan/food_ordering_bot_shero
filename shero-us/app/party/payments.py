"""A party order's payment: the Pay Now message, the checkout behind the pay
page, and what happens once it is paid.

The business's own gateway takes the money: Razorpay Payment Links in India,
Stripe Checkout in the US (PAYMENT_PROVIDER, app/integrations/payment_gateway.py).
The WhatsApp message carries one stable link, the pay page
(/party/pay/<token>). The checkout is made when the customer taps Pay there,
at the order's total as it then stands, and reused while it is open. Paying
is confirmed three ways, each of them safe to repeat: the gateway's webhook,
the customer's return to the page, and the follow-up job asking the gateway
before it lets a link lapse.

A test payment (Test mode, test payments on, a test number) skips the
gateway: the pay page's button marks the order paid and nobody is charged.
Without the gateway's keys nobody else can pay online: the order goes to an
executive.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import stripe

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import IntegrationError, PaymentError
from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.integrations import payment_gateway
from app.integrations.razorpay_gw import checkout as razorpay
from app.integrations.stripe_gw import checkout as stripe_gw
from app.party import content as c
from app.party import config as party_config
from app.party import orders, rules, sending
from app.party.config import PartyConfig
from app.party.orders import aware, now

log = get_logger(__name__)

NOT_STARTED, LINK_SENT, PAID, EXPIRED = "not_started", "link_sent", "paid", "expired"
STATUSES = {NOT_STARTED: "Not requested", LINK_SENT: "Waiting for payment", PAID: "Paid",
            EXPIRED: "Link expired"}
PAID_EVENTS = {"payment_link.paid"}
CLOSED_EVENTS = {"payment_link.expired", "payment_link.cancelled"}
STRIPE_PAID_EVENTS = {"checkout.session.completed", "checkout.session.async_payment_succeeded"}
STRIPE_CLOSED_EVENTS = {"checkout.session.expired"}
# Stripe's checkout description is cut here (Razorpay has its own limit).
STRIPE_DESCRIPTION_LIMIT = 500


def gateway_ready() -> bool:
    """This business takes online payments (it has its gateway's keys)."""
    return not payment_gateway.mock_mode()


def gateway_name() -> str:
    """"Stripe" or "Razorpay", for the timeline and the team's alerts."""
    return payment_gateway.name()


def _stripe() -> bool:
    return not payment_gateway.uses_razorpay()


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
    """The gateway's page for this order: the open one, else a new one."""
    if not gateway_ready():
        raise PaymentError(f"{gateway_name()} is not set up for this business")
    if order.checkout_url and order.payment_link_id:
        if not _stripe() or await _stripe_still_open(session, order, cfg):
            return order.checkout_url
        if order.paid_at is not None:
            return sending.pay_url(order)
    if _stripe():
        link_id, url = await _stripe_session(order)
    else:
        link_id, url = await _razorpay_link(order)
    order.payment_link_id, order.checkout_url = link_id, url
    await orders.event(session, order, "payment", f"Opened {gateway_name()}'s checkout",
                       data={"link_id": link_id})
    # A quote they went to pay: the journey's next stage.
    await orders.move(session, order, c.PAYMENT_PENDING, forward_only=True)
    log.info("party_link_created", number=order.number, link_id=link_id)
    from app.services import capi
    await capi.record(session, capi.CHECKOUT, f"party-checkout:{order.number}",
                      order.ctwa_clid or "", value=order.total, currency=order.currency,
                      order_id=order.number, content="Party order")
    return url


async def _stripe_still_open(session: AsyncSession, order: PartyOrder,
                             cfg: PartyConfig) -> bool:
    """Stripe's session for this order can still take the payment. A session
    lasts at most 24 hours, Pay Now can last longer: an expired one is
    replaced (and a paid one confirmed) rather than sending them to a dead
    page. When Stripe can't be asked, the session is tried as it is."""
    try:
        state = await stripe_gw.session_state(order.payment_link_id or "")
    except PaymentError:
        return True
    if state is None or state.get("status") == "open":
        return True
    if state.get("payment_status") in ("paid", "no_payment_required"):
        await mark_paid(session, order, cfg, payment_id=state.get("payment_intent"))
        return False
    order.payment_link_id, order.checkout_url = None, None
    return False


async def _stripe_session(order: PartyOrder) -> tuple[str, str]:
    """A Stripe Checkout Session for the order's total, as one line. It
    closes with Pay Now, kept inside the 30 minutes to 24 hours Stripe takes."""
    left = (aware(order.payment_link_expires_at) or now()) - now()
    minutes = max(stripe_gw.MIN_EXPIRY_MINUTES + 2,
                  min(int(left.total_seconds() // 60), stripe_gw.MAX_EXPIRY_MINUTES - 5))
    closes = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    currency = (order.currency or settings.stripe_currency or "usd").lower()
    params: dict = {
        "mode": "payment",
        "line_items": [{
            "quantity": 1,
            "price_data": {
                "currency": currency,
                "unit_amount": stripe_gw.to_minor_units(order.total),
                "product_data": {
                    "name": f"{settings.business_name} party order {order.number}",
                    "description": _describe(order, STRIPE_DESCRIPTION_LIMIT),
                },
            },
        }],
        "expires_at": int(closes.timestamp()),
        "client_reference_id": order.number,
        # Echoed on every webhook: the Stripe webhook hands these to
        # handle_stripe before the ordering bot looks for an order.
        "metadata": {"party_order": order.number},
        "payment_intent_data": {"metadata": {"party_order": order.number}},
        "success_url": f"{sending.pay_url(order)}/done?session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": sending.pay_url(order),
    }
    if order.email:
        params["customer_email"] = order.email
    stripe_gw._apply_api_key()
    try:
        created = await stripe_gw._create(params, order.number)
    except stripe.StripeError as exc:
        log.error("party_link_failed", number=order.number, error=str(exc))
        raise PaymentError(f"Stripe checkout failed: {exc}") from exc
    if not getattr(created, "id", None) or not getattr(created, "url", None):
        raise PaymentError(f"Stripe returned no checkout for {order.number}")
    return created.id, created.url


async def _razorpay_link(order: PartyOrder) -> tuple[str, str]:
    """A Razorpay Payment Link for the order's total."""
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
        "description": _describe(order, razorpay.DESCRIPTION_LIMIT),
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
    return link_id, url


def _describe(order: PartyOrder, limit: int) -> str:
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
    return text[:limit]


async def _cancel_link(order: PartyOrder) -> None:
    """Close an earlier checkout, so nobody pays an old total."""
    if order.payment_link_id:
        await payment_gateway.current().expire_session(order.payment_link_id)
    order.payment_link_id = None
    order.checkout_url = None


async def mark_paid(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, *,
                    payment_id: str | None = None, amount: Decimal | None = None,
                    test: bool = False, by: str | None = None,
                    report: dict | None = None) -> bool:
    """The order is paid: confirm it and tell the customer and the team.
    False when it already was (webhook and return page may both arrive).
    `report["told"]` says whether the confirmation reached WhatsApp."""
    if order.paid_at is not None:
        return False
    # The gateway's webhook and the customer's return page arrive together, each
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
    how = "test payment" if test else (f"marked paid by {by}" if by else gateway_name())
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
    """Ask the gateway whether the order's checkout was paid. True when it is."""
    if order.paid_at is not None:
        return True
    if not order.payment_link_id or not gateway_ready():
        return False
    try:
        state = await payment_gateway.current().session_state(order.payment_link_id)
    except PaymentError:
        return False
    if state and state.get("payment_status") in ("paid", "no_payment_required"):
        await mark_paid(session, order, cfg, payment_id=state.get("payment_intent"))
        return True
    return False


async def confirm_from_return(session: AsyncSession, order: PartyOrder, cfg: PartyConfig,
                              params) -> bool:
    """The customer came back from the checkout: Razorpay's signed return
    says paid, else the gateway is asked (Stripe always is: its return
    carries no signature)."""
    if order.paid_at is not None:
        return True
    if _stripe():
        return await confirm_from_gateway(session, order, cfg)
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
    order = await find_for_link(session, link)
    if order is None:
        return None
    cfg = await party_config.load(session)
    if kind in PAID_EVENTS:
        return await _paid(session, order, cfg, kind, payment_id=payment.get("id") or None,
                           amount=_rupees(payment.get("amount")),
                           currency=payment.get("currency"))
    if kind in CLOSED_EVENTS and order.paid_at is None \
            and str(link.get("id") or "") == (order.payment_link_id or ""):
        # That link is closed for good; Pay on the page makes a new one
        # while Pay Now itself is still open.
        order.payment_link_id, order.checkout_url = None, None
    return {"status": "ok", "type": kind, "party_order": order.number}


async def _paid(session: AsyncSession, order: PartyOrder, cfg: PartyConfig, kind: str, *,
                payment_id: str | None, amount: Decimal | None, currency) -> dict:
    """The gateway says money came in for this order."""
    problem = _not_the_orders_total(order, amount, currency)
    if problem and order.paid_at is None:
        # Money came in, but not what this order costs (an older link paid
        # after the quote changed, say). A person decides: confirming it
        # would send the kitchen an order that is not paid for.
        if order.executive_reason != problem[:300]:
            await orders.event(session, order, "payment", problem,
                               data={"payment_id": payment_id})
            order.needs_executive = False
            await orders.need_executive(session, order, problem)
            await sending.alert_team(session, order, cfg, "PAYMENT TO CHECK - " + problem)
        return {"status": "ok", "type": kind, "party_order": order.number,
                "paid": False, "check": True}
    paid = await mark_paid(session, order, cfg, payment_id=payment_id, amount=amount)
    return {"status": "ok", "type": kind, "party_order": order.number, "paid": paid}


# --- Stripe (SMO US) ------------------------------------------------------------------
def is_party(obj: dict) -> bool:
    """A Stripe object (a Checkout Session or its payment) of a party order."""
    return bool((obj.get("metadata") or {}).get("party_order"))


async def handle_stripe(session: AsyncSession, kind: str, obj: dict) -> dict:
    """Stripe's webhook for a party order's checkout (is_party)."""
    order = None
    if obj.get("object") == "checkout.session" and obj.get("id"):
        order = (await session.execute(
            select(PartyOrder).where(PartyOrder.payment_link_id == obj["id"]))).scalars().first()
    if order is None:
        order = await orders.by_number(session, str((obj.get("metadata") or {})
                                                    .get("party_order") or ""))
    if order is None:
        log.warning("party_stripe_no_order", type=kind)
        return {"status": "ignored", "reason": "party order not found"}
    cfg = await party_config.load(session)
    if kind in STRIPE_PAID_EVENTS:
        if obj.get("payment_status") not in ("paid", "no_payment_required"):
            return {"status": "ok", "type": kind, "party_order": order.number, "paid": False}
        intent = obj.get("payment_intent")
        intent_id = intent.get("id") if isinstance(intent, dict) else intent
        return await _paid(session, order, cfg, kind, payment_id=intent_id or None,
                           amount=_from_minor(obj.get("amount_total")),
                           currency=obj.get("currency"))
    if kind in STRIPE_CLOSED_EVENTS and order.paid_at is None \
            and str(obj.get("id") or "") == (order.payment_link_id or ""):
        # That session is closed for good; Pay on the page makes a new one
        # while Pay Now itself is still open.
        order.payment_link_id, order.checkout_url = None, None
    return {"status": "ok", "type": kind, "party_order": order.number}


def _not_the_orders_total(order: PartyOrder, amount: Decimal | None, currency) -> str:
    """What is wrong with a payment the gateway reports, or "" when it is the
    order's own total (or the gateway gave no amount to compare)."""
    who = gateway_name()
    paid_in = str(currency or "").upper()
    if paid_in and order.currency and paid_in != order.currency.upper():
        return (f"{who} took a payment in {paid_in}, but {order.number} is in "
                f"{order.currency}. Check it before confirming.")
    if amount is not None and rules.money(amount) != rules.money(order.total):
        return (f"{who} took {rules.show(amount)}, but {order.number} costs "
                f"{rules.show(order.total)}. Check it, then mark it paid or refund it.")
    return ""


def _from_minor(value) -> Decimal | None:
    """Stripe's cents as dollars."""
    try:
        return Decimal(int(value)) / 100 if value is not None else None
    except (TypeError, ValueError, ArithmeticError):
        return None


def _rupees(paise) -> Decimal | None:
    try:
        return Decimal(str(paise)) / 100 if paise is not None else None
    except ArithmeticError:
        return None


async def lapse(session: AsyncSession, order: PartyOrder, cfg: PartyConfig) -> str:
    """Pay Now has passed its time unpaid: ask the gateway first, then close the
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
