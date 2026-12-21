"""Monthly targets for the Dashboard's Target vs achievement card.

Saved from the Settings page's Monthly targets card as DASHBOARD_TARGETS:
JSON {"2026-12": {"orders": 100, "revenue": "5000"}}, one entry per month,
either figure optional. A range that is not whole months gets each month's
target pro rata by day (15 of December's 31 days: 15/31 of its target);
a range inside one month that runs to today also gets a forecast at the
pace so far.
"""

from __future__ import annotations

import calendar
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.core.config import settings

KEY = "DASHBOARD_TARGETS"
SFT_KEY = "SFT_TARGETS"      # SFT's own: enrolments and revenue (owner, 21 Dec 2026)
CENT = Decimal("0.01")


def parse(raw: str | None = None) -> dict[str, dict]:
    """{"YYYY-MM": {"orders": int | None, "revenue": Decimal | None}}. A broken
    value reads as no targets rather than breaking the Dashboard."""
    text = settings.dashboard_targets if raw is None else raw
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    out: dict[str, dict] = {}
    for month, figures in (data.items() if isinstance(data, dict) else []):
        if not _is_month(month) or not isinstance(figures, dict):
            continue
        orders, revenue = _whole(figures.get("orders")), _amount(figures.get("revenue"))
        if orders is not None or revenue is not None:
            out[month] = {"orders": orders, "revenue": revenue}
    return out


def dump(months: dict[str, dict]) -> str:
    """The setting's value: months in order, empty figures left out."""
    clean = {}
    for month in sorted(months):
        figures = months[month]
        entry = {}
        if figures.get("orders") is not None:
            entry["orders"] = int(figures["orders"])
        if figures.get("revenue") is not None:
            entry["revenue"] = str(Decimal(figures["revenue"]).quantize(CENT))
        if entry:
            clean[month] = entry
    return json.dumps(clean, separators=(",", ":")) if clean else ""


def form_months(today: date, back: int = 3, ahead: int = 9) -> list[str]:
    """The months the Settings card offers: a few past ones (to fill in
    late) and the year ahead, as YYYY-MM."""
    start = _add_months(today.replace(day=1), -back)
    return [_add_months(start, i).strftime("%Y-%m") for i in range(back + 1 + ahead)]


def read_form(months: list[str], orders: list[str], revenue: list[str]) -> tuple[dict, list[str]]:
    """The card's rows as targets, and the rows it could not read."""
    out: dict[str, dict] = {}
    bad: list[str] = []
    for month, o, r in zip(months, orders, revenue):
        o, r = (o or "").strip(), (r or "").replace(",", "").replace("$", "").replace("₹", "").strip()
        if not _is_month(month) or (not o and not r):
            continue
        n, amount = _whole(o) if o else None, _amount(r) if r else None
        if (o and n is None) or (r and amount is None):
            bad.append(month)
            continue
        out[month] = {"orders": n, "revenue": amount}
    return out, bad


@dataclass
class Line:
    metric: str            # "orders" | "revenue"
    # For these dates (pro rata). None: no target set for this metric, the row
    # still shows its actual and run rate (owner, 21 Dec 2026: SMO India had a
    # revenue target only and its orders delivered were nowhere on the card).
    target: Decimal | None
    actual: Decimal
    forecast: Decimal | None = None
    # The whole month's target as entered in Settings, when the dates are in
    # one month (owner, 19 Dec 2026: "I updated as 5000 but it showing 3064":
    # 3064 was the share of 19 of 31 days, and nothing said so).
    month_target: Decimal | None = None
    # The share of the month's target for the days picked (pro rata), shown
    # beside a month view as "on pace for these days".
    to_date: Decimal | None = None
    # Run rate (owner, 21 Dec 2026: "run rate, as per the target how are we
    # performing"), only beside a forecast: the forecast is where this pace
    # ends; `goal` is the target it is held against (the month's, when the
    # forecast runs to the month's end); a day's pace now and the pace each
    # day left needs to make the goal (None when no day is left or it is made).
    goal: Decimal | None = None
    per_day: Decimal | None = None
    need_per_day: Decimal | None = None
    # How the target was made, for the hover (owner, 21 Dec 2026: "hover on
    # numbers to get indepth detail why that number shows"): per month, its
    # target, the days of it in these dates and the days it has.
    parts: list = field(default_factory=list)
    days_left: int | None = None
    days_gone: int | None = None
    days_total: int | None = None

    @property
    def days_ahead(self) -> Decimal | None:
        """Days ahead (+) or behind (-) the target (owner, 21 Dec 2026): what
        was done, in days of the target's daily share, less the days gone."""
        if not self.goal or not self.days_gone or not self.days_total:
            return None
        daily = self.goal / self.days_total
        return (self.actual / daily - self.days_gone).quantize(Decimal("0.1"), ROUND_HALF_UP)

    @property
    def run_rate_pct(self) -> int | None:
        """Where this pace ends, as a share of the goal."""
        if self.forecast is None or not self.goal:
            return None
        return round(self.forecast / self.goal * 100)

    @property
    def achieved(self) -> int | None:
        return round(self.actual / self.target * 100) if self.target else None

    @property
    def gap(self) -> Decimal | None:
        """Positive: still to go; negative: above target; None: no target."""
        return None if self.target is None else self.target - self.actual


@dataclass
class Result:
    lines: list[Line]
    days_with_target: int
    days: int
    whole_months: bool
    forecast_days: tuple[int, int] | None    # (days gone, days the forecast runs to)
    month: date | None = None                # the one month the dates are in
    forecast_to: date | None = None          # the day the forecast runs to
    month_days: int | None = None            # days in that month
    # Dates from the 1st of one month ("This month"): the target is the whole
    # month's, constant (owner, 19 Dec 2026: "That Target should be constant
    # because we show overall month. If it is day wise target vs achv we can
    # show like that"). Other dates: each month's target spread over its days.
    month_view: bool = False


def for_range(first: date, last: date, delivered: int, revenue: Decimal, today: date,
              months: dict[str, dict] | None = None) -> Result | None:
    """Targets for first..last against what was done. None: no target set
    for any of these days."""
    months = parse() if months is None else months
    if not months or last < first:
        return None
    days = (last - first).days + 1
    sums = {"orders": Decimal(0), "revenue": Decimal(0)}
    has = {"orders": False, "revenue": False}
    with_target = 0
    in_month: dict[str, int] = {}
    day = first
    while day <= last:
        figures = months.get(day.strftime("%Y-%m"))
        if figures:
            with_target += 1
            in_month[day.strftime("%Y-%m")] = in_month.get(day.strftime("%Y-%m"), 0) + 1
            size = calendar.monthrange(day.year, day.month)[1]
            for metric in sums:
                if figures.get(metric) is not None:
                    has[metric] = True
                    sums[metric] += Decimal(figures[metric]) / size
        day += timedelta(days=1)
    if not any(has.values()):
        return None
    # A forecast only for one month's dates that run to today (or past it).
    # From the 1st it runs to the month's end ("This month" ends today, and a
    # forecast to today only repeated the actual figures); else to the last day.
    forecast_days = forecast_to = None
    one_month = first.strftime("%Y-%m") == last.strftime("%Y-%m")
    month_size = calendar.monthrange(last.year, last.month)[1]
    if one_month and first <= today <= last:
        forecast_to = last.replace(day=month_size) if first.day == 1 else last
        # Days gone are the finished ones (owner, 21 Dec 2026: "(1526/20)*31"
        # on 21 Dec): today is still going; the 1st itself counts as one.
        forecast_days = (max((today - first).days, 1), (forecast_to - first).days + 1)
    entered = (months.get(first.strftime("%Y-%m")) or {}) if one_month else {}
    actuals = {"orders": Decimal(delivered), "revenue": Decimal(revenue)}
    lines = []
    for metric in ("orders", "revenue"):
        # A metric with no target still gets its row: actual and run rate.
        unit = Decimal(1) if metric == "orders" else CENT
        share = sums[metric].quantize(unit, ROUND_HALF_UP) if has[metric] else None
        whole_month = entered.get(metric)
        month_view = one_month and first.day == 1 and whole_month is not None
        target = Decimal(whole_month).quantize(unit, ROUND_HALF_UP) if month_view else share
        forecast = goal = per_day = need = None
        if forecast_days:
            gone, total = forecast_days
            forecast = (actuals[metric] / gone * total).quantize(
                Decimal(1) if metric == "orders" else CENT, ROUND_HALF_UP)
            to_month_end = forecast_to is not None and forecast_to.day == month_size
            goal = Decimal(whole_month).quantize(unit, ROUND_HALF_UP) \
                if to_month_end and whole_month is not None else target
            # A day's pace: orders to one decimal, two below 1 (1 enrolment in
            # 21 days is 0.05 a day, never 0.0).
            def pace(value: Decimal) -> Decimal:
                step = CENT if metric == "revenue" or value < 1 else Decimal("0.1")
                return value.quantize(step, ROUND_HALF_UP)
            per_day = pace(actuals[metric] / gone)
            left = total - gone
            if left > 0 and goal is not None and goal > actuals[metric]:
                need = pace((goal - actuals[metric]) / left)
        parts = [(date.fromisoformat(m + "-01"), Decimal(months[m][metric]), n,
                  calendar.monthrange(int(m[:4]), int(m[5:]))[1])
                 for m, n in sorted(in_month.items()) if months[m].get(metric) is not None]
        lines.append(Line(metric=metric, target=target, actual=actuals[metric], forecast=forecast,
                          month_target=Decimal(whole_month) if whole_month is not None else None,
                          to_date=share, goal=goal, per_day=per_day, need_per_day=need, parts=parts,
                          days_left=(forecast_days[1] - forecast_days[0]) if forecast_days else None,
                          days_gone=forecast_days[0] if forecast_days else None,
                          days_total=forecast_days[1] if forecast_days else None))
    whole = first.day == 1 and last.day == month_size
    return Result(lines=lines, days_with_target=with_target, days=days, whole_months=whole,
                  forecast_days=forecast_days, month=first.replace(day=1) if one_month else None,
                  forecast_to=forecast_to, month_days=month_size if one_month else None,
                  month_view=one_month and first.day == 1 and bool(entered))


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


def month_pace(today: date, orders, revenue, months: dict[str, dict] | None = None) -> Pace:
    """The run rate of today's month from what it has done so far (the 1st to today)."""
    return pace(today.replace(day=1), today, orders, revenue, months, today=today)


def pace(first: date, last: date, orders, revenue, months: dict[str, dict] | None = None,
         today: date | None = None) -> Pace:
    """The run rate of the dates picked (owner, 21 Dec 2026: "filter wise"):
    what they did a day, times the days of the month they end in. `last` is
    the last day counted (today at most: days to come have done nothing).
    Dates that run to `today` count its finished days only ("(1526/20)*31" on
    21 Dec); a day that is all of the dates counts as one."""
    months = parse() if months is None else months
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


def _is_month(text) -> bool:
    try:
        year, month = str(text).split("-")
        return len(year) == 4 and 1 <= int(month) <= 12 and int(year) >= 2000
    except ValueError:
        return False


def _whole(value) -> int | None:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return int(number) if number >= 0 and number == number.to_integral_value() else None


def _amount(value) -> Decimal | None:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number.quantize(CENT) if number >= 0 and number.is_finite() else None


def _add_months(day: date, n: int) -> date:
    index = day.year * 12 + day.month - 1 + n
    return date(index // 12, index % 12 + 1, 1)
