"""A conversion event for Meta (services/capi.py): written with what it
describes, sent by the job."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class CapiEvent(Base, UUIDPrimaryKey, Timestamps):
    __tablename__ = "capi_events"

    # LeadSubmitted, OrderCreated, InitiateCheckout or Purchase.
    name: Mapped[str] = mapped_column(String(40), nullable=False)
    # One per thing that happened (purchase:<order number>): never sent twice.
    event_id: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    # Meta's Click-to-WhatsApp click id: the only identity that is sent.
    ctwa_clid: Mapped[str] = mapped_column(String(500), nullable=False)
    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    value: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str | None] = mapped_column(String(3))
    order_id: Mapped[str | None] = mapped_column(String(60))
    content: Mapped[str | None] = mapped_column(String(120))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    tries: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Meta refused it MAX_TRIES times, or it grew older than Meta takes.
    gave_up: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error: Mapped[str | None] = mapped_column(String(300))
