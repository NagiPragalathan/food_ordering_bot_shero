"""Leads uploaded from a CSV (Leads tab > Upload CSV): the missing leads the
client has elsewhere, added without the tech team.

The file takes the Leads tab's own Download CSV columns - Name, WhatsApp,
Email, Goal, Source, Source detail - and only WhatsApp is needed. A number
already in SFT is left as it is (never overwritten or messaged again), except
that a missing name is filled in from the file; a row without a usable number
is reported by its line.

A "Lead date" column (also Date, Created, Created time, Event Time) is when
the lead really came in: the reports count the lead on that day, not on the
day of the upload. Times without a zone are read in the zone the upload form
names (New York or India); a date that cannot be read, or is in the future,
is left out and listed in the report.

Each new lead starts at New with its first follow-up due straight away (and
without the "new lead never answered" team task, since it never wrote): the
nudge job (app/sft/nudges.py, every 5 minutes, 200 leads a pass) sends it the
first follow-up template, then the later ones on the usual schedule. Every
rule the bot's own leads follow applies - SFT off or in test mode (only the
test numbers), quiet hours, the Nudges page's switches, an unapproved
template, a lead who opts out.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import uploads
from app.core.logging import get_logger
from app.db.models import SftLead
from app.sft import content as c
from app.sft import leads
from app.sft.config import SftConfig

log = get_logger(__name__)

SOURCE = "Upload"
COLUMNS: dict[str, tuple[str, ...]] = {
    "whatsapp": ("WhatsApp", "WhatsApp number", "Phone", "Mobile", "Number", "Contact"),
    # "Name in sheet" is the blast report's (SFT-blast-report.csv, 15 Dec: 837
    # leads went in nameless because no column here matched it).
    "name": ("Name", "Full name", "Customer name", "Name in sheet", "Contact name", "Lead name",
             "Profile name", "WhatsApp name"),
    # Used only when there is no full name: joined as "First Last".
    "first_name": ("First name", "Greeted as"),
    "last_name": ("Last name", "Surname"),
    "email": ("Email", "Email address", "E-mail"),
    "goal": ("Goal",),
    "source": ("Source",),
    "source_detail": ("Source detail", "Campaign", "Notes"),
    "lead_date": ("Lead date", "Came in", "Date", "Created", "Created time", "Created at", "Event Time"),
}
# The zones the upload form offers for times written without one.
ZONES = {"America/New_York": "New York time", "Asia/Kolkata": "India time"}
FORMATS = ("%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M:%S %p", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S",
           "%d/%m/%Y %I:%M %p", "%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M",
           "%m/%d/%Y %I:%M %p")
DATES = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y")


def row_name(row: dict) -> str | None:
    """The lead's name from a row: the full name, else first and last name joined."""
    name = (row.get("name") or "").strip()
    if not name:
        name = " ".join(p for p in ((row.get("first_name") or "").strip(),
                                    (row.get("last_name") or "").strip()) if p)
    return name[:120] or None


def lead_time(text: str, zone: str) -> datetime | None:
    """When a lead came in, from the file (UTC), or None if unreadable.
    A date alone is noon that day, so no zone moves it to another day."""
    text = (text or "").strip()
    if not text:
        return None
    tz = ZoneInfo(zone)
    try:
        # A bare 2026-11-20 is a date alone (noon below), not midnight.
        moment = None if len(text) <= 10 else datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        moment = None
    if moment is None:
        for fmt in FORMATS:
            try:
                moment = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if moment is None:
            for fmt in DATES:
                try:
                    moment = datetime.combine(datetime.strptime(text, fmt).date(), time(12))
                    break
                except ValueError:
                    continue
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    return moment.astimezone(timezone.utc)


# The goal as the Download CSV writes it, or its key.
GOALS = {**{label.lower(): k for k, label in c.GOALS.items()}, **{k: k for k in c.GOALS}}


async def import_leads(session: AsyncSession, cfg: SftConfig, rows: list[tuple[int, dict]], *,
                       country_code: str, filename: str, by: str,
                       source: str | None = None, ad_id: str | None = None,
                       zone: str | None = None) -> uploads.Report:
    """`source` and `ad_id` are for leads that are not from a file: the people
    who clicked an ad the team has just said is SFT's (app/sft/ad_clicks.py)."""
    report = uploads.Report()
    numbers = {}
    for line, row in rows:
        number = uploads.whatsapp(row.get("whatsapp", ""), country_code)
        if number is None:
            report.skipped.append((line, uploads.number_problem(row.get("whatsapp", ""))))
        elif number in numbers:
            report.skipped.append((line, f"the same number as line {numbers[number][0]}"))
        else:
            numbers[number] = (line, row)
    if not numbers:
        return report
    existing = {lead.whatsapp_number: lead for lead in (await session.execute(
        select(SftLead).where(SftLead.whatsapp_number.in_(list(numbers))))).scalars()}
    if not source and not any(row_name(row) for _, row in numbers.values()):
        # Said on screen: the leads still go in, but nameless.
        report.notes.append((1, "no name found: name the column \"Name\" to keep the names"))
    # Due now: the follow-up waits from the lead's last activity.
    due = leads.now() - timedelta(hours=(cfg.followup_hours or [0])[0])
    detail = f"{filename or 'CSV'}, by {by}"[:200]
    zone = zone if zone in ZONES else cfg.timezone
    for number, (line, row) in numbers.items():
        if number in existing:
            report.existing += 1
            # Only a missing name is filled in (an earlier upload without a
            # name column); anything else on a known lead stays as it is.
            known, name = existing[number], row_name(row)
            if name and not (known.name or "").strip():
                known.name = name
                report.filled += 1
            continue
        named = row.get("source", "").strip()
        lead_source = source or (
            SOURCE if not named or named == "WhatsApp" else f"{SOURCE}: {named}"[:60])
        try:
            # One row at a time: a number that arrived since the check above
            # (a WhatsApp message, another upload) is counted, not a failure.
            async with session.begin_nested():
                lead = await leads.create(
                    session, number, profile_name=row_name(row),
                    source=lead_source, ad_id=ad_id,
                    source_detail=row.get("source_detail") or detail)
                await session.flush()
        except IntegrityError:
            report.existing += 1
            continue
        lead.name = row_name(row)
        lead.email = (row.get("email") or "").strip()[:255] or None
        lead.goal = GOALS.get((row.get("goal") or "").strip().lower())
        lead.last_activity_at = due
        # Not a team task for "a new lead who never answered": an uploaded lead
        # has not written yet. The team still gets it after the last follow-up.
        lead.attention_raised = [*(lead.attention_raised or []), c.NEW]
        came = (row.get("lead_date") or "").strip()
        if came:
            moment = lead_time(came, zone)
            if moment is None:
                report.notes.append((line, f"lead date {came[:30]!r} not read: dated today"))
            elif moment > leads.now():
                report.notes.append((line, f"lead date {came[:30]!r} is in the future: dated today"))
            else:
                # The reports count the lead on the day it really came in.
                lead.created_at = moment
                lead.stage_times = {**(lead.stage_times or {}), c.NEW: moment.isoformat()}
        await leads.event(session, lead, "note",
                          (f"Clicked {filename}, which {by} marked as an SFT ad"
                           if source else f"Uploaded from {detail} (line {line})")
                          + ": the first follow-up goes with the next nudge run")
        report.added += 1
    await session.flush()
    log.info("sft_leads_uploaded", added=report.added, existing=report.existing,
             names_filled=report.filled, skipped=len(report.skipped), by=by)
    return report
