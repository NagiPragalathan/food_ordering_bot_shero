"""Shero Food Training, read-only, for the integration API (/api/v1/sft/...):
what the SFT admin pages show, as data. Behind Shero US's own X-Api-Key
(app/api/routes/integration.py) and on Shero US only: SFT is its course bot.

    GET /api/v1/sft/overview        leads, enrollments, revenue, funnel, rates, sources
    GET /api/v1/sft/leads           the Leads list (stage, source, search, dates, paid)
    GET /api/v1/sft/leads/{ref}     one lead (id or WhatsApp number) with its timeline
    GET /api/v1/sft/nudges/report   follow-ups sent, and who replied or paid after

The same numbers as the pages: the same functions build them (analytics.py,
nudge_report.py, admin._lead_filters). Test-chat leads are left out, as on
the pages. Nothing here writes or sends.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.integration import MAX_LIMIT, page, require_api_key, start_at, when
from app.core import tenants
from app.core.config import settings
from app.db.models import SftEvent, SftLead
from app.db.session import get_session
from app.sft import analytics, config, nudge_report, periods
from app.sft import content as c
from app.sft import leads as lead_store
from app.sft.admin import _lead_filters


def us_only() -> None:
    if not tenants.current().is_default:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")


router = APIRouter(prefix="/api/v1/sft", tags=["integration"],
                   dependencies=[Depends(require_api_key), Depends(us_only)])

BY = {"lead": periods.LEAD, "converted": periods.CONVERTED}
TIMELINE = 60


def _money(value) -> str | None:
    return None if value is None else f"{value:.2f}"


async def _range(session: AsyncSession, key: str | None, start: str | None, end: str | None,
                 default: str = "30") -> periods.Range:
    return periods.resolve(key, start, end, tz=settings.report_timezone, default=default)


def _dates(rng: periods.Range) -> dict:
    return {"range": rng.key, "label": rng.label, "timezone": rng.tz,
            "from": rng.first.isoformat() if rng.first else None,
            "to": rng.last.isoformat() if rng.last else None}


def _lead(lead: SftLead) -> dict:
    return {
        "id": str(lead.id), "name": lead.name or lead.profile_name, "whatsapp": lead.whatsapp_number,
        "email": lead.email, "stage": c.STAGES.get(lead.stage, lead.stage),
        "goal": c.GOALS.get(lead.goal or ""), "source": lead.source,
        "source_detail": lead.source_detail, "came_in_at": when(lead.created_at),
        "last_activity_at": when(lead.last_activity_at),
        "with_team": lead.with_team, "needs_the_team": lead.needs_attention,
        "needs_the_team_reason": lead.attention_reason if lead.needs_attention else None,
        "opted_out": lead.opted_out, "lost_reason": lead.lost_reason,
        "follow_ups_sent": lead.followups_sent,
        "payment_link_sent_at": when(lead.link_sent_at),
        "payment_link_opened_at": when(lead.link_clicked_at),
        "paid_at": when(lead.paid_at), "amount_paid": _money(lead.amount_paid),
        "currency": (lead.currency or "").upper() or None, "test_payment": lead.test_payment,
        "offer_code": lead.offer_code,
    }


@router.get("/overview")
async def overview(date_range: str | None = Query(None, alias="range"),
                   start: str | None = Query(None, alias="from"),
                   end: str | None = Query(None, alias="to"), by: str = "converted",
                   session: AsyncSession = Depends(get_session)) -> dict:
    """The Overview page's numbers. `range`: today, yesterday, 7, 30, 90,
    month, last_month, all, or custom with from/to (YYYY-MM-DD). `by`:
    converted (each step on the day it happened) or lead (the leads who came
    in during the range)."""
    cfg = await config.load(session)
    rng = await _range(session, date_range, start, end)
    basis = BY.get(by, periods.CONVERTED)
    report = await analytics.report(session, rng, cfg.money, by=basis)
    return {"data": {
        **_dates(rng), "counted_by": "converted" if basis == periods.CONVERTED else "lead",
        "leads": report.leads, "enrolled": report.paid, "revenue": report.revenue,
        "offers_used": report.offers_used, "with_team": report.with_team,
        "needs_the_team": report.needs_attention,
        "funnel": [{"stage": name, "reached": count} for name, count in report.funnel],
        "now_at": [{"stage": name, "leads": count} for name, count in report.now_at],
        "rates": [{"name": r.label, "part": r.part, "of": r.whole, "percent": r.percent,
                   "meaning": r.hint} for r in report.rates],
        "sources": [{"source": s["source"], "leads": s["leads"], "brochure": s["brochure"],
                     "links": s["links"], "enrolled": s["paid"], "conversion": s["rate"]}
                    for s in report.sources],
        "goals": [{"goal": name, "leads": count} for name, count in report.goals],
        "lost_reasons": [{"reason": name, "leads": count} for name, count in report.lost_reasons],
        "daily": [{"day": day.isoformat(), "leads": came, "enrolled": paid}
                  for day, came, paid in report.daily],
    }}


@router.get("/leads")
async def leads(stage: str | None = None, source: str | None = None, q: str | None = None,
                view: str | None = None, paid: bool | None = None,
                date_range: str | None = Query(None, alias="range"),
                start: str | None = Query(None, alias="from"),
                end: str | None = Query(None, alias="to"), by: str = "lead",
                limit: int = Query(100, ge=1, le=MAX_LIMIT), offset: int = Query(0, ge=0),
                cursor: str | None = None,
                session: AsyncSession = Depends(get_session)) -> dict:
    """The Leads list, newest first. `stage`: a stage's key (new, contacted,
    interested, brochure_sent, questions, payment_pending, enrolled, nurture,
    lost). `view`: attention (needs the team) or team (with the team).
    `range`/`from`/`to` as /overview (default: all time); `by` lead (came in
    during the range) or converted (paid in it)."""
    rng = await _range(session, date_range, start, end, default="all")
    chosen = stage if stage in c.STAGES else (view if view in ("attention", "team") else "")
    dialect = session.bind.dialect.name if session.bind is not None else "sqlite"
    where = _lead_filters(rng, chosen, q or "", source or "", BY.get(by, periods.LEAD), "", dialect)
    if paid is True:
        where += [SftLead.paid_at.is_not(None), SftLead.test_payment.is_(False)]
    elif paid is False:
        where.append(SftLead.paid_at.is_(None))
    total = await session.scalar(select(func.count()).select_from(SftLead).where(*where)) or 0
    begin = start_at(offset, cursor)
    rows = (await session.execute(
        select(SftLead).where(*where).order_by(SftLead.created_at.desc(), SftLead.id)
        .offset(begin).limit(limit))).scalars().all()
    return {**page([_lead(r) for r in rows], total, limit, begin), **_dates(rng)}


@router.get("/leads/{ref}")
async def lead(ref: str, session: AsyncSession = Depends(get_session)) -> dict:
    """One lead, by id or WhatsApp number, with its latest timeline: stage
    moves, what the bot sent, what the lead wrote, follow-ups, team tasks."""
    found = None
    try:
        found = await session.get(SftLead, uuid.UUID(ref.strip()))
    except ValueError:
        digits = lead_store.digits(ref)
        if digits:
            found = await lead_store.get(session, digits)
    if found is None or found.source == analytics.TEST_SOURCE:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such SFT lead.")
    events = (await session.execute(
        select(SftEvent).where(SftEvent.lead_id == found.id)
        .order_by(SftEvent.at.desc()).limit(TIMELINE))).scalars().all()
    return {"data": {
        **_lead(found),
        "stage_times": {c.STAGES.get(k, k): v for k, v in (found.stage_times or {}).items()},
        "timeline": [{"at": when(e.at), "kind": e.kind, "stage": c.STAGES.get(e.stage or "", e.stage),
                      "text": e.detail} for e in reversed(events)],
    }}


@router.get("/nudges/report")
async def nudges_report(date_range: str | None = Query(None, alias="range"),
                        start: str | None = Query(None, alias="from"),
                        end: str | None = Query(None, alias="to"),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """The Nudges report: per stage and per message, what was sent, what
    failed, and how many leads replied or paid afterwards."""
    rng = await _range(session, date_range, start, end)
    report = await nudge_report.build(session, rng.where(SftEvent.at))

    def row(r) -> dict:
        return {"name": r.name, "sent": r.sent, "not_sent": r.failed, "skipped": r.skipped,
                "leads_messaged": r.leads, "replied_after": len(r.replied),
                "replied_percent": r.replied_percent, "paid_after": len(r.paid),
                "paid_percent": r.paid_percent}

    return {"data": {**_dates(rng), "total": row(report.total),
                     "by_stage": [row(r) for r in report.stages],
                     "by_message": [row(r) for r in report.messages]}}
