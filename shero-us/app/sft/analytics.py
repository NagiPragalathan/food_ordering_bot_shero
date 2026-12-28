"""The SFT numbers the admin page shows (the KPI list in the journey design).

Counted by lead (?by=lead): from the leads that came in during the chosen
date range (created_at), so every rate compares like with like: of the leads
who came in, how many got how far. Counted by conversion (?by=converted, the
default): the funnel and the payment rates count each step on the day it
happened. The daily chart counts leads by the day they came in and
enrollments by the day they paid, either way.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SftEvent, SftLead
from app.sft import content as c
from app.sft.periods import CONVERTED, LEAD, Range, when

TEST_SOURCE = "Test chat"


# "ad" as a word: "Upload" itself has the letters (17 Dec 2026: an 837-number
# blast list counted as ad leads, and cost per lead with it).
AD_WORD = re.compile(r"\bad\b", re.IGNORECASE)


def from_ad(lead: SftLead) -> bool:
    """A lead a Meta ad brought: clicked through (Meta Ad) or filled an ad's
    lead form and was uploaded ("Upload: Facebook ad")."""
    source = lead.source or ""
    return source == "Meta Ad" or (source.startswith("Upload") and bool(AD_WORD.search(source)))


def uploaded_list(lead: SftLead) -> bool:
    """Someone added from an uploaded list who did not come from an ad's lead
    form (a blast list): not a lead, as on SMO's dashboards (owner, 16-17 Dec
    2026). Kept in the Leads list; counted apart as uploaded."""
    return (lead.source or "").startswith("Upload") and not from_ad(lead)


def passed_through(stage: str) -> tuple[str, ...]:
    """The stages whose stamp means a lead got to `stage`: itself and every
    later funnel step. A lead can go past a step without stopping at it (from
    the brochure straight to paying, no question asked), so the funnel counts
    them at Questions too and never goes up from one step to the next."""
    return c.FUNNEL[c.FUNNEL.index(stage):] if stage in c.FUNNEL else (stage,)


def reached_at(lead: SftLead, stage: str) -> str | None:
    """When the lead got to `stage` (ISO text), or None: its own stamp, else
    the first later step's - the moment they went past it. A test payment's
    Enrolled stamp counts for nothing. The Leads list's `reached=` filter
    (sft/admin.py) is the same rule in SQL."""
    times = lead.stage_times or {}
    for step in passed_through(stage):
        if times.get(step) and not (step == c.ENROLLED and lead.test_payment):
            return times[step]
    return None


@dataclass
class Rate:
    label: str
    part: int
    whole: int
    hint: str = ""

    @property
    def percent(self) -> str:
        return f"{100 * self.part / self.whole:.0f}%" if self.whole else "-"


@dataclass
class Report:
    leads: int = 0
    rates: list[Rate] = field(default_factory=list)
    funnel: list[tuple[str, int]] = field(default_factory=list)       # reached each stage
    now_at: list[tuple[str, int]] = field(default_factory=list)       # sitting at each stage
    sources: list[dict] = field(default_factory=list)
    goals: list[tuple[str, int]] = field(default_factory=list)
    lost_reasons: list[tuple[str, int]] = field(default_factory=list)
    team_minutes: int | None = None
    recovered: Rate | None = None
    revenue: str = "-"
    revenue_amount: Decimal = Decimal(0)     # the same, as a number (ROAS)
    with_team: int = 0
    needs_attention: int = 0
    # Added from an uploaded list in these dates (uploaded_list): not leads.
    uploaded: int = 0
    # How far those got: the funnel's stages, whenever each was reached.
    uploaded_funnel: list[tuple[str, int]] = field(default_factory=list)
    paid: int = 0
    # (day, leads who came in, enrollments paid) for the chart.
    daily: list[tuple[date, int, int]] = field(default_factory=list)
    offers_used: int = 0
    goals_paid: dict = field(default_factory=dict)
    # Leads from a Meta ad, clicked or from an ad's lead form (uploaded): what
    # the ad spend bought, so cost per lead divides by these.
    ad_leads: int = 0


async def report(session: AsyncSession, rng: Range, money=None, by: str = LEAD) -> Report:
    """`by` is what a bounded range counts by: LEAD (the leads who came in
    during it, and how far they got) or CONVERTED (each step on the day it
    happened, so a lead from last month who paid today counts today)."""
    money = money or (lambda amount: f"${Decimal(amount or 0):,.2f}".removesuffix(".00"))
    by_event = by == CONVERTED and (rng.start is not None or rng.end is not None)
    query = select(SftLead).where(SftLead.source != TEST_SOURCE, *rng.where(SftLead.created_at))
    everyone = (await session.execute(query)).scalars().all()
    rows = [r for r in everyone if not uploaded_list(r)]
    out = Report(leads=len(rows), uploaded=len(everyone) - len(rows))
    out.ad_leads = sum(1 for r in rows if from_ad(r))
    listed = [r for r in everyone if uploaded_list(r)]
    out.uploaded_funnel = [(c.STAGES[s], sum(1 for r in listed if reached_at(r, s)))
                           for s in c.FUNNEL]
    paid_query = select(SftLead).where(SftLead.source != TEST_SOURCE,
                                       SftLead.paid_at.is_not(None), *rng.where(SftLead.paid_at))
    paid_in_range = (await session.execute(paid_query)).scalars().all()
    days = rng.days(earliest=min((rng.day_of(r.created_at) for r in rows), default=None))
    came = Counter(rng.day_of(r.created_at) for r in rows)
    # Test payments (Test mode's no-charge checkout) are in no figure: the
    # Enrolled card, the chart, the funnel and the rates all count real ones.
    real = [r for r in paid_in_range if not r.test_payment]
    enrolled = Counter(rng.day_of(r.paid_at) for r in real)
    out.daily = [(d, came.get(d, 0), enrolled.get(d, 0)) for d in days]
    out.paid = len(real)
    out.revenue_amount = sum((Decimal(r.amount_paid or 0) for r in real), Decimal(0))
    out.revenue = money(out.revenue_amount)
    out.offers_used = sum(1 for r in real if r.offer_id)
    if not rows and not by_event:
        out.now_at = [(c.STAGES[s], 0) for s in c.STAGES]
        out.funnel = [(c.STAGES[s], 0) for s in c.FUNNEL]
        return out

    def got(stage: str) -> int:
        return sum(1 for r in rows if reached_at(r, stage))

    # The top rates count a step as the funnel does (reached_at): a lead who
    # went past it without stopping got there too, so a rate's figures are
    # the funnel's own and the two never disagree.
    contacted = got(c.CONTACTED)
    interested = got(c.INTERESTED)
    had_brochure = [r for r in rows if reached_at(r, c.BROCHURE_SENT)]
    brochure = len(had_brochure)
    after_brochure = sum(1 for r in had_brochure if (
        reached_at(r, c.QUESTIONS) or set(r.stage_times or {}) & {c.NURTURE, c.LOST}
        or r.with_team or r.question))
    links = sum(1 for r in rows if r.link_sent_at)
    clicked = sum(1 for r in rows if r.link_clicked_at)
    paid_all = [r for r in rows if r.paid_at and not r.test_payment]
    accessed = sum(1 for r in paid_all if r.access_confirmed_at)

    out.rates = [
        Rate("Lead to contact", contacted, len(rows), "answered the welcome"),
        Rate("Interest captured", interested, len(rows), "chose a goal or went past it"),
        Rate("Brochure engagement", after_brochure, brochure,
             "of those who got the brochure (or went past it), answered after it"),
        Rate("Payment link opened", clicked, links, "of the links sent"),
        Rate("Link to paid", len(paid_all), links, "of the links sent"),
        Rate("Overall conversion", len(paid_all), len(rows), "leads who enrolled"),
        Rate("Course access", accessed, len(paid_all), "said they opened the course"),
    ]
    out.funnel = [(c.STAGES[s], got(s)) for s in c.FUNNEL]
    counts = Counter(r.stage for r in rows)
    out.now_at = [(c.STAGES[s], counts.get(s, 0)) for s in c.STAGES]
    out.goals = [(c.GOALS[g], sum(1 for r in rows if r.goal == g)) for g in c.GOALS]
    # Of each goal's leads, how many have paid (whenever).
    out.goals_paid = {c.GOALS[g]: sum(1 for r in paid_all if r.goal == g) for g in c.GOALS}
    out.lost_reasons = Counter(r.lost_reason for r in rows if r.lost_reason).most_common(6)
    out.with_team = sum(1 for r in rows if r.with_team)
    out.needs_attention = sum(1 for r in rows if r.needs_attention)

    by_source: dict[str, dict] = {}
    for r in rows:
        row = by_source.setdefault(r.source, {"source": r.source, "leads": 0, "brochure": 0,
                                              "links": 0, "paid": 0})
        row["leads"] += 1
        row["brochure"] += int(bool(reached_at(r, c.BROCHURE_SENT)))       # as the funnel
        row["links"] += int(bool(r.link_sent_at))
        row["paid"] += int(bool(r.paid_at) and not r.test_payment)
    for row in by_source.values():
        row["rate"] = f"{100 * row['paid'] / row['leads']:.0f}%" if row["leads"] else "-"
    out.sources = sorted(by_source.values(), key=lambda r: -r["leads"])

    ids = [r.id for r in rows]
    events = (await session.execute(
        select(SftEvent).where(SftEvent.lead_id.in_(ids),
                               SftEvent.kind.in_(("resolved", "followup", "attention", "stage")))
        .order_by(SftEvent.at))).scalars().all()
    minutes = [e.data.get("minutes") for e in events
               if e.kind == "resolved" and isinstance((e.data or {}).get("minutes"), int)
               and (e.data or {}).get("by") != "the bot"]
    out.team_minutes = int(sum(minutes) / len(minutes)) if minutes else None

    # Recovery: of the leads followed up (automatically or by the team), how
    # many moved forward afterwards.
    nudged: dict = {}
    moved: set = set()
    for e in events:
        if e.kind in ("followup", "attention"):
            nudged.setdefault(e.lead_id, e.at)
        elif e.kind == "stage" and e.lead_id in nudged and \
                (e.data or {}).get("to") in (c.INTERESTED, c.BROCHURE_SENT, c.QUESTIONS,
                                             c.PAYMENT_PENDING, c.ENROLLED):
            moved.add(e.lead_id)
    out.recovered = Rate("Recovered after a follow-up", len(moved), len(nudged),
                         "moved forward after a follow-up or the team")
    if by_event:
        await _count_by_event(session, rng, out, real)
    return out


async def _count_by_event(session: AsyncSession, rng: Range, out: Report, real: list) -> None:
    """Counting by conversion date: the funnel, goals and sources' enrollments
    by when each happened inside the range, whoever the lead is.

    A rate still compares like with like, so it can never pass 100%: the link
    rates follow the links sent in the range (how many of those were opened,
    how many paid, whenever), and Overall conversion and each source's
    Conversion stay on the leads who came in during it - as do the top of the
    funnel rates and "sitting at each stage"."""
    # Any lead with a step inside the range was updated at or after its start.
    pool = [r for r in (await session.execute(select(SftLead).where(
        SftLead.source != TEST_SOURCE,
        *([SftLead.updated_at >= rng.start] if rng.start is not None else []))
    )).scalars().all() if not uploaded_list(r)]

    def happened(lead: SftLead, stage: str) -> bool:
        return rng.has(when(reached_at(lead, stage)))

    out.funnel = [(c.STAGES[s], sum(1 for r in pool if happened(r, s))) for s in c.FUNNEL]
    sent = [r for r in pool if rng.has(r.link_sent_at)]
    opened = sum(1 for r in sent if r.link_clicked_at)
    paid = sum(1 for r in sent if r.paid_at and not r.test_payment)
    accessed = sum(1 for r in real if r.access_confirmed_at)
    swap = {
        "Payment link opened": Rate("Payment link opened", opened, len(sent),
                                    "of the links sent in these dates"),
        "Link to paid": Rate("Link to paid", paid, len(sent),
                             "of the links sent in these dates"),
        "Course access": Rate("Course access", accessed, len(real),
                              "of those who paid in these dates"),
    }
    out.rates = [swap.get(rate.label, rate) for rate in out.rates] or list(swap.values())
    by_source = {row["source"]: row for row in out.sources}
    for row in by_source.values():
        # Conversion: of this source's leads who came in, how many paid.
        row["rate"] = f"{100 * row['paid'] / row['leads']:.0f}%" if row["leads"] else "-"
        row["paid"] = 0
    for r in real:
        row = by_source.setdefault(r.source, {"source": r.source, "leads": 0, "brochure": 0,
                                              "links": 0, "paid": 0, "rate": "-"})
        row["paid"] += 1
    out.sources = sorted(by_source.values(), key=lambda r: (-r["leads"], -r["paid"]))
