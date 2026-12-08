"""The Conversions API's hooks at their real call sites (app/services/capi.py):
placing an order and sending its payment link, for a customer who came from
a Click-to-WhatsApp ad. (Lead and Purchase are in tests/test_capi.py.)"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core import tenants
from app.core.config import settings_for
from app.db.models import PaymentStatus
from app.db.models.capi import CapiEvent
from app.services import capi, orders, payments
from tests.services.test_dst_payments import _order, dst, quiet, razorpay  # noqa: F401 - fixtures
from tests.services.test_orders import _priced

CLID = "ARAkLkA8rmlFeiCktEJQ-QTwRiyYHAFDLMNDBH0CD3qpjd0HR4irJ6LEkR7JwFF4XvnO2E4Nx0"
REFERRAL = {"source_type": "ad", "source_id": "120210000000001", "ctwa_clid": CLID}


def _on(monkeypatch, tenant):
    cfg = settings_for(tenant)
    monkeypatch.setattr(cfg, "meta_capi_waba_id", "104000000000001")
    monkeypatch.setattr(cfg, "meta_capi_token", "EAAtest-token-000000000000")


async def _events(session):
    return (await session.execute(select(CapiEvent).order_by(CapiEvent.created_at))).scalars().all()


async def test_placing_an_order_is_order_created(session, customer, outlet, monkeypatch):
    _on(monkeypatch, tenants.US)
    customer.referral_payload = dict(REFERRAL)
    order = await orders.create_draft_order(session, customer=customer, outlet=outlet,
                                            priced=_priced())
    row, = await _events(session)
    assert (row.name, row.event_id, row.order_id, row.ctwa_clid) == (
        "OrderCreated", f"order:{order.order_number}", order.order_number, CLID)
    assert row.value == order.total and row.currency == order.currency.upper()


async def test_an_order_by_someone_not_from_an_ad_sends_nothing(session, customer, outlet, monkeypatch):
    _on(monkeypatch, tenants.US)
    await orders.create_draft_order(session, customer=customer, outlet=outlet, priced=_priced())
    assert await _events(session) == []


async def test_sending_the_payment_link_is_a_checkout_on_that_business_s_account(
        session, customer, outlet, dst, quiet, razorpay, monkeypatch):  # noqa: F811
    """SMO India: its own ad account's settings, not Shero US's."""
    _on(monkeypatch, tenants.DST)
    assert not settings_for(tenants.US).meta_capi_token          # Shero US has none here
    _recorded, answers = razorpay
    answers[("POST", "/payment_links")] = {"id": "plink_capi", "short_url": "https://rzp.io/i/c"}
    customer.referral_payload = dict(REFERRAL)
    order = await _order(session, customer, outlet, stripe_session_id=None,
                         payment_status=PaymentStatus.NOT_STARTED)
    await payments.create_payment_link(session, order, customer)
    row, = await _events(session)
    assert (row.name, row.event_id, row.ctwa_clid) == (
        "InitiateCheckout", f"checkout:{order.order_number}", CLID)
    assert row.value == order.total and row.currency == order.currency.upper()


async def test_a_repeat_order_long_after_the_click_is_not_the_ad_s(session, customer, outlet, monkeypatch):
    """An order weeks after the click is not sent: it would credit the ad
    for a customer it did not bring back."""
    _on(monkeypatch, tenants.US)
    customer.referral_payload = dict(REFERRAL)
    customer.created_at = datetime.now(timezone.utc) - timedelta(days=capi.CLICK_DAYS + 1)
    await orders.create_draft_order(session, customer=customer, outlet=outlet, priced=_priced())
    assert await _events(session) == []
    # They click an ad again: what they order now is that ad's.
    capi.note_click(customer, {**REFERRAL, "ctwa_clid": "NEWCLICK"})
    order = await orders.create_draft_order(session, customer=customer, outlet=outlet,
                                            priced=_priced())
    row, = await _events(session)
    assert (row.event_id, row.ctwa_clid) == (f"order:{order.order_number}", "NEWCLICK")


def test_a_free_order_reports_no_value():
    event = CapiEvent(name="Purchase", event_id="purchase:F1", ctwa_clid=CLID,
                      event_time=datetime(2026, 12, 8, tzinfo=timezone.utc),
                      value=Decimal("0.00"), currency="USD", order_id="F1")
    assert capi.payload(event, "1")["custom_data"] == {"order_id": "F1"}
