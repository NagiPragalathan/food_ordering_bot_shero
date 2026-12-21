"""A browser that asked for a business's notifications as push (services/push.py)."""

from __future__ import annotations

from sqlalchemy import Boolean, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class PushSubscription(Base, UUIDPrimaryKey, Timestamps):
    """One browser, for one bell (area) of the business whose database this is."""

    __tablename__ = "push_subscriptions"
    __table_args__ = (UniqueConstraint("endpoint", "area", name="uq_push_endpoint_area"),)

    area: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    # The browser's push service address, and the keys only it can read with.
    endpoint: Mapped[str] = mapped_column(String(1000), nullable=False)
    p256dh: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    auth: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    # The admin who switched it on (their name or email, for the page).
    added_by: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    urgent_only: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
