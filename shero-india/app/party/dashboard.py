"""Party Orders' Dashboard, laid out as SMO India's: the KPI cards with their
Details, the weekly KPIs, order status, customer mix, target vs actuals,
cuisines, the day-wise table and chart, the funnels and the leads by source.
Every figure is read from the party orders (and Google Ads); nothing is SMO's.

What counts, in one place:

    Confirmed    paid party orders, test payments left out, on the date the
                 page counts by (paid, event or lead date)
    New / repeat a confirmed order is new when it is that phone's first paid
                 party order ever, else a repeat
    Leads        party orders started in the dates, uploaded people included;
                 the CPL and the conversion leave uploaded people out: no ad
                 and no chat brought them
    Conversion   new orders / leads excluding uploads (SMO India's rule)
    Run rate     always on the day paid: what was sold that month

Spend is for admins only (the route passes None for an executive).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import listing
from app.db.models import AppSetting, PartyOrder
from app.party import content as c
from app.party import dashboard_more, imports, orders, reports, rules
from app.party import menu as party_menu
from app.services import kpi_rates, rnr

ZERO = Decimal("0")
DAYS_A_PAGE = 25
UPLOADED = "Uploaded"
CUSTOM_MENU = "Custom menu (quoted)"
OFF_MENU = "Dishes no longer on the menu"

# A funnel's steps: the first stage that counts as having got there. A paid
# order counts at every step before it.
STEPS = (("Started a party order", c.NEW), ("Party link sent", c.LINK_SENT),
         ("Event and location given", c.MENU_VIEWED), ("Cart created", c.CART),
         ("Quote or Pay Now sent", c.QUOTE_SENT), ("Paid", None))
# The KPI cards in their usual order, before an admin arranges them.
KPI_KEYS = ("ad-spend", "leads", "cpl", "confirmed", "delivered", "new-orders", "repeat-orders",
            "revenue", "roas", "cost-per-order", "conversion", "repeat-rate")
# The steps the day-wise table has a column for, by their place in STEPS.
DAY_STEPS = {2: "Event given", 3: "Cart", 5: "Paid so far"}


@dataclass
class Lead:
    number: str
    source: str
    created: datetime
    stage: str
    times: dict
    paid: bool                     # for real, never a test payment
    returning: bool = False        # had paid for a party order before this one

    @property
    def uploaded(self) -> bool:
        return self.source == UPLOADED

    def reached(self, step: int) -> bool:
        stage = STEPS[step][1]
        if step == 0:              # every lead started: the funnels add up to Total leads
            return True
        if self.paid or stage is None:
            return self.paid
        at = c.FUNNEL.index(stage)
        return any(s in c.FUNNEL and c.FUNNEL.index(s) >= at
                   for s in (self.stage, *(self.times or {})))


@dataclass
class Day:
    spend: Decimal | None = None
    leads: int = 0
    cpl_leads: int = 0
    steps: dict[int, int] = field(default_factory=dict)
    booked: int = 0
    delivered: int = 0
    revenue: Decimal = ZERO


def source_of(raw: str | None) -> str:
    """Where a lead came from, as the cards name it."""
    raw = " ".join((raw or "").split())
    if raw == imports.SOURCE or raw.startswith(f"{imports.SOURCE}:"):
        return UPLOADED
    return raw or "WhatsApp"


def kpi_order(saved) -> list[str]:
    """The team's saved order of the KPI cards: known cards once each; one
    added since goes last."""
    picked = [key for key in dict.fromkeys(saved or []) if key in KPI_KEYS]
    return picked + [key for key in KPI_KEYS if key not in picked]


# The saved order is a setting of its own, apart from the party settings
# (PARTY_CONFIG): arranging the Dashboard never writes what the other tabs use.
KPI_ORDER_KEY = "PARTY_DASHBOARD_KPI_ORDER"


async def _order_row(session: AsyncSession) -> AppSetting | None:
    return (await session.execute(
        select(AppSetting).where(AppSetting.key == KPI_ORDER_KEY))).scalar_one_or_none()


async def load_kpi_order(session: AsyncSession) -> list[str]:
    row = await _order_row(session)
    return kpi_order((row.value or "").split(",") if row else [])


async def save_kpi_order(session: AsyncSession, keys: list[str], actor: str) -> None:
    row = await _order_row(session)
    if row is None:
        row = AppSetting(key=KPI_ORDER_KEY, is_secret=False)
        session.add(row)
    row.value, row.updated_by = ",".join(keys), actor
    await session.flush()


def ratio(a, b) -> Decimal | None:
    """a / b to 2 places; None when there is nothing to divide by."""
    if a is None or not b:
        return None
    return (Decimal(a) / Decimal(b)).quantize(Decimal("0.01"), ROUND_HALF_UP)


def share(part, whole) -> Decimal | None:
    if not whole:
        return None
    return (Decimal(part) * 100 / Decimal(whole)).quantize(Decimal("0.1"), ROUND_HALF_UP)


def amount(order: PartyOrder) -> Decimal:
    return rules.money(order.amount_paid or 0)


def is_delivered(order: PartyOrder) -> bool:
    return order.delivered_at is not None or order.stage == c.DELIVERED


def _local(moment: datetime, tz) -> date:
    return orders.aware(moment).astimezone(tz).date()


def month_span(first: date | None, last: date | None, today: date) -> list[str] | None:
    """The months (YYYY-MM) the dates are exactly made of, this one counting
    as whole when they run to today; None when they cut a month."""
    if first is None or first.day != 1:
        return None
    last = min(last or today, today)
    if last < first or (last != today
                        and last.day != calendar.monthrange(last.year, last.month)[1]):
        return None
    months, day = [], first
    while day <= last:
        months.append(day.strftime("%Y-%m"))
        day = (day + timedelta(days=31)).replace(day=1)
    return months


async def _leads(session: AsyncSession, where: list) -> list[Lead]:
    rows = await session.execute(select(
        PartyOrder.whatsapp_number, PartyOrder.source, PartyOrder.created_at, PartyOrder.stage,
        PartyOrder.stage_times, PartyOrder.paid_at, PartyOrder.test_payment).where(*where))
    return [Lead(number=n, source=source_of(source), created=orders.aware(created), stage=stage,
                 times=times or {}, paid=paid_at is not None and not test)
            for n, source, created, stage, times, paid_at, test in rows.all()]


def _spend(gads: dict | None, ads: dict | None, cfg, first, last, today: date, *,
           cpl_leads: int, funnel: dict) -> dict | None:
    """The spend cards' figures, as text ready to show. Live from Google Ads
    when it is connected; else what was typed in, whose cost figures need the
    dates to be whole months that all have an amount (spend is per month)."""
    if ads is None:
        return None
    out = {"live": False, "spend": None, "cpl": None, "per_order": None, "roas": None,
           "money": rules.show, "note": "", "by_day": None,
           "takings": rules.show(funnel["takings"])}
    if gads and not gads["error"]:
        report = gads["report"]
        out.update(live=True, spend=report.spend, money=gads["money"], by_day=report.by_day,
                   roas=ratio(funnel["takings"], report.spend) if gads["same"] else None,
                   note=f"{report.first:%d %b %Y} to {report.last:%d %b %Y}")
    elif ads["months"]:
        months = month_span(first, last, today)
        out.update(spend=ads["total"], note="whole months: " + ", ".join(ads["months"]))
        if not months or any(m not in cfg.ad_spend for m in months):
            out["partial"] = True
            return out
        out["roas"] = ratio(funnel["takings"], ads["total"])
    if out["spend"]:
        out.update(cpl=ratio(out["spend"], cpl_leads),
                   per_order=ratio(out["spend"], funnel["paid"]))
    return out


def _funnel(leads: list[Lead]) -> dict:
    counts = [sum(1 for lead in leads if lead.reached(i)) for i in range(len(STEPS))]
    top = counts[0]
    drops = [(a - b, STEPS[i][0], STEPS[i + 1][0])
             for i, (a, b) in enumerate(zip(counts, counts[1:])) if a > b]
    worst = max(drops, key=lambda d: d[0]) if drops else None
    return {"total": top, "drop": worst and {"lost": worst[0], "from": worst[1], "to": worst[2]},
            "steps": [{"stage": STEPS[i][0], "count": n, "share": share(n, top),
                       "bar": float(share(n, top) or 0)} for i, n in enumerate(counts)]}


def _cuisines(confirmed: list[PartyOrder], menu: party_menu.PartyMenu) -> list[dict]:
    """Each confirmed order under the cuisine most of its dishes' amount is
    (SMO India's rule), so the rows add up to the Revenue card."""
    of_line = {dish.size_id(size): dish.cuisine_shown for dish in menu.dishes
               for size in dish.sizes}
    rows: dict[str, dict] = {}
    for order in confirmed:
        sums: dict[str, Decimal] = {}
        for line in rules.lines(order):
            name = of_line.get(line["retailer_id"], OFF_MENU)
            sums[name] = sums.get(name, ZERO) + line["line_total"]
        name = max(sums, key=lambda n: sums[n]) if sums else CUSTOM_MENU
        row = rows.setdefault(name, {"cuisine": name, "revenue": ZERO, "orders": 0})
        row["revenue"] += amount(order)
        row["orders"] += 1
    found = sorted(rows.values(), key=lambda r: (-r["revenue"], r["cuisine"]))
    top, total = (found[0]["revenue"] if found else ZERO), sum((r["revenue"] for r in found), ZERO)
    for row in found:
        row["bar"] = float(row["revenue"] / top * 100) if top else 0.0
        row["share"] = share(row["revenue"], total)
    return found


def _sources(leads: list[Lead]) -> list[dict]:
    rows: dict[str, dict] = {}
    for lead in leads:
        row = rows.setdefault(lead.source, {"source": lead.source, "leads": 0, "paid": 0})
        row["leads"] += 1
        row["paid"] += lead.paid
    # Uploaded last: they are apart from the CPL and the conversion.
    return sorted(rows.values(), key=lambda r: (r["source"] == UPLOADED, -r["leads"], r["source"]))


def _status(confirmed: list[PartyOrder], today: date) -> dict:
    groups = {"delivered": [], "coming": [], "late": []}
    for order in confirmed:
        key = ("delivered" if is_delivered(order) else
               "late" if order.event_date is not None and order.event_date < today else "coming")
        groups[key].append(order)
    labels = {"delivered": "Delivered", "coming": "Still to deliver",
              "late": "Event passed, not marked delivered"}
    return {"booked": len(confirmed),
            "late": sorted(groups["late"], key=lambda o: o.event_date),
            "parts": [{"key": k, "label": labels[k], "count": len(v),
                       "share": share(len(v), len(confirmed)),
                       "amount": sum((amount(o) for o in v), ZERO)} for k, v in groups.items()]}


def _by_day(leads: list[Lead], confirmed: list[PartyOrder], spend: dict | None, by: str,
            tz) -> list[dict]:
    """One row per day with anything in it, the newest first. A confirmed
    order without an event date has no day when the page counts by event."""
    days: dict[date, Day] = {}

    def at(day: date) -> Day:
        return days.setdefault(day, Day())
    for lead in leads:
        row = at(_local(lead.created, tz))
        row.leads += 1
        row.cpl_leads += not lead.uploaded
        for step in DAY_STEPS:
            row.steps[step] = row.steps.get(step, 0) + lead.reached(step)
    for order in confirmed:
        day = (order.event_date if by == "event" else
               _local(order.paid_at if by == "paid" else order.created_at, tz))
        if day is None:
            continue
        row = at(day)
        row.booked += 1
        row.delivered += is_delivered(order)
        row.revenue += amount(order)
    for day, spent in ((spend or {}).get("by_day") or {}).items():
        at(day).spend = spent
    return [{"day": day, "row": days[day], "cpl": ratio(days[day].spend, days[day].cpl_leads)}
            for day in sorted(days, reverse=True)]


def _run_rate(paid: list[PartyOrder], first, last, today: date, cfg, tz) -> rnr.Rnr:
    """Target vs actuals, on the day paid: the dates picked when they are
    within one month, else this month so far."""
    by_day: dict[date, SimpleNamespace] = {}
    for order in paid:
        row = by_day.setdefault(_local(order.paid_at, tz), SimpleNamespace(completed=0, revenue=ZERO))
        row.completed += 1
        row.revenue += amount(order)
    rows = [{"day": day, "figures": figures} for day, figures in by_day.items()]
    since, until, note = rnr.span(first, last, today)
    return rnr.period(rows, since, until, today, cfg.targets, month_by_day=rows, note=note)


async def build(session: AsyncSession, cfg, *, first: date | None, last: date | None, by: str,
                real: list, came: list, today: date, funnel: dict, gads: dict | None,
                ads: dict | None, page: str | int | None = None) -> dict:
    """Everything the Dashboard shows below its header. `real`: the SQL
    conditions of a confirmed order in the dates; `came`: of a lead in them;
    `funnel`: reports.funnel for the same dates."""
    tz = cfg.tz
    paid = list((await session.execute(select(PartyOrder).where(
        PartyOrder.paid_at.is_not(None), PartyOrder.test_payment.is_(False))
        .order_by(PartyOrder.paid_at, PartyOrder.number))).scalars())
    in_dates = set((await session.execute(select(PartyOrder.id).where(*real))).scalars())
    confirmed = [order for order in paid if order.id in in_dates]
    first_of: dict[str, PartyOrder] = {}
    for order in paid:
        first_of.setdefault(kpi_rates.phone10(order.whatsapp_number) or order.number, order)
    firsts = {order.id for order in first_of.values()}
    new = [order for order in confirmed if order.id in firsts]
    repeat = [order for order in confirmed if order.id not in firsts]
    revenue = sum((amount(order) for order in confirmed), ZERO)

    leads = await _leads(session, came)
    for lead in leads:
        earlier = first_of.get(kpi_rates.phone10(lead.number))
        lead.returning = earlier is not None and orders.aware(earlier.paid_at) < lead.created
    own = [lead for lead in leads if not lead.uploaded]

    # The weekly KPIs: the last weeks, whatever the dates picked.
    history = kpi_rates.history((o.whatsapp_number, o.paid_at) for o in paid)
    span = kpi_rates.weeks_span(today)
    leads_by_day: dict[date, int] = {}
    for lead in await _leads(session, reports.created_between(*span, tz)):
        if not lead.uploaded:
            day = _local(lead.created, tz)
            leads_by_day[day] = leads_by_day.get(day, 0) + 1

    spend = _spend(gads, ads, cfg, first, last, today, cpl_leads=len(own), funnel=funnel)
    days = _by_day(leads, confirmed, spend, by, tz)
    paged = listing.Page.of(page, DAYS_A_PAGE, len(days))
    money_sums = lambda group: sum((amount(order) for order in group), ZERO)  # noqa: E731
    sources = _sources(leads)
    menu = await party_menu.load(session)
    return {
        "more": await dashboard_more.build(
            session, confirmed=confirmed, paid=paid, firsts=firsts, leads=leads, came=came,
            spend=spend, same_money=not (spend and spend["live"]) or gads["same"], menu=menu,
            today=today),
        "kpi_order": await load_kpi_order(session),
        "leads": len(leads), "own_leads": len(own), "uploaded": len(leads) - len(own),
        "sources": sources, "leads_paid": sum(lead.paid for lead in leads),
        "confirmed": len(confirmed), "revenue": revenue,
        "average": ratio(revenue, len(confirmed)),
        "delivery": sum((rules.money(o.delivery_fee) for o in confirmed), ZERO),
        "tax": sum((rules.money(o.tax) for o in confirmed), ZERO),
        "discount": sum((rules.money(o.discount) for o in confirmed), ZERO),
        "delivered": sum(is_delivered(order) for order in confirmed),
        "status": _status(confirmed, today),
        "mix": {"total": len(confirmed),
                "new": {"orders": len(new), "revenue": money_sums(new),
                        "share": share(len(new), len(confirmed))},
                "repeat": {"orders": len(repeat), "revenue": money_sums(repeat),
                           "share": share(len(repeat), len(confirmed))}},
        "spend": spend,
        "conversion": kpi_rates.Rate(len(new), len(own), cfg.target_conversion),
        "repeat_rate": kpi_rates.repeat_rate(history, cfg.target_repeat),
        "weeks": kpi_rates.weekly(history, leads_by_day, zone=str(tz), today=today,
                                  conversion_target=cfg.target_conversion,
                                  repeat_target=cfg.target_repeat),
        "rnr": _run_rate(paid, first, last, today, cfg, tz),
        "cuisines": _cuisines(confirmed, menu),
        "days": days[paged.offset:paged.offset + paged.size], "days_page": paged,
        "all_days": days,
        "day_steps": DAY_STEPS,
        "day_totals": {
            "leads": len(leads), "booked": sum(d["row"].booked for d in days),
            "delivered": sum(d["row"].delivered for d in days),
            "revenue": sum((d["row"].revenue for d in days), ZERO),
            "steps": {step: sum(lead.reached(step) for lead in leads) for step in DAY_STEPS}},
        "undated": sum(1 for o in confirmed if by == "event" and o.event_date is None),
        "funnels": {"new": _funnel([lead for lead in own if not lead.returning]),
                    "again": _funnel([lead for lead in own if lead.returning]),
                    "uploaded": _funnel([lead for lead in leads if lead.uploaded])},
    }
