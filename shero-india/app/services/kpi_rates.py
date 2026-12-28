"""New customer conversion and repeat rate, worked out as SMO India's Dashboard
does (its services/kpi_rates.py), for Party Orders' own orders:

  New customer conversion %  first paid orders from new customers / new leads.
  Repeat rate %              customers who ordered again / every customer who
                             has ever ordered, over the full order history
                             (not the dates picked), matched on the phone.

A "history" is phone (last 10 digits) -> the moments that phone paid, oldest
first; the weekly table is made from it and the leads per day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

TENTH = Decimal("0.1")
WEEKS = 8


@dataclass
class Rate:
    part: int
    whole: int
    target: Decimal | None = None

    @property
    def pct(self) -> Decimal | None:
        if not self.whole:
            return None
        return (Decimal(self.part) * 100 / Decimal(self.whole)).quantize(TENTH, ROUND_HALF_UP)

    @property
    def met(self) -> bool | None:
        """At or above target; None without a target or a figure."""
        if self.target is None or self.pct is None:
            return None
        return self.pct >= self.target

    @property
    def tone(self) -> str:
        if self.met is None:
            return "default"
        return "good" if self.met else "warn"

    @property
    def text(self) -> str:
        return "—" if self.pct is None else f"{self.pct}%"

    @property
    def target_text(self) -> str:
        return "no target" if self.target is None else f"target {self.target.normalize():f}%"


def phone10(raw: str | None) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)   # SQLite: naive UTC


def history(rows) -> dict[str, list[datetime]]:
    found: dict[str, list[datetime]] = {}
    for phone, moment in rows:
        p = phone10(phone)
        if p and moment is not None:
            found.setdefault(p, []).append(_aware(moment))
    for moments in found.values():
        moments.sort()
    return found


def repeat_rate(history: dict[str, list[datetime]], target: Decimal | None = None,
                upto: datetime | None = None) -> Rate:
    """Phones with 2+ counted orders / phones with 1+, up to `upto` (all of it
    by default). Whole history, never the dates picked."""
    buyers = repeaters = 0
    for moments in history.values():
        n = len(moments) if upto is None else sum(1 for m in moments if m <= upto)
        if n:
            buyers += 1
            repeaters += n >= 2
    return Rate(repeaters, buyers, target)


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())      # Monday


def weekly(history: dict[str, list[datetime]], leads_by_day: dict[date, int], *, zone: str,
           today: date, conversion_target: Decimal | None, repeat_target: Decimal | None,
           weeks: int = WEEKS, with_repeat: bool = True) -> list[dict]:
    """The last `weeks` weeks (Monday to Sunday, this one so far), newest
    first: leads, first orders from new customers, conversion, and the repeat
    rate as it stood at the week's end - the numbers shared every week."""
    tz = ZoneInfo(zone)
    firsts: dict[date, int] = {}
    for moments in history.values():
        first_day = moments[0].astimezone(tz).date()
        firsts[first_day] = firsts.get(first_day, 0) + 1
    rows = []
    this_week = week_start(today)
    for back in range(weeks):
        start = this_week - timedelta(weeks=back)
        end = start + timedelta(days=6)
        span = [start + timedelta(days=i) for i in range(7)]
        leads = sum(leads_by_day.get(d, 0) for d in span)
        new = sum(firsts.get(d, 0) for d in span)
        upto = datetime.combine(min(end, today), datetime.max.time(), tz)
        rows.append({
            "start": start, "end": end, "so_far": end > today,
            "leads": leads, "new": new,
            "conversion": Rate(new, leads, conversion_target),
            "repeat": repeat_rate(history, repeat_target, upto) if with_repeat else None,
        })
    return rows


def weeks_span(today: date, weeks: int = WEEKS) -> tuple[date, date]:
    """The first and last day the weekly table covers."""
    return week_start(today) - timedelta(weeks=weeks - 1), today
