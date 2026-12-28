"""The target vs actuals card (SMO India's RNR card): a month's orders and revenue against the
month's target, and where they end at this pace, with a chart of each.

The team's worked example (22 Dec 2026): target 1,000 orders, 550 done in 21 of
31 days. 550 / 21 = 26.19 a day; x 31 = 812; (1,000 - 550) / 10 = 45 a day
needed; 55% now, 81.19% projected; 188 short.

The run rate itself is targets.pace. It follows the dates picked when they
are in one month (22 Dec 2026), because the target is a month's; other dates
(All time, Last 90 days) show the current month, and the card says so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.services import targets

CENT = Decimal("0.01")


@dataclass
class Line:
    metric: str                     # "orders" | "revenue"
    target: Decimal | None          # the month's, as entered in Settings; None: not set
    actual: Decimal                 # in the dates shown
    projected: Decimal              # actual / finished days x days in the month
    per_day: Decimal
    need_per_day: Decimal | None    # None: no target, or already reached
    achieved_pct: Decimal | None
    projected_pct: Decimal | None
    shortfall: Decimal | None       # below 0: that much above the target
    chart: dict = field(default_factory=dict)

    def share(self, value: Decimal) -> Decimal | None:
        """`value` as a percentage of the target, one decimal, rounded once."""
        if not self.target:
            return None
        return (Decimal(value) * 100 / self.target).quantize(Decimal("0.1"), ROUND_HALF_UP)


@dataclass
class Rnr:
    month: date
    today: date
    first: date                     # the days shown
    last: date
    days_gone: int                  # finished days of those: today is still going
    days_total: int                 # days in the month
    days_left: int                  # of the month, today among them; 0: it is over
    lines: list[Line]
    error: str | None = None        # a source that could not be read: figures are partial
    note: str | None = None         # why it is not on the dates picked

    @property
    def over(self) -> bool:
        return not self.days_left

    @property
    def final(self) -> bool:
        """A whole month that is over: its result, nothing to project."""
        return self.over and self.first.day == 1 and self.last.day == self.days_total

    @property
    def so_far(self) -> bool:
        """This month from the 1st to today."""
        return self.first.day == 1 and self.last == self.today

    @property
    def dates(self) -> str:
        days = str(self.first.day) if self.first == self.last else f"{self.first.day}\u2013{self.last.day}"
        return f"{days} {self.month:%b}"

    def cash(self, value, symbol: str, places: int = 2) -> str:
        return cash(value, symbol, places)

    def short(self, value) -> str:
        return short(value, 1)

    @property
    def outlook(self) -> str:
        """What the last row is called: by which side of the target each line ends on."""
        ends = {line.shortfall > 0 for line in self.lines if line.shortfall is not None}
        name = {(True,): "Shortfall", (False,): "Surplus"}.get(tuple(ends), "Surplus or Shortfall")
        return name if self.final else f"Projected {name}"


def _round(value: Decimal, unit: Decimal = CENT) -> Decimal:
    return value.quantize(unit, ROUND_HALF_UP)


def cash(value, symbol: str, places: int = 2) -> str:
    """This card's amounts, with separators: $16,734.33; rupees group the
    Indian way, \u20b912,34,567.00."""
    text = f"{_round(Decimal(value), Decimal(1).scaleb(-places)):,.{places}f}"
    if symbol == "\u20b9":
        whole, dot, part = text.replace(",", "").partition(".")
        rest, last = whole[:-3], whole[-3:]
        pairs = [rest[max(i - 2, 0):i] for i in range(len(rest), 0, -2)][::-1]
        text = ",".join([*pairs, last]) + dot + part
    return symbol + text


def span(first: date | None, last: date | None, today: date) -> tuple[date, date, str | None]:
    """The days the card shows for the dates picked (None: All time), and why
    when they are not those: only dates in one month have a target to meet."""
    start = today.replace(day=1)
    if first is None or last is None or (first.year, first.month) != (last.year, last.month):
        return start, today, "The dates picked are not within one month"
    if first > today:
        return start, today, "The dates picked have not started yet"
    return first, min(last, today), None


def month(by_day: list[dict], today: date, months: dict[str, dict] | None = None,
          error: str | None = None) -> Rnr:
    """This month, the 1st to today."""
    return period(by_day, today.replace(day=1), today, today, months, error=error)


def period(by_day: list[dict], first: date, last: date, today: date, months: dict[str, dict] | None = None,
           month_by_day: list[dict] | None = None, error: str | None = None, note: str | None = None) -> Rnr:
    """first..last, in one month and not past today. `by_day`: rows
    {"day", "figures"}, figures with `completed` and `revenue`; those outside the dates are
    left out. `month_by_day`: the month so far, when the dates are only a part
    of it: what is needed a day is what the whole month still lacks."""
    def figures(rows, start, end):
        return {d["day"]: (Decimal(d["figures"].completed), Decimal(d["figures"].revenue))
                for d in rows if start <= d["day"] <= end}
    nothing = (Decimal(0), Decimal(0))
    done = figures(by_day, first, last)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    totals = [sum((v[i] for v in done.values()), Decimal(0)) for i in (0, 1)]
    whole = totals if month_by_day is None else [
        sum((v[i] for v in figures(month_by_day, today.replace(day=1), today).values()), Decimal(0)) for i in (0, 1)]
    pace = targets.pace(first, last, totals[0], totals[1], months, today=today)
    this_month = (first.year, first.month) == (today.year, today.month)
    left = pace.days_in_month - max(today.day - 1, 1) if this_month else 0
    lines = []
    for i, (metric, projected, target) in enumerate((
            ("orders", pace.orders_rate, pace.orders_target), ("revenue", pace.revenue_rate, pace.revenue_target))):
        actual, running, so_far = totals[i], Decimal(0), []
        for day in days:
            running += done.get(day, nothing)[i]
            so_far.append(running)
        need = _round((target - whole[i]) / left) if target is not None and target > whole[i] and left else None
        lines.append(Line(
            metric=metric, target=target, actual=actual, projected=projected,
            per_day=_round(actual / pace.days_gone), need_per_day=need,
            achieved_pct=_round(actual / target * 100) if target else None,
            projected_pct=_round(projected / target * 100) if target else None,
            shortfall=target - projected if target is not None else None,
            chart=chart(so_far, projected, target, pace.days_in_month, first.day)))
    return Rnr(month=first.replace(day=1), today=today, first=first, last=last, days_gone=pace.days_gone,
               days_total=pace.days_in_month, days_left=left, lines=lines, error=error, note=note)


def chart(so_far: list[Decimal], projected: Decimal, target: Decimal | None, days: int, first: int = 1) -> dict:
    """The chart's geometry, in a 100 x 100 box (0 at the top): the running
    total day by day from day `first`, a dashed line to the month's end, the
    target's line. From the 1st the dashed line goes on from the total; for
    dates that start later it is the whole month at their pace, from 0."""
    steps = scale(max(float(so_far[-1]), float(projected), float(target or 0)))
    top, last = steps[-1], first + len(so_far) - 1

    def y(value) -> float:
        return round(100 - float(value) / top * 100, 2)

    def x(day: int) -> float:
        return round(day / days * 100, 2)
    line = [(x(first - 1), 100.0)] + [(x(n), y(v)) for n, v in enumerate(so_far, first)]
    now, end = line[-1], (100.0, y(projected)) if first > 1 or last < days else None
    target_y = y(target) if target is not None else None
    points = " ".join(f"{a},{b}" for a, b in line)
    # The target is on the axis too: an axis step too close to it gives way.
    ticks = [{"y": y(t), "text": short(t) if target_y is None or abs(y(t) - target_y) >= 7 else ""}
             for t in steps]
    pace_from = now if first == 1 else (0.0, 100.0)
    now_label, label_y, target_below = _labels(line, now, end, pace_from, target_y)
    return {"line": points, "area": f"{points} {now[0]},100 {line[0][0]},100", "now": now, "end": end,
            "pace_from": pace_from,
            "target_y": target_y, "target_text": short(target) if target is not None else None,
            "target_below": target_below,
            "now_label": now_label, "now_label_y": label_y, "ticks": ticks, "dates": [{"day": d, "x": x(d)} for d in _dates(first, last, days)],
            "so_far": [float(v) for v in so_far], "days": days, "first": first, "top": top}


# The labels on the chart are about this tall and wide, in the 100 x 100 box.
LABEL_TALL, TARGET_WIDE, NOW_WIDE = 12, 50, 45


def _now_label(now: tuple, end: tuple | None, pace_from: tuple) -> str | None:
    """Where the last day's total is written: up and left of its dot, or down
    and right early in the month. None: it would run into the projection's
    label, the dashed line or the axis (the table has the figure)."""
    if now[0] < 50:
        return "right" if now[1] < 100 - LABEL_TALL - 3 else None
    if end is not None and pace_from != now:        # the dashed line passes above the dot
        lowest = 100 - (100 - end[1]) * (now[0] - NOW_WIDE) / 100
        if lowest > now[1] - LABEL_TALL - 2:
            return None
    return "left" if end is None or now[1] - end[1] >= LABEL_TALL else None


def _labels(line: list[tuple], now: tuple, end: tuple | None, pace_from: tuple,
            target_y: float | None) -> tuple[str | None, float, bool]:
    """Where the last day's total is written (its side, and the height it is
    written from) and whether the target's label goes under its line, so that
    neither sits on the other or on the target's line."""
    side, tall = _now_label(now, end, pace_from), LABEL_TALL + 2
    if target_y is None:
        return side, now[1], False

    def on_line(high: float, low: float) -> bool:
        return any(a <= TARGET_WIDE and high <= b <= low for a, b in line)
    above, below = on_line(target_y - 8, target_y), on_line(target_y, target_y + 8)
    if side == "left" and now[1] - tall < target_y < now[1]:
        # The target's line runs through it: write it over that line instead,
        # the target's label under the line.
        if not below and pace_from == now and (end is None or target_y - end[1] >= LABEL_TALL):
            return side, target_y, True
        side = None
    if side is not None:
        high, low = (now[1] - tall, now[1]) if side == "left" else (now[1], now[1] + tall)
        if side == "right" and high < target_y < low:
            side = None
        else:
            over = above or (target_y - 8 < low and target_y > high)
            under = below or (target_y < low and target_y + 8 > high)
            if not (over and under):
                return side, now[1], over
            side = None                             # no room for both: the table has the figure
    return side, now[1], above and not below


def _dates(first: int, last: int, days: int) -> list[int]:
    """The days written under the chart, the last shown among them (and the
    first, when it is not the 1st) where there is room."""
    marks = [last] if 9 <= last <= days - 9 else []
    if first == 1:
        middle = ([10] if last >= 16 else []) + marks if marks else [10, 20]
    else:
        middle = ([first] if 9 <= first <= (last if marks else days) - 9 else []) + marks or [10, 20]
    return [1, *middle, days]


def scale(peak: float) -> list[float]:
    """Round axis steps from 0 to at or above `peak`: 0, 5K, 10K, 15K."""
    if peak <= 0:
        return [0, 1]
    rough = peak / 4
    size = 10 ** math.floor(math.log10(rough))
    step = next(size * n for n in (1, 2, 2.5, 5, 10) if size * n >= rough)
    step = max(step, 1)
    return [step * i for i in range(math.ceil(peak / step) + 1)]


def short(value: float, places: int = 2) -> str:
    for size, letter in ((1_000_000, "M"), (1_000, "K")):
        if value >= size:
            return f"{round(float(value) / size, places):g}{letter}"
    return f"{value:g}"
