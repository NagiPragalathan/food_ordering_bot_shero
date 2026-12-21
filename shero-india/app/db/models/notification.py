"""A notification for the team: the dashboard's bell (services/notify.py)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class Notification(Base, UUIDPrimaryKey, Timestamps):
    """One thing the team should know, in one business's bell. The same thing
    happening again while it is unread adds to `count` instead of a new row."""

    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_area_read", "area", "read_at"),
                      Index("ix_notifications_area_last", "area", "last_at"))

    # smo, sft or party (core/alerts.py): whose bell.
    area: Mapped[str] = mapped_column(String(10), nullable=False)
    # money, delivery, people or system.
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    level: Mapped[str] = mapped_column(String(8), default="info", nullable=False)
    # The log event it came from, and what it is about (event:order or lead).
    event: Mapped[str] = mapped_column(String(60), nullable=False)
    ref: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    detail: Mapped[str] = mapped_column(String(600), default="", nullable=False)
    # The admin page to open, without the business's prefix (/admin/orders?q=...).
    link: Mapped[str | None] = mapped_column(String(300))
    count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    read_by: Mapped[str | None] = mapped_column(String(120))
