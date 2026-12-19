"""Party Orders: an event's food, planned on WhatsApp and the party page (app/party/).

A separate funnel from everyday ordering, in the same business's database.
One row per enquiry: a customer planning two events has two.

    PartyOrder  who it is, the event (type, date, guests, serving time), where,
                the dishes and quantities, whether it is a standard order or
                one for an executive (bulk / custom), the quote, the payment,
                and where it is in the journey (stage, the CRM tags)
    PartyEvent  everything that happened to it, in order: what they said,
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


class PartyOrder(Base, UUIDPrimaryKey, Timestamps):
    __tablename__ = "party_orders"

    # The Party Order ID the customer and the team see: PO-261130-K4T9P.
    number: Mapped[str] = mapped_column(String(24), unique=True, index=True, nullable=False)
    # The party page's link (/party/<token>): random, names nobody.
    token: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)

    whatsapp_number: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    customer_name: Mapped[str | None] = mapped_column(String(120))
    profile_name: Mapped[str | None] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(60), default="WhatsApp", nullable=False)
    # Meta's click id from the ad that brought them (services/capi.py).
    ctwa_clid: Mapped[str | None] = mapped_column(String(500))

    # Where it is in the journey (app/party/content.py STAGES: the PO_ tags)
    # and what the bot is waiting for on WhatsApp (STEPS).
    stage: Mapped[str] = mapped_column(String(40), default="PO_NEW_LEAD", nullable=False,
                                       index=True)
    step: Mapped[str] = mapped_column(String(30), default="idle", nullable=False)
    # When each stage was first reached: {"PO_CART_CREATED": iso, ...}.
    stage_times: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # The customer's last answer (RESP_YES / RESP_NO / RESP_LATER /
    # RESP_NO_RESPONSE) and why they are being followed up (RT_...).
    response_tag: Mapped[str | None] = mapped_column(String(24))
    retarget_tag: Mapped[str | None] = mapped_column(String(32))
    # Closed without an order: declined, lost, cancelled. Null while open.
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    closed_reason: Mapped[str | None] = mapped_column(String(120))

    # --- The event -------------------------------------------------------------
    event_type: Mapped[str | None] = mapped_column(String(60))
    event_date: Mapped[date | None] = mapped_column(Date, index=True)
    guest_count: Mapped[int | None] = mapped_column(Integer)
    serving_time: Mapped[str | None] = mapped_column(String(20))
    # Each session of the event (party page, app/party/sessions.py):
    # [{"meal": "Lunch", "date": "2026-12-25", "time": "12:30", "guests": 40}].
    # event_date / serving_time are the earliest session's, guest_count the
    # most guests at one. None on orders from before sessions.
    meal_sessions: Mapped[list | None] = mapped_column(JSONB)
    # "veg", "nonveg" or "both" (party/menu.py FOOD_CHOICES): which dishes
    # the page lists, and the cart may hold.
    food_preference: Mapped[str | None] = mapped_column(String(10))
    # The cuisines chosen before the menu (["South Indian", "North Indian"]):
    # the menu lists only their dishes. None or []: every cuisine.
    cuisines: Mapped[list | None] = mapped_column(JSONB)

    # --- Where ----------------------------------------------------------------
    postal_code: Mapped[str | None] = mapped_column(String(12))
    address: Mapped[str | None] = mapped_column(String(400))
    # Where the customer put the pin on the party page's map, kept only when
    # it marks the address they gave (services/delivery_address.py): the
    # exact door for whoever delivers.
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    # None until checked; False sends the order to an executive.
    serviceable: Mapped[bool | None] = mapped_column(Boolean)
    outlet_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("outlets.id", ondelete="SET NULL"))
    outlet_name: Mapped[str | None] = mapped_column(String(120))

    # --- The dishes -------------------------------------------------------------
    # [{retailer_id, name, quantity, unit_price}], priced from the menu.
    items: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    special_instructions: Mapped[str | None] = mapped_column(Text)
    customisation: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # The custom menu they asked for (customisation ticked):
    # {"items": [{"name": "Masala Dosa", "quantity": 50}], "note": "less spicy"}.
    custom_request: Mapped[dict | None] = mapped_column(JSONB)

    # "standard" (pays at once) or "bulk" (an executive reviews and quotes),
    # and why: ["120 guests (limit 100)", ...].
    order_type: Mapped[str | None] = mapped_column(String(12))
    bulk_reasons: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- Money ----------------------------------------------------------------
    dish_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    delivery_fee: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    tax: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    # A coupon from the business's Offers page (app/party/coupons.py).
    # promo_code is the code the customer applied; promotion_id and the title
    # are kept once it took something off, so the bill reads right if the
    # offer is edited later, and the order counts as one use of the code.
    discount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    promotion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("promotions.id", ondelete="SET NULL"), index=True)
    promo_code: Mapped[str | None] = mapped_column(String(32))
    promo_title: Mapped[str | None] = mapped_column(String(120))
    # dish_total + delivery_fee + tax - discount.
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=ZERO, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="INR", nullable=False)
    # An executive's quote replaces the menu's sum.
    quoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quoted_by: Mapped[str | None] = mapped_column(String(120))
    quote_note: Mapped[str | None] = mapped_column(String(600))

    # --- Payment --------------------------------------------------------------
    payment_status: Mapped[str] = mapped_column(String(20), default="not_started",
                                                nullable=False, index=True)
    payment_link_id: Mapped[str | None] = mapped_column(String(120), index=True)
    checkout_url: Mapped[str | None] = mapped_column(Text)
    payment_link_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_id: Mapped[str | None] = mapped_column(String(120))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    amount_paid: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    test_payment: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # --- The team ---------------------------------------------------------------
    needs_executive: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False,
                                                  index=True)
    executive_reason: Mapped[str | None] = mapped_column(String(300))
    executive_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    executive_name: Mapped[str | None] = mapped_column(String(120))
    # The chat is with a person: the bot says nothing until handed back.
    with_team: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # --- Follow-ups (app/party/nudges.py) ----------------------------------------
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Their last move (a message, a tap, a step on the page): nudges are timed from it.
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                              index=True)
    # How many nudges this stage has had: {"PO_CART_CREATED": 2}.
    nudges_sent: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    nudged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # "Later": when to write to them again.
    followup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # --- Fulfilment and after -----------------------------------------------------
    # allocated / preparing / packed / dispatched / delivered (content.FULFILMENT).
    fulfilment: Mapped[str | None] = mapped_column(String(20))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    feedback_rating: Mapped[str | None] = mapped_column(String(20))
    feedback_text: Mapped[str | None] = mapped_column(String(600))
    # After the feedback: may we keep this order for their next event and a
    # Reorder (the owner's flow image, step 11 "with consent")? None: not asked
    # or not answered.
    save_consent: Mapped[bool | None] = mapped_column(Boolean)
    # The Shiprocket rider booked for it (app/party/delivery.py): Shiprocket's
    # ids, the courier, AWB, tracking link, status, rider, and any error.
    courier: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)

    # --- DST India's CRM (app/party/crm.py) -------------------------------------
    # The CRM lead this order is (its id, from the CRM's first answer), and
    # what was last sent: a fingerprint of the order as the CRM has it, so an
    # unchanged order is not sent again. A failed send waits next_attempt_at.
    crm_lead_id: Mapped[str | None] = mapped_column(String(64))
    crm_fingerprint: Mapped[str | None] = mapped_column(String(64))
    crm_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    crm_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    crm_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    crm_error: Mapped[str | None] = mapped_column(String(500))

    def __repr__(self) -> str:  # pragma: no cover
        return f"<PartyOrder {self.number} {self.stage}>"

    @property
    def is_open(self) -> bool:
        return self.closed_at is None

    @property
    def is_paid(self) -> bool:
        return self.paid_at is not None

    @property
    def quantity(self) -> int:
        return sum(int(line.get("quantity") or 0) for line in self.items or []
                   if isinstance(line, dict))


class PartyEvent(Base, UUIDPrimaryKey):
    __tablename__ = "party_events"

    party_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("party_orders.id", ondelete="CASCADE"), nullable=False, index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    # said / sent / stage / page / team / payment / nudge / note ...
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    stage: Mapped[str | None] = mapped_column(String(40))
    detail: Mapped[str] = mapped_column(String(800), default="", nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
