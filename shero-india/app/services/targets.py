"""Monthly targets and the run rate, as SMO India's Dashboard works them out.
A month's targets are {"2026-12": {"orders": 100, "revenue": Decimal("500000")}},
either figure optional; Party Orders' own are kept in its settings
(party/config.py) and entered on its Settings tab.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def form_months(today: date, back: int = 3, ahead: int = 9) -> list[str]:
    """The months the Settings card offers: a few past ones (to fill in
    late) and the year ahead, as YYYY-MM."""
    start = _add_months(today.replace(day=1), -back)
    return [_add_months(start, i).strftime("%Y-%m") for i in range(back + 1 + ahead)]


@dataclass
class Pace:
    """This month's run rate (owner, 21 Dec 2026: "(Revenue / No of days) *
    no of days in a month"): what the month so far comes to over the whole
    month at the same pace. Needs no target; the share of one when it is set."""
    month: date
    days_gone: int          # finished days of the dates (today still going is not one)
    days_in_month: int
    orders: Decimal         # done so far
    revenue: Decimal
    orders_rate: Decimal    # (orders / days_gone) * days_in_month
    revenue_rate: Decimal
    orders_target: Decimal | None = None
    revenue_target: Decimal | None = None

    @staticmethod
    def _pct(rate, target) -> int | None:
        return round(rate / target * 100) if target else None

    @property
    def revenue_pct(self) -> int | None:
        return self._pct(self.revenue_rate, self.revenue_target)

    @property
    def orders_pct(self) -> int | None:
        return self._pct(self.orders_rate, self.orders_target)


def pace(first: date, last: date, orders, revenue, months: dict[str, dict] | None = None,
         today: date | None = None) -> Pace:
    """The run rate of the dates picked (owner, 21 Dec 2026: "filter wise"):
    what they did a day, times the days of the month they end in. `last` is
    the last day counted (today at most: days to come have done nothing).
    Dates that run to `today` count its finished days only ("(1526/20)*31" on
    21 Dec); a day that is all of the dates counts as one."""
    months = months or {}
    size = calendar.monthrange(last.year, last.month)[1]
    gone = max((last - first).days + 1, 1)
    if today is not None and last >= today:
        gone = max((today - first).days, 1)
    today = last
    orders, revenue = Decimal(orders), Decimal(revenue)
    entered = months.get(today.strftime("%Y-%m")) or {}

    def figure(key, unit):
        value = entered.get(key)
        return Decimal(value).quantize(unit, ROUND_HALF_UP) if value is not None else None
    return Pace(month=today.replace(day=1), days_gone=gone, days_in_month=size, orders=orders, revenue=revenue,
                orders_rate=(orders / gone * size).quantize(Decimal("0.1"), ROUND_HALF_UP),
                revenue_rate=(revenue / gone * size).quantize(CENT, ROUND_HALF_UP),
                orders_target=figure("orders", Decimal(1)), revenue_target=figure("revenue", CENT))


def _add_months(day: date, n: int) -> date:
    index = day.year * 12 + day.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)
