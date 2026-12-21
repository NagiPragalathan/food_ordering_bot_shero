"""A customer's paid orders over time: how many, when, how far apart.

One calculation for every place that shows repeat customers (the Customers
CSV, the Download report's "Repeat customers" sheet, the connector's
customer tools), so they always agree with each other and with the
Dashboard's "Repeat customers" tile:

- A paid order is a real one (metrics.real_paid: paid, not on the test
  payment page, not marked test), counted on the day it was paid.
- Reorders = paid orders - 1 (the first order is not a reorder).
- A repeat customer has 2 or more paid orders in all.
- Days between orders: calendar days from one paid order to the next, in
  the business's own timezone (report_timezone: US Pacific, India IST), so
  20 Nov -> 24 Nov is 4 whatever the hour (owner, 16 Dec 2026).

Owner, 16 Dec 2026: "people unable to see the reorder dates and details".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Order
from app.services import metrics


@dataclass
class PaidOrder:
    number: str
    paid_at: datetime
    kept: Decimal          # total minus any part refund, as revenue counts it
    stage: str


@dataclass
class History:
    orders: list[PaidOrder] = field(default_factory=list)   # oldest first
    # The business's own timezone, for counting calendar days.
    zone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))

    @property
    def paid_orders(self) -> int:
        return len(self.orders)

    @property
    def reorders(self) -> int:
        return max(len(self.orders) - 1, 0)

    @property
    def repeat(self) -> bool:
        return len(self.orders) >= 2

    @property
    def first_paid_at(self) -> datetime | None:
        return self.orders[0].paid_at if self.orders else None

    @property
    def last_paid_at(self) -> datetime | None:
        return self.orders[-1].paid_at if self.orders else None

    @property
    def reorder_dates(self) -> list[datetime]:
        """Every paid order after the first."""
        return [o.paid_at for o in self.orders[1:]]

    @property
    def days_between(self) -> list[int]:
        days = [o.paid_at.astimezone(self.zone).date() for o in self.orders]
        return [(b - a).days for a, b in zip(days, days[1:])]

    @property
    def average_days_between(self) -> float | None:
        gaps = self.days_between
        return round(sum(gaps) / len(gaps), 1) if gaps else None

    @property
    def total_kept(self) -> Decimal:
        return sum((o.kept for o in self.orders), Decimal("0"))

    @property
    def average_order(self) -> Decimal | None:
        return (self.total_kept / len(self.orders)).quantize(Decimal("0.01")) if self.orders else None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)   # SQLite: naive UTC


async def histories(session: AsyncSession, customer_ids, counted: list | None = None) -> dict:
    """customer id -> History of their real paid orders. Customers without
    one are left out (use .get(id, History())). `counted` narrows the orders
    (the Dashboard's repeat customers: metrics.done(), delivered ones)."""
    ids = list(dict.fromkeys(i for i in customer_ids if i))
    zone = ZoneInfo(settings.report_timezone)
    out: dict = {}
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        rows = await session.execute(
            select(Order.customer_id, Order.order_number, metrics.paid_on(), Order.total,
                   Order.refund_amount, Order.stage)
            .where(Order.customer_id.in_(part),
                   *(counted if counted is not None else metrics.real_paid())))
        for cid, number, paid_at, total, refund, stage in rows:
            out.setdefault(cid, History(zone=zone)).orders.append(PaidOrder(
                number=number, paid_at=_aware(paid_at),
                kept=Decimal(total or 0) - Decimal(refund or 0), stage=str(stage)))
    for h in out.values():
        h.orders.sort(key=lambda o: (o.paid_at, o.number))
    return out
