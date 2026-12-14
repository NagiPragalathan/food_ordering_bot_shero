"""Party Orders in DST India's own CRM (app/party/crm.py): what each order
tells the CRM, that only a changed order is sent, and that a failed send is
tried again later and never given up. The CRM itself is never called: post is
replaced."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core import tenants
from app.core.config import settings_for
from app.party import config, crm, orders, payments
from app.party import content as c
from app.workers import jobs
from tests.party.conftest import NUMBER, to_link

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def linked(india, monkeypatch):
    """The CRM's address and key are set for SMO India."""
    monkeypatch.setattr(india, "crm_api_url", "https://crm.example.test/")
    monkeypatch.setattr(india, "crm_api_token", "test-token")
    return india


@pytest.fixture
def crm_side(monkeypatch):
    """The CRM, as what it was sent; it answers with its lead's id, or fails
    while `fail` is set."""
    class Side:
        def __init__(self) -> None:
            self.sent: list[dict] = []
            self.fail: str | None = None

        async def post(self, payload: dict) -> dict:
            if self.fail:
                raise crm._Failed(self.fail)
            self.sent.append(payload)
            return {"success": True, "leadId": "lead-1", "created": len(self.sent) == 1}

    side = Side()
    monkeypatch.setattr(crm, "post", side.post)
    return side


def _paid(order) -> None:
    order.items = [{"name": "Chicken Biryani", "retailer_id": "chicken-biryani",
                    "quantity": 40, "unit_price": "180"}]
    order.dish_total, order.tax, order.total = Decimal("7200"), Decimal("360"), Decimal("7560")
    order.event_type, order.event_date, order.guest_count = "Birthday", date(2026, 12, 20), 40
    order.payment_status, order.paid_at = payments.PAID, NOW
    order.amount_paid, order.test_payment = Decimal("7560"), True
    order.stage = c.CONFIRMED


async def test_nothing_is_sent_until_the_crm_is_set(session, cfg, rec, crm_side):
    await to_link(session, cfg)
    assert not crm.connected()
    assert await crm.sync(session, now=NOW) == {"sent": 0, "failed": 0}
    assert crm_side.sent == []


async def test_never_for_shero_usa(session, cfg, rec, linked, crm_side):
    await to_link(session, cfg)
    with tenants.use(tenants.US):
        assert not crm.connected()
        assert await crm.sync(session, now=NOW) == {"sent": 0, "failed": 0}
    assert crm_side.sent == []


async def test_a_new_lead_goes_to_the_crm_once(session, cfg, rec, linked, crm_side):
    order = await to_link(session, cfg)
    assert await crm.sync(session, now=NOW) == {"sent": 1, "failed": 0}
    [sent] = crm_side.sent
    assert sent["event"] == "party.sync" and sent["version"] == crm.VERSION
    assert sent["event_id"].startswith(f"{order.number}:") and sent["crm_lead_id"] is None
    assert sent["customer"]["phone"] == NUMBER and sent["customer"]["name"] == "Priya"
    party = sent["party_order"]
    assert party["number"] == order.number and party["stage"] == c.LINK_SENT
    assert party["pipeline"] == "detailsCaptured" and party["lead_stage"] == "CONTACTED"
    assert party["test"] is True                      # Party Orders is in Test
    assert party["order_status"] is None              # no order before it is paid
    assert order.crm_lead_id == "lead-1" and order.crm_synced_at == NOW
    assert order.crm_attempts == 0 and order.crm_error is None

    # Unchanged: nothing more is sent, however often the job runs.
    assert await crm.sync(session, now=NOW + timedelta(minutes=1)) == {"sent": 0, "failed": 0}
    assert len(crm_side.sent) == 1


async def test_paid_is_a_won_lead_with_its_order(session, cfg, rec, linked, crm_side):
    order = await to_link(session, cfg)
    await crm.sync(session, now=NOW)
    _paid(order)
    await session.flush()
    assert (await crm.sync(session, now=NOW + timedelta(minutes=1)))["sent"] == 1
    sent = crm_side.sent[-1]
    assert sent["crm_lead_id"] == "lead-1"            # the same lead, updated
    party = sent["party_order"]
    assert party["pipeline"] == "converted" and party["lead_stage"] == "WON"
    assert party["order_status"] == "CONFIRMED"
    assert party["items"] == [{"name": "Chicken Biryani", "sku": "chicken-biryani",
                               "quantity": 40, "rate": "180.00", "amount": "7200.00"}]
    assert party["money"]["total"] == "7560.00" and party["payment"]["amount_paid"] == "7560.00"
    assert party["payment"]["paid_at"] == NOW.isoformat() and party["payment"]["test"] is True
    assert party["event"] == {"type": "Birthday", "date": "2026-12-20", "guests": 40,
                              "serving_time": None}

    order.stage = c.DELIVERED
    await session.flush()
    await crm.sync(session, now=NOW + timedelta(minutes=2))
    assert crm_side.sent[-1]["party_order"]["order_status"] == "DELIVERED"


async def test_a_live_order_is_not_a_test(session, cfg, rec, linked, crm_side):
    order = await to_link(session, cfg)
    live = cfg.model_copy(update={"mode": config.LIVE})
    assert crm.snapshot(order, live)["party_order"]["test"] is False
    order.test_payment = True
    assert crm.snapshot(order, live)["party_order"]["test"] is True


async def test_lost_not_serviceable_and_abandoned(session, cfg, rec, linked):
    order = await to_link(session, cfg)
    order.serviceable = False
    assert crm.pipeline_for(order) == "notServiceable"
    order.serviceable, order.payment_status = True, payments.EXPIRED
    assert crm.pipeline_for(order) == "paymentAbandoned"
    assert crm.lead_stage_for(order) == "CONTACTED"
    order.response_tag = c.RESP_NO
    assert crm.lead_stage_for(order) == "LOST"
    order.response_tag, order.closed_at = c.RESP_YES, NOW
    assert crm.lead_stage_for(order) == "LOST"
    _paid(order)                                      # paid is never lost
    assert crm.lead_stage_for(order) == "WON" and crm.pipeline_for(order) == "converted"


async def test_a_failed_send_waits_then_tries_again(session, cfg, rec, linked, crm_side):
    order = await to_link(session, cfg)
    crm_side.fail = "CRM answered 404: Not found"
    assert await crm.sync(session, now=NOW) == {"sent": 0, "failed": 1}
    assert order.crm_attempts == 1 and order.crm_error == "CRM answered 404: Not found"
    assert order.crm_next_attempt_at == NOW + timedelta(minutes=1)
    assert crm.status(order).startswith("Not in the CRM yet: CRM answered 404")

    # Not before its time...
    assert await crm.sync(session, now=NOW + timedelta(seconds=30)) == {"sent": 0, "failed": 0}
    # ...then again, and waiting longer each time.
    assert (await crm.sync(session, now=NOW + timedelta(minutes=1)))["failed"] == 1
    assert order.crm_attempts == 2
    assert order.crm_next_attempt_at == NOW + timedelta(minutes=1) + timedelta(minutes=2)

    crm_side.fail = None
    later = NOW + timedelta(minutes=10)
    assert (await crm.sync(session, now=later))["sent"] == 1
    assert order.crm_attempts == 0 and order.crm_error is None
    assert order.crm_next_attempt_at is None and order.crm_lead_id == "lead-1"
    assert crm.status(order).startswith("In the CRM (updated")


def test_the_wait_grows_to_six_hours_and_never_stops():
    assert crm._wait(1) == timedelta(minutes=1)
    assert crm._wait(8) == timedelta(minutes=240)
    assert crm._wait(9) == crm._wait(500) == timedelta(hours=6)


async def test_one_batch_at_a_time(session, cfg, rec, linked, crm_side):
    for tail in range(3):
        await to_link(session, cfg)
        order = await orders.current(session, NUMBER)
        order.closed_at = NOW                          # the next to_link starts a new one
        await session.flush()
    assert (await crm.sync(session, now=NOW, limit=2))["sent"] == 2
    assert (await crm.sync(session, now=NOW, limit=2))["sent"] == 1


async def test_the_job_runs_for_smo_india_only(session, cfg, rec, linked, crm_side, monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def same_session():
        yield session
    monkeypatch.setattr(jobs, "session_scope", same_session)
    await to_link(session, cfg)
    assert await jobs.sync_party_crm() == 1
    assert jobs.ALL_JOBS["party_crm"] is jobs.sync_party_crm


async def test_the_order_page_says_whether_it_is_in_the_crm(session, cfg, rec, client, crm_side,
                                                            india, monkeypatch):
    order = await to_link(session, cfg)
    page = client.get(f"/dst/admin/party?order={order.number}").text
    assert "data-party-crm" not in page                # no CRM set: nothing about it
    monkeypatch.setattr(india, "crm_api_url", "https://crm.example.test/")
    monkeypatch.setattr(india, "crm_api_token", "test-token")
    assert "Not sent to the CRM yet" in client.get(f"/dst/admin/party?order={order.number}").text
    crm_side.fail = "CRM answered 404: Not found"
    await crm.sync(session, now=NOW)
    assert "Not in the CRM yet: CRM answered 404" in client.get(
        f"/dst/admin/party?order={order.number}").text
