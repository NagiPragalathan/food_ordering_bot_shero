"""The Conversions API's hooks in Shero Food Training (app/services/capi.py,
hooked in app/sft/flow.py and app/sft/payments.py): a lead from a
Click-to-WhatsApp ad is a lead, a checkout (the payment link is sent) and a
purchase for Meta, on SMO US's ad account."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core import tenants
from app.core.config import settings_for
from app.db.models.capi import CapiEvent

CLID = "ARAkLkA8rmlFeiCktEJQ-QTwRiyYHAFDLMNDBH0CD3qpjd0HR4irJ6LEkR7JwFF4XvnO2E4Nx0"
REFERRAL = {"source_type": "ad", "source_id": "120210000000001", "headline": "Home food",
            "source_url": "https://fb.me/abc", "ctwa_clid": CLID}


@pytest.fixture
def on(monkeypatch):
    cfg = settings_for(tenants.US)
    monkeypatch.setattr(cfg, "meta_capi_waba_id", "104000000000001")
    monkeypatch.setattr(cfg, "meta_capi_token", "EAAtest-token-000000000000")
    return cfg


async def _events(session):
    return (await session.execute(select(CapiEvent).order_by(CapiEvent.created_at))).scalars().all()


async def test_an_sft_ad_lead_s_journey(session, on, monkeypatch):
    from app.sft import config, flow, leads
    from app.sft import payments as sft_payments
    from tests.sft.conftest import Recorder, event
    from app.integrations.gallabox.sender import use_sender

    cfg = await config.save(session, {"mode": "live"}, "test@shero")
    number = "15551230077"
    with use_sender(Recorder()):
        await flow.handle(session, event("SFT", number=number, referral=dict(REFERRAL),
                                         ad_id="120210000000001"), cfg)
        lead = await leads.get(session, number)
        assert lead.ctwa_clid == CLID
        await flow._enrol(session, lead, cfg)
        await sft_payments.mark_paid(session, lead, cfg, amount=Decimal("99"), currency="usd",
                                     payment_intent="pi_sft_capi")
        await sft_payments.mark_paid(session, lead, cfg, amount=Decimal("99"), currency="usd",
                                     payment_intent="pi_sft_capi")      # Stripe's retry
    rows = {r.name: r for r in await _events(session)}
    assert set(rows) == {"LeadSubmitted", "InitiateCheckout", "Purchase"}
    assert (rows["Purchase"].value, rows["Purchase"].currency, rows["Purchase"].content) == (
        Decimal("99.00"), "USD", "Shero Food Training")
    assert all(r.ctwa_clid == CLID for r in rows.values())
    assert len(await _events(session)) == 3


async def test_an_sft_lead_who_did_not_come_from_an_ad_sends_nothing(session, on):
    from app.sft import config, flow, leads
    from app.sft import payments as sft_payments
    from tests.sft.conftest import Recorder, event
    from app.integrations.gallabox.sender import use_sender

    cfg = await config.save(session, {"mode": "live"}, "test@shero")
    with use_sender(Recorder()):
        await flow.handle(session, event("SFT", number="15551230078"), cfg)
        lead = await leads.get(session, "15551230078")
        await sft_payments.mark_paid(session, lead, cfg, amount=Decimal("99"), currency="usd",
                                     payment_intent="pi_sft_capi2")
    assert await _events(session) == []
