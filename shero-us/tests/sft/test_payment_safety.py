"""SFT payments that must not take money twice unseen: a checkout at an old
price is closed before a new one opens, and a second payment for an
enrolled lead becomes a team task to refund it."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.sft import config, leads, payments
from tests.sft.test_payments import COURSE, _wants_to_pay


def _paid(lead, session_id: str, intent: str) -> dict:
    return {"id": session_id, "object": "checkout.session", "payment_status": "paid",
            "amount_total": 9900, "currency": "usd", "payment_intent": intent,
            "metadata": {"kind": "sft", "sft_token": lead.pay_token}}


async def test_a_second_payment_is_given_to_the_team(session, rec):
    cfg = await config.save(session, {"mode": "live", "course_url": COURSE}, "t")
    lead = await _wants_to_pay(session, cfg)
    await payments.handle_stripe(session, "checkout.session.completed", _paid(lead, "cs_1", "pi_1"))
    assert lead.paid_at and not lead.needs_attention
    # Stripe's retry of the same payment is nothing new.
    await payments.handle_stripe(session, "checkout.session.completed", _paid(lead, "cs_1", "pi_1"))
    assert "paid_twice" not in (lead.attention_raised or [])
    # Another checkout, paid as well: one of them is refunded by the team.
    await payments.handle_stripe(session, "checkout.session.completed", _paid(lead, "cs_2", "pi_2"))
    assert lead.needs_attention and lead.attention_stage == "paid_twice"
    assert lead.payment_intent_id == "pi_1"                   # still enrolled on the first


async def test_a_new_price_closes_the_old_checkout_first(session, rec, monkeypatch):
    cfg = await config.save(session, {"mode": "live", "course_url": COURSE}, "t")
    lead = await _wants_to_pay(session, cfg)
    lead.checkout_session_id, lead.checkout_url = "cs_old", "https://checkout.stripe.com/old"
    lead.checkout_expires_at = leads.now() + timedelta(hours=5)
    lead.checkout_amount = Decimal("149")                  # the price was different then
    closed, made = [], []

    async def expire(session_id):
        closed.append(session_id)

    class Created:
        id, url = "cs_new", "https://checkout.stripe.com/new"

    async def create(params, reference):
        made.append(params)
        return Created
    monkeypatch.setattr(payments.checkout, "expire_session", expire)
    monkeypatch.setattr(payments.checkout, "_create", create)
    url = await payments.checkout_url(session, lead, cfg)
    assert closed == ["cs_old"] and url == Created.url and lead.checkout_session_id == "cs_new"
    # Same price, still open: the same checkout, nothing closed.
    assert await payments.checkout_url(session, lead, cfg) == Created.url
    assert closed == ["cs_old"] and len(made) == 1
