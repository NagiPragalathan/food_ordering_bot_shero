"""A WhatsApp number that said STOP (services/opt_out.py).

While a row exists, nothing is sent to that number from any flow of any
business on this server: the bot, nudges, Party Orders, SFT, order updates,
payment links, reminders. Only START (the customer's own word) removes it.

Kept in every business's database, so each one's data stands on its own;
`phone_key` is the number's last 10 digits, the part every flow agrees on.
"""

from __future__ import annotations

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class WhatsappOptOut(Base, UUIDPrimaryKey, Timestamps):
    __tablename__ = "whatsapp_opt_outs"

    phone_key: Mapped[str] = mapped_column(String(10), unique=True, index=True, nullable=False)
    whatsapp_number: Mapped[str] = mapped_column(String(20), nullable=False)
    # What they wrote ("stop", "Stop promotions"...) and on which number.
    word: Mapped[str] = mapped_column(String(40), default="", nullable=False)
    channel_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
