"""What the Shero POS has told us about SMO India's stores, and what we send it
(app/pos/).

The POS is SMO India's kitchen system. It calls us (channel `shero-smo`) to
push a store's menu, switch dishes in or out of stock, open or close a store,
set its hours, and report what the kitchen did with an order. Those calls are
always checked and recorded here. They run live ordering only while the
Settings page's Shero POS switch is on (app/pos/live.py); then paid orders and
their later steps go to the POS too, through PosOutbox (app/pos/outbound.py).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (Boolean, DateTime, ForeignKey, Integer, Numeric, String,
                        UniqueConstraint)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class PosStore(Base, UUIDPrimaryKey, Timestamps):
    """One of our kitchens, as the POS sees it: its store code and state."""

    __tablename__ = "pos_stores"

    outlet_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("outlets.id", ondelete="CASCADE"), unique=True, nullable=False)
    # The store code exactly as the POS sends it (restId).
    store_code: Mapped[str] = mapped_column(String(60), nullable=False)
    # Unknown until the POS says (store toggle).
    ordering_enabled: Mapped[bool | None] = mapped_column(Boolean)
    # Our own shape, {"mon": [["11:00", "15:00"], ...], ...}; None until sent.
    operating_hours: Mapped[dict | None] = mapped_column(JSONB)
    min_prep_minutes: Mapped[int | None] = mapped_column(Integer)
    cuisine: Mapped[str | None] = mapped_column(String(60))
    # The last menu push: its sections and its taxes and charges, as sent.
    categories: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    bill_components: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    menu_pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hours_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PosStoreItem(Base, UUIDPrimaryKey, Timestamps):
    """One dish on one store's menu, as the last menu push and toggles left it."""

    __tablename__ = "pos_store_items"
    __table_args__ = (UniqueConstraint("store_id", "code_key", name="uq_pos_store_items_code"),)

    store_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pos_stores.id", ondelete="CASCADE"), nullable=False, index=True)
    # The item code exactly as pushed (sent back in orders), and lowercased to
    # match: our dish codes are lowercase (itm0005862).
    code: Mapped[str] = mapped_column(String(120), nullable=False)
    code_key: Mapped[str] = mapped_column(String(120), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    in_stock: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    food_type: Mapped[str | None] = mapped_column(String(10))
    category_id: Mapped[str | None] = mapped_column(String(60))
    tax_ids: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    charge_ids: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    # Version 1 does not sell add-ons, or items not for delivery.
    offered: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    not_offered_reason: Mapped[str | None] = mapped_column(String(80))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # As pushed; used for a dish we did not have and add to our menu.
    description: Mapped[str | None] = mapped_column(String(500))
    image_url: Mapped[str | None] = mapped_column(String(500))
    # Our own dish with the same code, when there is one.
    menu_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("menu_items.id", ondelete="SET NULL"), index=True)


class PosCall(Base, UUIDPrimaryKey):
    """Every call the POS made to us, with what we answered: the sync log."""

    __tablename__ = "pos_calls"

    # To the microsecond (created_at defaults are to the second on SQLite):
    # an order's statuses are read back in this order.
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    endpoint: Mapped[str] = mapped_column(String(30), nullable=False)
    store_code: Mapped[str | None] = mapped_column(String(60))
    order_number: Mapped[str | None] = mapped_column(String(40), index=True)
    # The order status sent (order-status calls only).
    status: Mapped[str | None] = mapped_column(String(40))
    http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    message: Mapped[str] = mapped_column(String(300), nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


OUT_PENDING, OUT_SENT, OUT_FAILED = "pending", "sent", "failed"


class PosOutbox(Base, UUIDPrimaryKey, Timestamps):
    """One call we make to the POS: an order, a status of ours, a rider step.

    Written in the same transaction as the change it reports, then sent by the
    `pos_outbox` job, in order for each order, until the POS takes it."""

    __tablename__ = "pos_outbox"

    # order | order-status | rider-status: the path after {pos}/api/external/shero-smo/.
    endpoint: Mapped[str] = mapped_column(String(20), nullable=False)
    order_number: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    # What it says, for the page: "order", "CANCELLED", "OUT_FOR_DELIVERY"...
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    # To the microsecond: an order's calls go in this order.
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(12), default=OUT_PENDING, nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    http_status: Mapped[int | None] = mapped_column(Integer)
    # The POS's message, or why it could not be sent.
    result: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
