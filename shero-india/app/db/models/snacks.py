"""Sweet & Snacks: a family snack box on subscription, or a one-time order,
planned on WhatsApp and the snack shop page (app/snacks/).

A funnel of its own, beside Party Orders, in the same business's database.

    SnackSubscription  who it is, where they are in the journey (the drop-off
                       funnel's stage), the plan (every 15 days or monthly,
                       or a one-time order), the saved snack box, where and
                       when to deliver, and how the plan stands (active,
                       paused, cancelled)
    SnackCycle         one billing cycle: the box for those deliveries, its
                       dates, the bill and its payment. The customer reviews
                       and confirms each cycle before paying for it
    SnackDelivery      one delivery of a paid cycle (SNS-O-2043): its date,
                       time slot, kitchen and status (confirmed, being
                       prepared, out for delivery, delivered)
    SnackEvent         everything that happened, in order: what they said,
                       what the bot sent, each stage, the team's actions
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (Boolean, Date, DateTime, Float, ForeignKey, Integer, Numeric, String,
                        Text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey

ZERO = Decimal("0.00")


class SnackSubscription(Base, UUIDPrimaryKey, Timestamps):
    __tablename__ = "snack_subscriptions"

    # SNS-10025: the id the customer and the team see. `seq` is its number.
    seq: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    number: Mapped[str] = mapped_column(String(24), unique=True, index=True, nullable=False)
    # The snack shop page's link (/snacks/<token>): random, names nobody.
    token: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)

    whatsapp_number: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    customer_name: Mapped[str | None] = mapped_column(String(120))
    profile_name: Mapped[str | None] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(60), default="WhatsApp", nullable=False)
    # What they tapped first (CRM "Entry Source"): subscription, one_time,
    # support, gift, keyword.
    entry_source: Mapped[str | None] = mapped_column(String(30))
    ctwa_clid: Mapped[str | None] = mapped_column(String(500))

    # "subscription" or "one_time" (CRM "Order Type"); None until chosen.
    kind: Mapped[str | None] = mapped_column(String(12))
    # The drop-off funnel's stage (app/snacks/content.py STAGES) and what the
    # bot waits for on WhatsApp (STEPS).
    stage: Mapped[str] = mapped_column(String(30), default="SNS_START", nullable=False,
                                       index=True)
    step: Mapped[str] = mapped_column(String(30), default="idle", nullable=False)
    stage_times: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # lead (signing up), active, paused, cancelled, completed (a one-time
    # order delivered), closed (a lead that ended without paying).
    status: Mapped[str] = mapped_column(String(16), default="lead", nullable=False, index=True)

    # --- The plan ---------------------------------------------------------------
    # "fortnightly" (every 15 days: 2 deliveries a month) or "monthly" (3-4).
    plan: Mapped[str | None] = mapped_column(String(16))
    deliveries_per_cycle: Mapped[int | None] = mapped_column(Integer)
    # "saved" (Save a Snack Box), "choose" (Choose Snacks Every Cycle) or
    # "saved_edit" (Saved Box - Edit When Needed, the recommended one).
    box_mode: Mapped[str | None] = mapped_column(String(12))
    # "link" (a payment link each cycle) or "auto" (automatic, where it is set up).
    billing: Mapped[str] = mapped_column(String(8), default="link", nullable=False)

    # The saved snack box: [{product_id, pack, name, pack_label, quantity, unit_price}].
    items: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    # CRM "Category Interest" / "Product Viewed": {"categories": [...], "viewed": [...]}.
    interests: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)

    # --- Where -----------------------------------------------------------------
    postal_code: Mapped[str | None] = mapped_column(String(12))
    city: Mapped[str | None] = mapped_column(String(80))
    state: Mapped[str | None] = mapped_column(String(80))
    address: Mapped[str | None] = mapped_column(String(400))
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    serviceable: Mapped[bool | None] = mapped_column(Boolean)
    outlet_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("outlets.id", ondelete="SET NULL"), index=True)
    outlet_name: Mapped[str | None] = mapped_column(String(120))

    # --- When ------------------------------------------------------------------
    # The weeks of the month it comes in ([1, 3]: the 1st and 3rd week), on
    # `weekday` (0 Monday ... 6 Sunday), in `time_slot`.
    weeks: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    weekday: Mapped[int | None] = mapped_column(Integer)
    time_slot: Mapped[str | None] = mapped_column(String(40))
    # A one-time order's day.
    deliver_on: Mapped[date | None] = mapped_column(Date)
    first_delivery_on: Mapped[date | None] = mapped_column(Date)
    next_delivery_on: Mapped[date | None] = mapped_column(Date, index=True)
    next_review_on: Mapped[date | None] = mapped_column(Date, index=True)

    # --- Money (one cycle, as the plan stands) ---------------------------------------
    box_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    cycle_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="INR", nullable=False)
    promo_code: Mapped[str | None] = mapped_column(String(32))
    use_points: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # --- Consent and the plan's state ------------------------------------------------
    # Offers and festival campaigns go only to customers who said yes.
    consent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(String(200))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    closed_reason: Mapped[str | None] = mapped_column(String(120))

    # --- The team ------------------------------------------------------------------
    needs_team: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    team_reason: Mapped[str | None] = mapped_column(String(300))
    team_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The chat is with a person: the bot says nothing until handed back.
    with_team: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                              index=True)

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    @property
    def quantity(self) -> int:
        return sum(int(i.get("quantity") or 0) for i in self.items or [])


class SnackCycle(Base, UUIDPrimaryKey, Timestamps):
    __tablename__ = "snack_cycles"

    subscription_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("snack_subscriptions.id", ondelete="CASCADE"), index=True, nullable=False)
    # 1, 2, 3...: the subscription's cycles in order (a one-time order has 1).
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    # draft (being planned), review (reminder sent: waiting for them to
    # confirm), confirmed (waiting for payment), paid, skipped (not paid in
    # time), cancelled.
    status: Mapped[str] = mapped_column(String(12), default="draft", nullable=False, index=True)
    starts_on: Mapped[date | None] = mapped_column(Date, index=True)
    ends_on: Mapped[date | None] = mapped_column(Date)
    review_on: Mapped[date | None] = mapped_column(Date, index=True)
    cutoff_on: Mapped[date | None] = mapped_column(Date, index=True)
    # Every delivery day of the cycle, ISO dates, and its time slot.
    dates: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    time_slot: Mapped[str | None] = mapped_column(String(40))
    items: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)

    box_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    plan_discount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    discount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    promo_code: Mapped[str | None] = mapped_column(String(32), index=True)
    promo_title: Mapped[str | None] = mapped_column(String(120))
    points_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    points_value: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    delivery_fee: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="INR", nullable=False)

    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pay_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    payment_status: Mapped[str] = mapped_column(String(20), default="not_started",
                                                nullable=False, index=True)
    payment_link_id: Mapped[str | None] = mapped_column(String(120), index=True)
    checkout_url: Mapped[str | None] = mapped_column(Text)
    payment_link_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_id: Mapped[str | None] = mapped_column(String(120))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    amount_paid: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    test_payment: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    @property
    def is_paid(self) -> bool:
        return self.paid_at is not None


class SnackDelivery(Base, UUIDPrimaryKey, Timestamps):
    __tablename__ = "snack_deliveries"

    subscription_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("snack_subscriptions.id", ondelete="CASCADE"), index=True, nullable=False)
    cycle_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("snack_cycles.id", ondelete="CASCADE"), index=True, nullable=False)
    # SNS-O-2043: the order id on WhatsApp and the kitchen's list.
    seq: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    number: Mapped[str] = mapped_column(String(24), unique=True, index=True, nullable=False)
    deliver_on: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    time_slot: Mapped[str | None] = mapped_column(String(40))
    # confirmed, preparing, out, delivered, cancelled; when each was reached.
    status: Mapped[str] = mapped_column(String(12), default="confirmed", nullable=False,
                                        index=True)
    status_times: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    outlet_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("outlets.id", ondelete="SET NULL"), index=True)
    outlet_name: Mapped[str | None] = mapped_column(String(120))
    items: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    address: Mapped[str | None] = mapped_column(String(400))
    # What the customer paid for this delivery, and what the kitchen is owed
    # (the packs' PPP), for Payouts.
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    kitchen_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    test: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class SnackEvent(Base, UUIDPrimaryKey):
    __tablename__ = "snack_events"

    subscription_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("snack_subscriptions.id", ondelete="CASCADE"), index=True, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    # stage, said, sent, send_failed, not_sent, page, payment, team, change,
    # delivery, loyalty, closed...
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    stage: Mapped[str | None] = mapped_column(String(30))
    detail: Mapped[str] = mapped_column(String(800), default="", nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
