"""Leads uploaded from a CSV (Leads tab > Upload CSV): the missing leads the
client has elsewhere, added without the tech team.

The file takes the Leads tab's own Download CSV columns - Name, WhatsApp,
Email, Goal, Source, Source detail - and only WhatsApp is needed. A number
already in SFT is left exactly as it is (it is never overwritten or messaged
again); a row without a usable number is reported by its line.

Each new lead starts at New with its first follow-up due straight away (and
without the "new lead never answered" team task, since it never wrote): the
nudge job (app/sft/nudges.py, every 5 minutes, 200 leads a pass) sends it the
first follow-up template, then the later ones on the usual schedule. Every
rule the bot's own leads follow applies - SFT off or in test mode (only the
test numbers), quiet hours, the Nudges page's switches, an unapproved
template, a lead who opts out.
"""

from __future__ import annotations

from datetime import timedelta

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
    "name": ("Name", "Full name", "Customer name"),
    "email": ("Email", "Email address", "E-mail"),
    "goal": ("Goal",),
    "source": ("Source",),
    "source_detail": ("Source detail", "Campaign", "Notes"),
}
# The goal as the Download CSV writes it, or its key.
GOALS = {**{label.lower(): k for k, label in c.GOALS.items()}, **{k: k for k in c.GOALS}}


async def import_leads(session: AsyncSession, cfg: SftConfig, rows: list[tuple[int, dict]], *,
                       country_code: str, filename: str, by: str,
                       source: str | None = None, ad_id: str | None = None) -> uploads.Report:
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
    existing = set((await session.execute(
        select(SftLead.whatsapp_number).where(SftLead.whatsapp_number.in_(list(numbers))))).scalars())
    # Due now: the follow-up waits from the lead's last activity.
    due = leads.now() - timedelta(hours=(cfg.followup_hours or [0])[0])
    detail = f"{filename or 'CSV'}, by {by}"[:200]
    for number, (line, row) in numbers.items():
        if number in existing:
            report.existing += 1
            continue
        named = row.get("source", "").strip()
        lead_source = source or (
            SOURCE if not named or named == "WhatsApp" else f"{SOURCE}: {named}"[:60])
        try:
            # One row at a time: a number that arrived since the check above
            # (a WhatsApp message, another upload) is counted, not a failure.
            async with session.begin_nested():
                lead = await leads.create(
                    session, number, profile_name=row.get("name") or None,
                    source=lead_source, ad_id=ad_id,
                    source_detail=row.get("source_detail") or detail)
                await session.flush()
        except IntegrityError:
            report.existing += 1
            continue
        lead.name = (row.get("name") or "").strip()[:120] or None
        lead.email = (row.get("email") or "").strip()[:255] or None
        lead.goal = GOALS.get((row.get("goal") or "").strip().lower())
        lead.last_activity_at = due
        # Not a team task for "a new lead who never answered": an uploaded lead
        # has not written yet. The team still gets it after the last follow-up.
        lead.attention_raised = [*(lead.attention_raised or []), c.NEW]
        await leads.event(session, lead, "note",
                          (f"Clicked {filename}, which {by} marked as an SFT ad"
                           if source else f"Uploaded from {detail} (line {line})")
                          + ": the first follow-up goes with the next nudge run")
        report.added += 1
    await session.flush()
    log.info("sft_leads_uploaded", added=report.added, existing=report.existing,
             skipped=len(report.skipped), by=by)
    return report
