"""The Nudges report: what was sent for each stage in a date range, what
WhatsApp did with it, what customers answered, and who ordered afterwards.

One row per stage a customer was in when a message went. A stage's own
message (the targeting rule) and the follow-ups sent to customers who went
quiet in that stage (No response / Later / No) are counted apart. The
party-order invitation has a row of its own ("Party order"): the invitation
as its first message, the reminder as its follow-up. So has each repeat-order
message ("After 1st order", "After 2nd order").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Customer, NudgeSend, Order, PaymentStatus
from app.services.nudges.config import REPEAT_STAGES, STAGES

STAGE_KIND = "stage"
# A row's first message: the stage's own, the party invitation (nudges/party.INVITE)
# and each repeat-order message (nudges/reorder.KINDS).
FIRST_KINDS = (STAGE_KIND, "party", *REPEAT_STAGES)
DELIVERED = ("delivered", "read")
COLUMNS = ("Stage", "Stage message sent", "Follow-ups sent", "Not sent (failed)", "Delivered",
           "Read", "Replied", "Replies", "Customers messaged", "Ordered after", "Ordered %")


@dataclass
class Row:
    stage: str
    stage_sent: int = 0
    followups_sent: int = 0
    failed: int = 0
    delivered: int = 0
    read: int = 0
    replied: int = 0
    replies: dict[str, int] = field(default_factory=dict)
    customers: int = 0
    ordered: int = 0

    @property
    def sent(self) -> int:
        return self.stage_sent + self.followups_sent

    @property
    def ordered_percent(self) -> int | None:
        return round(100 * self.ordered / self.customers) if self.customers else None

    @property
    def replies_text(self) -> str:
        return " · ".join(f"{label} {count}" for label, count in
                          sorted(self.replies.items(), key=lambda item: -item[1]))

    def cells(self) -> list:
        percent = self.ordered_percent
        return [self.stage, self.stage_sent, self.followups_sent, self.failed, self.delivered,
                self.read, self.replied, self.replies_text, self.customers, self.ordered,
                "" if percent is None else f"{percent}%"]


# What the dates read (?by=): when sent, or when the customer first messaged
# (owner, 16 Dec 2026: every dated page offers Lead came in).
BASES = {"sent": "Sent", "lead": "Lead came in"}


def _between(start: datetime | None, end: datetime | None, by: str = "sent") -> list:
    column = (select(Customer.created_at).where(Customer.id == NudgeSend.customer_id)
              .correlate(NudgeSend).scalar_subquery() if by == "lead" else NudgeSend.sent_at)
    where = []
    if start is not None:
        where.append(column >= start)
    if end is not None:
        where.append(column < end)
    return where


async def build(session: AsyncSession, start: datetime | None = None,
                end: datetime | None = None, by: str = "sent") -> list[Row]:
    """Every stage in the journey's order (then any older stage name that
    still has messages), for sends from `start` up to `end` (UTC)."""
    between = _between(start, end, by)
    rows: dict[str, Row] = {stage: Row(stage) for stage in STAGES}

    def row(stage: str | None) -> Row:
        return rows.setdefault(stage or "Unknown stage", Row(stage or "Unknown stage"))

    counted = await session.execute(
        select(NudgeSend.stage, NudgeSend.kind, NudgeSend.status, NudgeSend.delivery_status,
               func.count()).where(*between)
        .group_by(NudgeSend.stage, NudgeSend.kind, NudgeSend.status, NudgeSend.delivery_status))
    for stage, kind, status, delivery, count in counted:
        found = row(stage)
        if status != "sent" or delivery == "failed":
            found.failed += count
            continue
        if kind in FIRST_KINDS:
            found.stage_sent += count
        else:
            found.followups_sent += count
        if delivery in DELIVERED:
            found.delivered += count
        if delivery == "read":
            found.read += count

    answered = await session.execute(
        select(NudgeSend.stage, NudgeSend.reply, func.count())
        .where(NudgeSend.reply.is_not(None), *between)
        .group_by(NudgeSend.stage, NudgeSend.reply))
    for stage, reply, count in answered:
        found = row(stage)
        found.replied += count
        found.replies[reply] = found.replies.get(reply, 0) + count

    reached = [NudgeSend.status == "sent", *between]
    people = await session.execute(
        select(NudgeSend.stage, func.count(func.distinct(NudgeSend.customer_id)))
        .where(*reached).group_by(NudgeSend.stage))
    for stage, count in people:
        row(stage).customers = count

    # Paid an order after a message of this stage reached them.
    paid_after = (select(Order.id).where(Order.customer_id == NudgeSend.customer_id,
                                         Order.payment_status == PaymentStatus.PAID,
                                         Order.paid_at > NudgeSend.sent_at)).exists()
    buyers = await session.execute(
        select(NudgeSend.stage, func.count(func.distinct(NudgeSend.customer_id)))
        .where(*reached, paid_after).group_by(NudgeSend.stage))
    for stage, count in buyers:
        row(stage).ordered = count
    return list(rows.values())


def total(rows: list[Row]) -> Row:
    """The bottom line. A customer messaged in two stages counts in both, so
    Customers and Ordered are left out of it."""
    out = Row("All stages")
    for found in rows:
        out.stage_sent += found.stage_sent
        out.followups_sent += found.followups_sent
        out.failed += found.failed
        out.delivered += found.delivered
        out.read += found.read
        out.replied += found.replied
        for label, count in found.replies.items():
            out.replies[label] = out.replies.get(label, 0) + count
    return out
