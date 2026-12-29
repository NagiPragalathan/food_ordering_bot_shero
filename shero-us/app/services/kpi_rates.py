"""The two core KPIs beside cost per lead, on every dashboard (client review,
28 Dec 2026), each against its target:

  New customer conversion %  first orders from new customers / new leads.
                             Repeat orders never count. SFT: enrolments / leads.
  Repeat rate %              customers who ordered again / every customer who
                             has ever ordered, over the full order history
                             (not the dates picked), matched on the phone.

One calculation for SMO US, SMO India, S&S India, Party Orders and SFT, so
they always read the same way. A "history" here is phone (last 10 digits) ->
the moments of that phone's counted orders, oldest first; the weekly table
(the numbers shared every week) is made from it and the leads per day.

Targets are standing ones per dashboard (KPI_TARGETS, Settings page's KPI
targets card), not per month: {"smo": {"conversion": "5", "repeat": "30"}}.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger

log = get_logger(__name__)

KEY = "KPI_TARGETS"
METRICS = ("conversion", "repeat")
# The dashboards with these KPIs, and their names on the Settings card.
DASHBOARDS = {"smo": "Food orders (this dashboard)", "party": "Party Orders", "sft": "Shero Food Training"}
# The review's targets (28 Dec 2026), used until the team saves its own.
# Repeat: above 10% for existing customers; SMO US is past it, so 30% next.
DEFAULTS: dict[str, dict[str, dict[str, str]]] = {
    tenants.US.key: {"smo": {"conversion": "5", "repeat": "30"},
                     "party": {"repeat": "10"},
                     "sft": {"conversion": "10"}},
    tenants.DST.key: {"smo": {"conversion": "3", "repeat": "10"}},
    tenants.SNS.key: {"smo": {"conversion": "3", "repeat": "10"}},
}
# Repeat targets that applied before today's (client, 28 Dec 2026: "15% from
# 1st Nov to 27th Dec and 30% from 28th Dec"): business -> (first day, last
# day, target). After the last day the target is the Settings page's.
EARLIER_REPEAT: dict[str, list[tuple[date, date, Decimal]]] = {
    tenants.US.key: [(date(2026, 11, 1), date(2026, 12, 27), Decimal(15))],
}
TENTH = Decimal("0.1")
WEEKS = 8


# --- targets --------------------------------------------------------------------------------
def _percent(value) -> Decimal | None:
    """A percentage from 0 to 100, or None (blank, or not a number)."""
    text = str(value if value is not None else "").replace("%", "").strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number.quantize(TENTH, ROUND_HALF_UP) if 0 <= number <= 100 else None


def dashboards() -> list[str]:
    """The dashboards this business has targets for."""
    return list(DEFAULTS.get(tenants.current().key, {"smo": {}}))


def targets() -> dict[str, dict[str, Decimal | None]]:
    """dashboard -> metric -> target %. Saved ones win; a broken saved value
    reads as the defaults rather than breaking a dashboard."""
    try:
        saved = json.loads(settings.kpi_targets or "{}")
    except ValueError:
        log.warning("kpi_targets_unreadable")
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    defaults = DEFAULTS.get(tenants.current().key, {})
    out = {}
    for board in dashboards():
        mine = saved.get(board) if isinstance(saved.get(board), dict) else None
        source = mine if mine is not None else defaults.get(board, {})
        out[board] = {m: _percent(source.get(m)) for m in METRICS}
    return out


def read_form(form) -> tuple[dict, list[str]]:
    """The Settings card's boxes (target_<dashboard>_<metric>) as targets,
    and the boxes it could not read."""
    out: dict[str, dict[str, str]] = {}
    bad: list[str] = []
    for board in dashboards():
        out[board] = {}
        for metric in METRICS:
            raw = str(form.get(f"target_{board}_{metric}") or "").strip()
            value = _percent(raw)
            if raw and value is None:
                bad.append(f"{DASHBOARDS[board]} {metric}")
            elif value is not None:
                out[board][metric] = str(value.normalize() if value == value.to_integral() else value)
    return out, bad


def dump(chosen: dict) -> str:
    return json.dumps(chosen, separators=(",", ":"), sort_keys=True)


# --- the rates ------------------------------------------------------------------------------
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


def _group(rows) -> dict[str, list[datetime]]:
    history: dict[str, list[datetime]] = {}
    for phone, moment in rows:
        p = phone10(phone)
        if p and moment is not None:
            history.setdefault(p, []).append(_aware(moment))
    for moments in history.values():
        moments.sort()
    return history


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


async def smo_history(session: AsyncSession) -> dict[str, list[datetime]]:
    """The food business's counted orders by phone: the orders its Dashboard
    counts (metrics.done(): SMO US delivered, India paid), on their day."""
    from app.db.models import Customer, Order
    from app.services import metrics

    rows = await session.execute(
        select(Customer.whatsapp_number, metrics.order_day())
        .join(Customer, Customer.id == Order.customer_id).where(*metrics.done()))
    return _group(rows.all())


async def party_history(session: AsyncSession) -> dict[str, list[datetime]]:
    """Party orders really paid (test payments left out), by the WhatsApp number."""
    from app.db.models.party import PartyOrder

    rows = await session.execute(select(PartyOrder.whatsapp_number, PartyOrder.paid_at).where(
        PartyOrder.paid_at.is_not(None), PartyOrder.test_payment.is_(False)))
    return _group(rows.all())


async def sft_history(session: AsyncSession, *where) -> dict[str, list[datetime]]:
    """SFT enrolments (real payments) by the lead's number; `where` narrows
    the leads (SFT leaves its test chats out)."""
    from app.db.models.sft import SftLead

    rows = await session.execute(select(SftLead.whatsapp_number, SftLead.paid_at).where(
        SftLead.paid_at.is_not(None), SftLead.test_payment.is_not(True), *where))
    return _group(rows.all())


# --- every week -----------------------------------------------------------------------------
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


def repeat_target_on(day: date, now: Decimal | None) -> Decimal | None:
    """The repeat rate target that applied on `day`: an earlier one, none
    before the first of them, else `now` (the Settings page's)."""
    earlier = EARLIER_REPEAT.get(tenants.current().key, [])
    for first, last, target in earlier:
        if first <= day <= last:
            return target
    return None if earlier and day < earlier[0][0] else now


def with_repeat_targets_then(rows: list[dict]) -> list[dict]:
    """weekly() rows, each week's repeat rate against the target that applied
    at its end (repeat_target_on) rather than today's."""
    for row in rows:
        rate = row["repeat"]
        row["repeat"] = Rate(rate.part, rate.whole, repeat_target_on(row["end"], rate.target))
    return rows


def weeks_span(today: date, weeks: int = WEEKS) -> tuple[date, date]:
    """The first and last day the weekly table covers."""
    return week_start(today) - timedelta(weeks=weeks - 1), today
