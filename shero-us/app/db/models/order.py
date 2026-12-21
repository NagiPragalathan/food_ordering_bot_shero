"""Orders.

Money is stored as Numeric(10, 2), never float: the totals here are what the
customer is charged in Stripe and what is reported into Zoho, so binary
rounding error is not acceptable.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, Numeric, String, Text, false
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey
from app.db.models.enums import OrderStage, PaymentStatus

ZERO = Decimal("0.00")


class Order(Base, UUIDPrimaryKey, Timestamps):
    __tablename__ = "orders"

    # Short human-readable id shown in WhatsApp templates and Stripe metadata.
    order_number: Mapped[str] = mapped_column(
        String(24), unique=True, index=True, nullable=False
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    outlet_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("outlets.id", ondelete="SET NULL"), index=True
    )
    slot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("delivery_slots.id", ondelete="SET NULL")
    )

    # Cart snapshot: [{retailer_id, name, quantity, unit_price, line_total}].
    # Snapshotted rather than referenced so a later catalogue price change
    # cannot alter an order the customer already paid for.
    items: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)

    dish_total: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=ZERO, nullable=False)
    delivery_fee: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=ZERO, nullable=False)
    # Uber's "extra taxes/fees" line, kept separate from our own sales tax.
    extra_fees: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=ZERO, nullable=False)
    tax: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=ZERO, nullable=False)
    # Taken off by a coupon (services/promotions.py). The code and title are
    # copied so the bill still reads right if the promotion is edited later.
    discount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=ZERO, nullable=False)
    promotion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("promotions.id", ondelete="SET NULL"), index=True)
    promo_code: Mapped[str | None] = mapped_column(String(32))
    promo_title: Mapped[str | None] = mapped_column(String(120))
    loyalty_discount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=ZERO, nullable=False)
    loyalty_points: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    loyalty_earned: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    loyalty_state: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    loyalty_policy: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # discount includes the coupon plus loyalty; loyalty_discount is its breakdown.
    # dish_total + delivery_fee + extra_fees + tax - discount.
    total: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=ZERO, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="USD", nullable=False)

    # Delivery address snapshot (spec step 12).
    delivery_address: Mapped[str | None] = mapped_column(String(255))
    apartment_unit: Mapped[str | None] = mapped_column(String(120))
    delivery_instructions: Mapped[str | None] = mapped_column(String(500))
    contact_number: Mapped[str | None] = mapped_column(String(32))
    postal_code: Mapped[str | None] = mapped_column(String(20))
    delivery_latitude: Mapped[float | None] = mapped_column(Numeric(9, 6))
    delivery_longitude: Mapped[float | None] = mapped_column(Numeric(9, 6))
    distance_km: Mapped[float | None] = mapped_column(Numeric(6, 2))

    # Slot window copied onto the order so templates and Zoho do not need a join.
    slot_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    slot_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    slot_label: Mapped[str | None] = mapped_column(String(80))

    # --- Payment -------------------------------------------------------------
    payment_status: Mapped[str] = mapped_column(
        String(20), default=PaymentStatus.NOT_STARTED, nullable=False, index=True
    )
    # Named for Stripe, used by either payment service (payment_gateway.py):
    # the checkout link - a Stripe session (cs_...) or a Razorpay link (plink_...).
    stripe_session_id: Mapped[str | None] = mapped_column(String(255), index=True)
    # The payment taken - a Stripe payment intent (pi_...) or Razorpay payment (pay_...).
    stripe_payment_intent_id: Mapped[str | None] = mapped_column(String(255), index=True)
    # The refund - a Stripe refund (re_...) or Razorpay refund (rfnd_...).
    stripe_refund_id: Mapped[str | None] = mapped_column(String(255))
    checkout_url: Mapped[str | None] = mapped_column(Text)
    payment_link_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refund_amount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    # Why it was refunded (the latest reason) and when, and every refund made
    # through the Ops API: [{"amount", "reason", "at", "refund_id"}]. A refund
    # after delivery keeps the order Delivered (api/routes/ops.py).
    refund_reason: Mapped[str | None] = mapped_column(String(300))
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refunds: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    # The admin's edits (services/order_edit.py): [{"at", "by", "what"}], and
    # the extra payments asked for when dishes were added to a paid order:
    # [{"n", "amount", "session_id", "url", "status", "at", "paid_at"}].
    edits: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    top_ups: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    cancel_reason: Mapped[str | None] = mapped_column(String(300))
    # The team's own test order paid with a real card: left out of every
    # figure like a test-page payment, but refunds still go through Stripe.
    marked_test: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                              nullable=False)

    # --- Fulfilment ----------------------------------------------------------
    stage: Mapped[str] = mapped_column(
        String(32), default=OrderStage.PENDING_PAYMENT, nullable=False, index=True
    )
    stage_timestamps: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How the customer paid ("upi:qr", "upi:intent", "card", "apple_pay"...),
    # saved when the payment is confirmed (services/payment_methods.py).
    payment_method: Mapped[str | None] = mapped_column(String(40))
    sent_to_kitchen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    out_for_delivery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The kitchen's own steps, from the Ops API (/accepted, /preparing). They
    # are times only: the stage stays Sent to Kitchen.
    kitchen_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    preparing_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- External references -------------------------------------------------
    zoho_order_id: Mapped[str | None] = mapped_column(String(40), index=True)
    # The same order as a Zoho Sales Order, with its product grid.
    zoho_sales_order_id: Mapped[str | None] = mapped_column(String(40))
    # Zoho Order Item record per cart line: {retailer_id: zoho id}. Lets a
    # re-push update the lines instead of filing them twice.
    zoho_item_ids: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # On a Zoho plan without the Orders module (the Free edition), the order
    # is a note on the customer's Lead/Contact instead: "Contacts/<id>/<note
    # id>", so it is noted once and its status changes go on the same record.
    zoho_note: Mapped[str | None] = mapped_column(String(80))
    uber_quote_id: Mapped[str | None] = mapped_column(String(128))
    # The courier, booked UBER_DISPATCH_HOURS_BEFORE the slot (services/dispatch.py).
    # When the order joins the Uber queue's send list: set at payment to
    # UBER_DISPATCH_HOURS_BEFORE before the slot starts.
    uber_dispatch_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The assigned kitchen is notified after payment; failures remain queued.
    # (services/kitchen_alerts.py): when that is due, and when it was sent.
    kitchen_notify_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    kitchen_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    uber_delivery_id: Mapped[str | None] = mapped_column(String(128))
    uber_delivery_status: Mapped[str | None] = mapped_column(String(40))
    uber_tracking_url: Mapped[str | None] = mapped_column(Text)
    uber_dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    uber_dispatch_error: Mapped[str | None] = mapped_column(String(500))
    # Uber refused the booking for good (the address is beyond its radius, a
    # field it rejects): the job stops retrying, the Uber queue shows Needs
    # attention, and Send to Uber now can still try by hand.
    uber_retry_stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What Uber charged for the booked delivery, beside delivery_fee: what the
    # customer was charged from the quote at checkout.
    uber_fee: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    uber_quote_raw: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # Own delivery: when staff pressed Mark ready (the food is prepared), and
    # the rider booked then on Shiprocket - its ids, courier, tracking number
    # and link, status, any error (services/shiprocket_booking.py).
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    courier: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # Shero POS (SMO India, app/pos/): the store the order was sent to (set when
    # it is queued), the POS's own id for it, and the last kitchen status.
    pos_store_code: Mapped[str | None] = mapped_column(String(60))
    pos_order_id: Mapped[str | None] = mapped_column(String(40))
    pos_status: Mapped[str | None] = mapped_column(String(40))
    pos_status_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- Feedback (spec step 19) ---------------------------------------------
    feedback_rating: Mapped[str | None] = mapped_column(String(20))
    feedback_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    feedback_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What the customer typed after the rating, if anything (handlers/feedback.py).
    feedback_comment: Mapped[str | None] = mapped_column(String(1000))

    item_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # --- Kitchen partner's share (services/payouts.py) -------------------------
    # The split rule in force when the order was paid and each dish's share,
    # so a later rule change cannot alter it; plus any hand-set amount and,
    # once paid out, the amount the kitchen was paid.
    payout_split: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    payout_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("partner_payouts.id", ondelete="SET NULL"), index=True)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Order {self.order_number} {self.stage} {self.payment_status}>"

    @property
    def is_paid(self) -> bool:
        return self.payment_status == PaymentStatus.PAID

    @property
    def amount_minor_units(self) -> int:
        """Total in the smallest currency unit, as Stripe expects."""
        return int((self.total * 100).to_integral_value())
