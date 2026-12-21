"""How a customer paid: UPI QR, UPI app, UPI ID, card, Apple Pay...

Owner, 21 Dec 2026 ("Need to know how many orders paid via QR Code", then
"can we record"): saved on the order when the payment is confirmed
(orders.payment_method), read from the payment service by the payment's id.
Best effort: a payment service that is slow or down never holds up
confirming a paid order; `backfill` fills in what was missed.

Codes kept: Razorpay's method, with the UPI flow ("upi:qr", "upi:intent",
"upi:collect"); Stripe's payment method type, a card's wallet in its place
("apple_pay", "google_pay").
"""

from __future__ import annotations

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import Order

log = get_logger(__name__)

LOOKUP_SECONDS = 6

LABELS = {
    "upi:qr": "UPI QR", "upi:intent": "UPI app", "upi:collect": "UPI ID", "upi:in_app": "UPI app",
    "upi": "UPI", "card": "Card", "netbanking": "Netbanking", "wallet": "Wallet", "emi": "EMI",
    "cardless_emi": "Cardless EMI", "paylater": "Pay later", "apple_pay": "Apple Pay",
    "google_pay": "Google Pay", "link": "Stripe Link", "cashapp": "Cash App",
    "us_bank_account": "Bank account", "amazon_pay": "Amazon Pay",
}


def label(code: str | None) -> str:
    """The method as the team reads it ("UPI QR"); "" when not known."""
    if not code:
        return ""
    return LABELS.get(code) or code.replace("upi:", "UPI ").replace("_", " ").capitalize()


def from_razorpay(payment: dict | None) -> str | None:
    """A Razorpay payment entity's method; UPI with its flow (qr, intent, collect)."""
    method = str((payment or {}).get("method") or "").strip().lower()
    if not method:
        return None
    if method == "upi":
        flow = str(((payment or {}).get("upi") or {}).get("flow") or "").strip().lower()
        return f"upi:{flow}"[:40] if flow else "upi"
    return method[:40]


def from_stripe(intent) -> str | None:
    """A Stripe PaymentIntent (payment_method expanded): its type, or a card's wallet."""
    pm = (intent or {}).get("payment_method") if intent else None
    if not pm or isinstance(pm, str):
        return None
    kind = str(pm.get("type") or "").lower()
    if kind == "card":
        wallet = ((pm.get("card") or {}).get("wallet") or {}).get("type")
        return str(wallet or "card")[:40]
    return kind[:40] or None


async def _lookup(payment_id: str) -> str | None:
    if payment_id.startswith("pay_"):
        from app.integrations.razorpay_gw import checkout as razorpay
        if razorpay.mock_mode():
            return None
        return from_razorpay(await razorpay._api("GET", f"/payments/{payment_id}"))
    if payment_id.startswith("pi_"):
        import stripe

        from app.integrations.stripe_gw import checkout as stripe_checkout
        if stripe_checkout.mock_mode():
            return None
        stripe_checkout._apply_api_key()
        return from_stripe(await stripe.PaymentIntent.retrieve_async(payment_id,
                                                                       expand=["payment_method"]))
    return None


async def record(order: Order, method: str | None = None) -> str | None:
    """Save how `order` was paid: `method` when the caller has it (Razorpay's
    webhook carries it), else asked of the payment service. Never raises."""
    if method:
        order.payment_method = method
        return method
    if order.payment_method or not order.stripe_payment_intent_id:
        return order.payment_method
    try:
        found = await asyncio.wait_for(_lookup(order.stripe_payment_intent_id), LOOKUP_SECONDS)
    except Exception as exc:  # noqa: BLE001 - best effort, never block a payment
        log.warning("payment_method_unread", order_number=order.order_number,
                    error=f"{type(exc).__name__}: {exc}"[:200])
        return None
    if found:
        order.payment_method = found
    return found


async def backfill(session: AsyncSession) -> dict:
    """Paid orders with a payment id and no method yet: ask the payment service."""
    rows = (await session.execute(
        select(Order).where(Order.paid_at.is_not(None), Order.payment_method.is_(None),
                            Order.stripe_payment_intent_id.is_not(None)))).scalars().all()
    done = {}
    for order in rows:
        found = await record(order)
        done[order.order_number] = found
    await session.flush()
    return done


def split(codes) -> list[tuple[str, int]]:
    """Paid orders by how they were paid, most first: [("UPI app", 9), ("Card", 2)]."""
    counts: dict[str, int] = {}
    for code in codes:
        name = label(code) or "Not recorded"
        counts[name] = counts.get(name, 0) + 1
    return sorted(counts.items(), key=lambda kv: (kv[0] == "Not recorded", -kv[1], kv[0]))


async def paid_by(session: AsyncSession, first, last, tz: str) -> list[tuple[str, int]]:
    """The WhatsApp orders paid in first..last (days in `tz`), by how they were
    paid; test payments and the team's test orders left out."""
    from app.services import metrics
    from app.sft import periods
    rng = periods.resolve("custom", first.isoformat(), last.isoformat(), tz=tz)
    codes = (await session.execute(
        select(Order.payment_method).where(*metrics.real_paid(), Order.marked_test.is_not(True),
                                           *rng.where(metrics.paid_on())))).scalars().all()
    return split(codes)
