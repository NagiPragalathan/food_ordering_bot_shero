"""The SFT Nudges report: for the automated follow-ups, reminders and
check-ins sent in a date range, per stage (the lead's stage when the message
went) and per message: how many went, how many could not be sent or were
skipped, how many leads they reached, and how many of those leads wrote back
or paid afterwards.

"Replied after" and "Paid after" count a lead once per row: a message from
them, or their payment, at any time after the first nudge of that row they
were sent. Test chat leads are left out.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SftEvent, SftLead
from app.sft import content as c
from app.sft.leads import aware

TEST_SOURCE = "Test chat"
SENT, SKIPPED = "followup", "nudge_skip"
COLUMNS = ("Sent", "Not sent", "Skipped (off)", "Leads messaged", "Replied after",
           "Replied %", "Paid after", "Paid %")
PAYMENT_LINK_AGAIN = "Payment link again"


@dataclass
class Row:
    name: str
    sent: int = 0
    failed: int = 0
    skipped: int = 0
    # Lead -> when this row's first message reached them.
    first: dict[uuid.UUID, datetime] = field(default_factory=dict)
    replied: set[uuid.UUID] = field(default_factory=set)
    paid: set[uuid.UUID] = field(default_factory=set)

    @property
    def leads(self) -> int:
        return len(self.first)

    def _percent(self, part: set) -> int | None:
        return round(100 * len(part) / len(self.first)) if self.first else None

    @property
    def replied_percent(self) -> int | None:
        return self._percent(self.replied)

    @property
    def paid_percent(self) -> int | None:
        return self._percent(self.paid)

    def cells(self) -> list:
        def pct(value):
            return "" if value is None else f"{value}%"
        return [self.name, self.sent, self.failed, self.skipped, self.leads, len(self.replied),
                pct(self.replied_percent), len(self.paid), pct(self.paid_percent)]


@dataclass
class Report:
    stages: list[Row]
    messages: list[Row]
    total: Row


def went(data: dict | None) -> bool:
    """A follow-up event records how it went ("template", "text"...), or ""
    when it could not be sent; the payment reminder records nothing (sent)."""
    data = data or {}
    return "how" not in data or bool(data["how"])


def _message(data: dict | None) -> str:
    return (data or {}).get("template") or PAYMENT_LINK_AGAIN


async def build(session: AsyncSession, where: list) -> Report:
    """`where`: the date range's conditions on SftEvent.at."""
    events = (await session.execute(
        select(SftEvent.kind, SftEvent.stage, SftEvent.lead_id, SftEvent.at, SftEvent.data,
               SftLead.paid_at)
        .join(SftLead, SftLead.id == SftEvent.lead_id)
        .where(SftEvent.kind.in_((SENT, SKIPPED)), SftLead.source != TEST_SOURCE, *where)
        .order_by(SftEvent.at))).all()

    # Each nudged lead's latest message to us (a subquery, not a list of ids).
    nudged = (select(SftEvent.lead_id).join(SftLead, SftLead.id == SftEvent.lead_id)
              .where(SftEvent.kind == SENT, SftLead.source != TEST_SOURCE, *where))
    last_inbound = dict((await session.execute(
        select(SftEvent.lead_id, func.max(SftEvent.at))
        .where(SftEvent.kind == "inbound", SftEvent.lead_id.in_(nudged))
        .group_by(SftEvent.lead_id))).all())

    stages: dict[str, Row] = {key: Row(name) for key, name in c.STAGES.items()}
    messages: dict[str, Row] = {}
    total = Row("All stages")
    for kind, stage, lead_id, at, data, paid_at in events:
        stage_row = stages.setdefault(stage or "", Row(c.STAGES.get(stage or "", stage
                                                                     or "Unknown stage")))
        if kind == SKIPPED:
            stage_row.skipped += 1
            total.skipped += 1
            continue
        name = _message(data)
        rows = (stage_row, messages.setdefault(name, Row(name)), total)
        if not went(data):
            for row in rows:
                row.failed += 1
            continue
        at = aware(at)
        replied_at, paid = aware(last_inbound.get(lead_id)), aware(paid_at)
        for row in rows:
            row.sent += 1
            first = row.first.setdefault(lead_id, at)
            if replied_at is not None and replied_at > first:
                row.replied.add(lead_id)
            if paid is not None and paid > first:
                row.paid.add(lead_id)
    used = [row for row in stages.values() if row.sent or row.failed or row.skipped]
    return Report(stages=used, total=total,
                  messages=sorted(messages.values(), key=lambda row: -row.sent))
