"""The status webhook: one signed call per order event, to the address set on
the Settings page (services/ops_webhooks.py)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey

HOOK_PENDING, HOOK_SENT, HOOK_FAILED = "pending", "sent", "failed"


class OpsWebhook(Base, UUIDPrimaryKey, Timestamps):
    """One event for the other system: an order's stage changed, it was
    refunded, it moved kitchen. Written in the same transaction as the change,
    then sent by the `ops_webhooks` job, in order for each order."""

    __tablename__ = "ops_webhooks"

    # order.stage_changed | order.refunded | order.kitchen_changed | ping, or a
    # customer event for SMO India's CRM (customer.created, nudge.sent...).
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    # The order's number, or cus_<customer id> for a customer event.
    order_number: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    # What happened, as it was then: {"stage", "previous_stage", ...}. The
    # order itself is added as it is when the call is made.
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                index=True)
    status: Mapped[str] = mapped_column(String(12), default=HOOK_PENDING, nullable=False,
                                        index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    http_status: Mapped[int | None] = mapped_column(Integer)
    # The other side's answer, or why it could not be sent.
    result: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
