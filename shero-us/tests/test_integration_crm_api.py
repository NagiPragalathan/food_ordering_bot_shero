"""SMO India's CRM reads (app/api/routes/integration_crm.py): customers,
their stage history and chat, retargeting, offers and payouts, behind SMO
India's own X-Api-Key and nowhere else; and the customer events its webhook
gets (services/ops_webhooks.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.routes import integration, integration_crm
from app.core import tenants
from app.core.config import settings_for
from app.db.models import (Conversation, Customer, CustomerAddress, InboundMessage, LeadStage,
                           Order)
from app.db.models.nudge import NudgeLead, NudgeSend
from app.db.models.ops_webhook import OpsWebhook
from app.db.models.promotion import Promotion
from app.db.session import get_session
from app.services import customers as customer_service
from app.services import ops_webhooks
from app.services.nudges import config as nudge_config

US_KEY = "shk_us_key"
DST_KEY = "shk_dst_key_for_its_crm"


@pytest.fixture
def api(session, monkeypatch):
    monkeypatch.setattr(settings_for(tenants.US), "integration_api_key", US_KEY)
    monkeypatch.setattr(settings_for(tenants.DST), "integration_api_key", DST_KEY)
    app = FastAPI()
    app.include_router(integration.router)
    app.include_router(integration_crm.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    client = TestClient(app)
    client.headers["X-Api-Key"] = DST_KEY
    return client


def _ago(**kw) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**kw)


async def _order(session, customer, outlet, *, number="DST-261204-AAAAA", paid=True,
                 promotion=None, discount="0", paid_at=None, stage=None) -> Order:
    order = Order(order_number=number, customer_id=customer.id, outlet_id=outlet.id,
                  items=[{"retailer_id": "chettinad-sambar-drumstick-sambar",
                          "name": "Drumstick Sambar", "quantity": 2, "unit_price": "12.50"}],
                  dish_total=Decimal("25.00"), delivery_fee=Decimal("4.00"), tax=Decimal("0"),
                  discount=Decimal(discount), total=Decimal("29.00") - Decimal(discount),
                  currency="INR", delivery_address="12 Anna Salai", postal_code="600002",
                  payment_status="paid" if paid else "link_sent",
                  stage=stage or ("Paid & Slot Booked" if paid else "Pending Payment"),
                  paid_at=(paid_at or datetime.now(timezone.utc)) if paid else None,
                  payment_link_expires_at=None if paid else datetime.now(timezone.utc) + timedelta(hours=1),
                  promotion_id=promotion.id if promotion else None,
                  promo_code=promotion.code if promotion else None)
    session.add(order)
    await session.flush()
    return order


# --- who may read --------------------------------------------------------------------------------
def test_only_smo_india_s_key_opens_them(api):
    # SMO US: its key works elsewhere, but these are not there.
    assert api.get("/api/v1/menu", headers={"X-Api-Key": US_KEY}).status_code == 200
    for path in ("/api/v1/customers", "/api/v1/offers", "/api/v1/payouts/split",
                 "/api/v1/nudges/rules"):
        assert api.get(path, headers={"X-Api-Key": US_KEY}).status_code == 404
    # SMO India: its own key, and only that.
    assert api.get("/dst/api/v1/customers").status_code == 200
    assert api.get("/dst/api/v1/customers", headers={"X-Api-Key": US_KEY}).status_code == 401
    assert api.get("/dst/api/v1/customers", headers={"X-Api-Key": ""}).status_code == 401


async def test_the_menu_shows_the_ppp_to_smo_india_only(api, menu):
    dst = api.get("/dst/api/v1/menu").json()["data"]
    dish = next(d for d in dst if d["name"] == "Drumstick Sambar")
    assert dish["ppp"] == "8.16" and dish["margin_percent"] == "34.72"   # (12.50 - 8.16) / 12.50
    us = api.get("/api/v1/menu", headers={"X-Api-Key": US_KEY}).json()["data"]
    assert "ppp" not in us[0] and "margin_percent" not in us[0]


async def test_cursor_paging(api, menu):
    first = api.get("/dst/api/v1/menu", params={"limit": 3}).json()
    assert first["next_cursor"] == "3" and first["next_offset"] == 3
    rest = api.get("/dst/api/v1/menu", params={"limit": 3, "cursor": first["next_cursor"]}).json()
    assert len(rest["data"]) == 1 and rest["next_cursor"] is None
    assert api.get("/dst/api/v1/menu", params={"cursor": "abc"}).status_code == 422


# --- customers -----------------------------------------------------------------------------------
async def test_customers_with_stage_chat_and_counts(api, session, customer, outlet):
    customer.lead_stage = "Cart Created"
    customer.stage_timestamps = {"New Enquiry": _ago(hours=3).isoformat(),
                                 "Cart Created": _ago(hours=1).isoformat()}
    customer.last_seen_at = _ago(minutes=5)
    session.add(Conversation(customer_id=customer.id, step="cart_review",
                             context={"cart": [{"retailer_id": "kerala-sambar-appam",
                                                "name": "Appam", "quantity": 2,
                                                "unit_price": "3.25"}]}))
    session.add(CustomerAddress(customer_id=customer.id, label="Home",
                                address_line1="12 Anna Salai", postal_code="600002",
                                is_default=True))
    other = Customer(whatsapp_number="919840012345", lead_stage="New Enquiry",
                     stage_timestamps={"New Enquiry": _ago(days=2).isoformat()},
                     last_seen_at=_ago(days=2))
    session.add(other)
    await _order(session, customer, outlet)
    await _order(session, customer, outlet, number="DST-261204-BBBBB", paid=False)
    await session.flush()

    body = api.get("/dst/api/v1/customers").json()
    assert body["total"] == 2 and body["data"][0]["id"] == str(customer.id)   # last active first
    row = body["data"][0]
    assert row["phone"] == "17325550142" and row["phone_e164"] == "+17325550142"
    # She has paid: Converted, her new order at Cart Created (owner, 16 Dec 2026).
    assert row["name"] == "Asha Menon" and row["stage"] == "Converted"
    assert row["order_step"] == "Cart Created"
    assert row["stage_entered_at"].endswith("Z") and row["bot_state"] == "cart_review"
    assert (row["orders_count"], row["paid_orders_count"], row["addresses_count"]) == (2, 1, 1)
    assert row["last_active_at"].endswith("Z") and row["first_message_at"]
    nameless = body["data"][1]
    assert nameless["name"] is None and nameless["orders_count"] == 0

    def ids(**params):
        return [c["id"] for c in api.get("/dst/api/v1/customers", params=params).json()["data"]]

    assert ids(stage="converted") == [str(customer.id)]
    assert ids(stage="cart created") == []
    assert ids(stage="new enquiry") == [str(other.id)]
    assert ids(has_paid="true") == [str(customer.id)]
    assert ids(has_ordered="false") == [str(other.id)]
    assert ids(q="9840") == [str(other.id)]
    assert ids(last_active_from=_ago(hours=1).isoformat().replace("+00:00", "Z")) == [str(customer.id)]
    assert ids(sort="name") == [str(customer.id), str(other.id)]
    assert api.get("/dst/api/v1/customers", params={"stage": "Nope"}).status_code == 422
    assert api.get("/dst/api/v1/customers", params={"sort": "nope"}).status_code == 422
    since = api.get("/dst/api/v1/customers",
                    params={"updated_since": _ago(days=1).date().isoformat()}).json()
    assert since["total"] == 2                     # both rows were written just now


async def test_one_customer_with_addresses_cart_and_last_order(api, session, customer, outlet):
    customer.lead_stage = "Converted"
    session.add(Conversation(customer_id=customer.id, step="completed",
                             context={"cuisine": "Chettinad", "outlet_id": str(outlet.id),
                                      "slot_label": "Fri 5 Dec, 7-8 PM",
                                      "cart": [{"retailer_id": "x", "name": "Appam",
                                                "quantity": 1, "unit_price": "3.25"},
                                               {"retailer_id": "y", "name": "Gone",
                                                "quantity": 0}]}))
    session.add(CustomerAddress(customer_id=customer.id, label="Office",
                                address_line1="1 Mount Road", postal_code="600006"))
    await _order(session, customer, outlet, paid_at=_ago(days=1))
    await _order(session, customer, outlet, number="DST-261204-CCCCC")
    await session.flush()

    for ref in (str(customer.id), "+17325550142", "17325550142"):
        assert api.get(f"/dst/api/v1/customers/{ref}").status_code == 200
    data = api.get(f"/dst/api/v1/customers/{customer.id}").json()["data"]
    assert data["cart"] == [{"sku": "x", "name": "Appam", "quantity": 1, "unit_price": "3.25"}]
    assert data["selected_cuisine"] == "Chettinad"
    assert data["selected_kitchen"] == {"code": "EDISON", "name": "Shero Edison"}
    assert data["selected_slot"]["label"] == "Fri 5 Dec, 7-8 PM"
    assert [a["label"] for a in data["addresses"]] == ["Office"]
    assert data["lifetime_paid_amount"] == "58.00" and data["last_order"]["payment_status"] == "paid"
    assert api.get("/dst/api/v1/customers/910000000000").status_code == 404


async def test_stage_history_oldest_first(api, session, customer):
    customer.lead_stage = "Payment Link Sent"
    customer.stage_timestamps = {"Payment Link Sent": _ago(minutes=10).isoformat(),
                                 "New Enquiry": _ago(days=1).isoformat(),
                                 "Cart Created": _ago(hours=2).isoformat()}
    await session.flush()
    body = api.get(f"/dst/api/v1/customers/{customer.id}/stage-history").json()
    assert [(e["stage_from"], e["stage_to"]) for e in body["data"]] == [
        (None, "New Enquiry"), ("New Enquiry", "Cart Created"), ("Cart Created", "Payment Link Sent")]
    recent = api.get(f"/dst/api/v1/customers/{customer.id}/stage-history",
                     params={"from": _ago(hours=3).isoformat().replace("+00:00", "Z")}).json()
    assert [e["stage_to"] for e in recent["data"]] == ["Cart Created", "Payment Link Sent"]
    assert body["current_stage"] == "Payment Link Sent"


async def test_messages_in_and_nudges_out_in_time_order(api, session, customer):
    session.add(InboundMessage(provider_message_id="wamid.1", whatsapp_number=customer.whatsapp_number,
                               payload={"whatsapp": {"from": customer.whatsapp_number,
                                                     "type": "text", "text": {"body": "Hi"}}},
                               created_at=_ago(hours=2)))
    session.add(NudgeSend(customer_id=customer.id, kind="stage", stage="Cart Created",
                          template="smo_cart_reminder", status="sent", sent_at=_ago(hours=1),
                          provider_message_id="gb-1", delivery_status="read"))
    session.add(InboundMessage(provider_message_id="wamid.other", whatsapp_number="919999999999",
                               payload={}, created_at=_ago(hours=1)))
    await session.flush()
    body = api.get(f"/dst/api/v1/customers/{customer.id}/messages").json()
    assert body["total"] == 2
    first, second = body["data"]
    assert first["direction"] == "in" and first["message_id"] == "wamid.1"
    assert second == {**second, "direction": "out", "template_name": "smo_cart_reminder",
                      "status": "read", "message_id": "gb-1"}


async def test_retarget_state(api, session, customer):
    customer.lead_stage = "Cart Created"
    session.add(NudgeLead(customer_id=customer.id, stage="Cart Created",
                          stage_entered_at=_ago(days=2), stage_sent_at=_ago(days=1),
                          bucket="no_response", bucket_from="Cart Created", bucket_at=_ago(hours=20),
                          attempts=1, next_due_at=_ago(hours=-4)))
    session.add(NudgeSend(customer_id=customer.id, kind="no_response", stage="Cart Created",
                          template="dst_rnr_1", status="sent", sent_at=_ago(hours=2)))
    await session.flush()
    data = api.get(f"/dst/api/v1/customers/{customer.id}/retarget-state").json()["data"]
    assert data["sequence_status"] == "no_response" and data["sequence_label"] == "No response"
    assert data["current_stage"] == "Cart Created"          # No response is not a stage
    assert data["last_nudge_template"] == "dst_rnr_1" and data["next_nudge_due_at"].endswith("Z")
    assert data["opted_out"] is False


# --- retargeting --------------------------------------------------------------------------------
async def test_nudge_rules_templates_and_sends(api, session, customer, outlet):
    await nudge_config.save(session, {
        "enabled": True, "timezone": "Asia/Kolkata",
        "messages": [{"name": "smo_cart_reminder", "text": "Hi {name}, your {dish} is waiting.",
                      "source": "whatsapp", "buttons": []}],
        "rules": [{"stage": "Cart Created", "active": True, "wait_hours": 3,
                   "message": "smo_cart_reminder"}]}, "test")
    rules = api.get("/dst/api/v1/nudges/rules").json()["data"]
    assert rules["nudges_enabled"] is True and rules["send_window"]["timezone"] == "Asia/Kolkata"
    cart = next(r for r in rules["rules"] if r["stage"] == "Cart Created")
    assert cart["active"] and cart["template_name"] == "smo_cart_reminder"
    assert [s["sequence"] for s in rules["sequences"]] == ["no_response", "later", "no"]
    templates = api.get("/dst/api/v1/nudges/templates").json()["data"]
    assert templates[0]["placeholders"] == ["name", "dish"]
    assert templates[0]["used_by"] == ["Cart Created"]

    send = NudgeSend(customer_id=customer.id, kind="stage", stage="Cart Created",
                     template="smo_cart_reminder", status="sent", sent_at=_ago(hours=5))
    session.add(send)
    session.add(NudgeSend(customer_id=customer.id, kind="stage", stage="Cart Created",
                          template="smo_cart_reminder", status="failed", error="refused",
                          sent_at=_ago(hours=6)))
    await _order(session, customer, outlet, paid_at=_ago(hours=2))
    await session.flush()
    body = api.get("/dst/api/v1/nudges/sends").json()
    assert body["total"] == 2
    sent = body["data"][0]
    assert sent["order_number"] == "DST-261204-AAAAA" and sent["converted_within_hours"] == 3.0
    assert body["data"][1]["recovered"] is None
    only = api.get("/dst/api/v1/nudges/sends", params={"status": "failed"}).json()
    assert only["total"] == 1
    mine = api.get("/dst/api/v1/nudges/sends", params={"customer": customer.whatsapp_number}).json()
    assert mine["total"] == 2


# --- offers --------------------------------------------------------------------------------------
async def test_offers_and_their_redemptions(api, session, customer, outlet):
    promo = Promotion(title="30% off", code="SHERO30", discount_type="percent",
                      discount_value=Decimal("30"), usage_limit=100)
    session.add(promo)
    await session.flush()
    await _order(session, customer, outlet, promotion=promo, discount="7.50")
    await _order(session, customer, outlet, number="DST-261204-HELD1", paid=False, promotion=promo,
                 discount="7.50")
    await session.flush()

    offer = api.get("/dst/api/v1/offers").json()["data"][0]
    assert offer["code"] == "SHERO30" and offer["status"] == "live"
    assert (offer["used_count"], offer["paid_uses"], offer["held_uses"]) == (2, 1, 1)
    assert offer["discount_given"] == "7.50" and offer["value"] == "30.00"
    assert api.get("/dst/api/v1/offers", params={"status": "expired"}).json()["total"] == 0
    assert api.get("/dst/api/v1/offers/shero30").json()["data"]["id"] == str(promo.id)
    reds = api.get(f"/dst/api/v1/offers/{promo.id}/redemptions").json()
    assert {(r["order_number"], r["state"]) for r in reds["data"]} == {
        ("DST-261204-AAAAA", "counted"), ("DST-261204-HELD1", "held")}
    assert reds["data"][0]["discount_amount"] == "7.50"
    assert api.get("/dst/api/v1/offers/NOPE").status_code == 404


# --- payouts -------------------------------------------------------------------------------------
async def test_payouts_match_the_split(api, session, customer, outlet):
    await _order(session, customer, outlet)
    await _order(session, customer, outlet, number="DST-261204-CANCL", stage="Cancelled")
    await session.flush()
    split = api.get("/dst/api/v1/payouts/split").json()["data"]
    assert split == {**split, "same_for_all": True, "kitchen_percent": "65.00",
                     "shero_percent": "35.00"}
    summary = api.get("/dst/api/v1/payouts/summary", params={"period": "all"}).json()["data"]
    assert summary["order_count"] == 2 and summary["customers_paid_total"] == "58.00"
    # 65% of 25.00 food, once: a cancelled order gives the kitchen nothing.
    assert summary["kitchen_payout_total"] == "16.25"
    assert summary["by_kitchen"][0]["kitchen_code"] == "EDISON"
    orders = api.get("/dst/api/v1/payouts/orders", params={"period": "last_30_days"}).json()
    lines = {o["order_number"]: o for o in orders["data"]}
    assert lines["DST-261204-AAAAA"]["kitchen_amount"] == "16.25"
    assert lines["DST-261204-AAAAA"]["shero_amount"] == "8.75"     # 29 - 16.25 - 4 delivery
    assert lines["DST-261204-CANCL"]["cancelled"] is True
    assert api.get("/dst/api/v1/payouts/summary", params={"period": "bogus"}).status_code == 422
    assert api.get("/dst/api/v1/payouts/summary", params={"kitchen": "NOPE"}).status_code == 404


# --- customer events on the webhook --------------------------------------------------------------
@pytest.fixture
def dst_webhook(monkeypatch):
    for key, value in (("ops_webhook_url", "https://crm.example/hook"),
                       ("ops_webhook_secret", "whsec_test")):
        monkeypatch.setattr(settings_for(tenants.DST), key, value)
    monkeypatch.setattr(settings_for(tenants.US), "ops_webhook_url", "https://usa.example/hook")
    monkeypatch.setattr(settings_for(tenants.US), "ops_webhook_secret", "whsec_us")


async def test_smo_india_queues_customer_events(session, customer, dst_webhook):
    with tenants.use(tenants.DST):
        made, created = await customer_service.get_or_create_customer(session, "+91 98400 55555")
        assert created
        customer_service.record_stage(made, LeadStage.DETAILS_CAPTURED)
        await session.flush()
        rows = (await session.execute(select(OpsWebhook).order_by(OpsWebhook.queued_at))).scalars().all()
        assert [r.event for r in rows] == ["customer.created", "customer.stage_changed"]
        assert rows[1].order_number == f"cus_{made.id.hex}"
        assert rows[1].payload["data"] == {"stage": "Details Captured", "previous_stage": "New Enquiry"}
        body = await ops_webhooks._body(session, rows[1])
        assert body["customer"]["id"] == str(made.id) and body["customer"]["stage"] == "Details Captured"
        assert "order_number" not in body and body["phone"] == "919840055555"


async def test_smo_us_gets_no_customer_events(session, dst_webhook):
    with tenants.use(tenants.US):
        made, _ = await customer_service.get_or_create_customer(session, "+1 732 555 0199")
        customer_service.record_stage(made, LeadStage.DETAILS_CAPTURED)
        await session.flush()
        assert (await session.execute(select(OpsWebhook))).scalars().all() == []


async def test_no_customer_events_while_the_webhook_is_not_set(session):
    with tenants.use(tenants.DST):
        made, _ = await customer_service.get_or_create_customer(session, "+91 98400 66666")
        await session.flush()
        assert (await session.execute(select(OpsWebhook))).scalars().all() == []


async def test_paying_with_a_coupon_tells_smo_indias_crm(session, customer, outlet, dst_webhook,
                                                        monkeypatch):
    from app.db.models import OrderStage, PaymentStatus
    from app.services import crm_sync, payments

    async def nothing(*_, **__):
        return True
    for target, name in ((payments, "send_payment_confirmation"),
                         (payments, "send_preparing_message"),
                         (crm_sync, "convert_and_record_order")):
        monkeypatch.setattr(target, name, nothing)
    promo = Promotion(title="30% off", code="SHERO30", discount_type="percent",
                      discount_value=Decimal("30"), is_active=True)
    session.add(promo)
    await session.flush()
    order = Order(order_number="DST-261204-CPN01", customer_id=customer.id, outlet_id=outlet.id,
                  promotion_id=promo.id, promo_code="SHERO30", items=[],
                  dish_total=Decimal("40.00"), discount=Decimal("12.00"),
                  loyalty_discount=Decimal("0"), total=Decimal("28.00"),
                  payment_status=PaymentStatus.LINK_SENT, stage=OrderStage.PENDING_PAYMENT)
    session.add(order)
    await session.flush()

    with tenants.use(tenants.DST):
        assert await payments.handle_payment_success(session, order, customer)
        await session.flush()
    rows = (await session.execute(select(OpsWebhook).where(
        OpsWebhook.event == ops_webhooks.OFFER_REDEEMED))).scalars().all()
    assert len(rows) == 1 and rows[0].order_number == f"cus_{customer.id.hex}"
    assert rows[0].payload["data"] == {"order_number": "DST-261204-CPN01", "code": "SHERO30",
                                       "offer_id": str(promo.id), "discount_amount": "12.00",
                                       "order_subtotal": "40.00"}
