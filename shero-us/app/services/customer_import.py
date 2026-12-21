"""Customers uploaded from a CSV (Customers > Upload CSV), for SMO US and SMO
India alike: leads the client has elsewhere, added without the tech team.

Columns: WhatsApp (needed), Name, Email, Address, ZIP / PIN code, Source.
A number already a customer is left as it is (never overwritten or messaged
again), except that a missing name is filled in from the file; a row without
a usable number is reported by its line. Names are read as SFT's upload
reads them (uploads.NAME_COLUMNS: a blast report's "Name in sheet" too).

Each new customer starts at New Enquiry, source "Upload". When the Nudges
page's New Enquiry rule is on, they enter the stage as if its wait had just
passed, so the nudge job (every 5 minutes) sends the rule's template on its
next run, then the No response follow-ups as for anyone else. Every nudge
rule applies: send hours, a customer who replies STOP, Zoho's own stage.
With the rule off, they are added and nothing is sent.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import uploads
from app.core import tenants
from app.core.logging import get_logger
from app.db.models import Customer, LeadStage
from app.services.nudges import config as nudge_config

log = get_logger(__name__)

SOURCE = "Upload"
COLUMNS: dict[str, tuple[str, ...]] = {
    "whatsapp": ("WhatsApp", "WhatsApp number", "Phone", "Mobile", "Number", "Contact"),
    **uploads.NAME_COLUMNS,
    "email": ("Email", "Email address", "E-mail"),
    "address": ("Address", "Delivery address", "Street"),
    "postal_code": ("ZIP", "ZIP code", "PIN", "PIN code", "Pincode", "Postal code"),
    "source": ("Source", "Lead source"),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def default_country_code() -> str:
    return "91" if tenants.current().key == tenants.DST.key else "1"


async def first_message_on(session: AsyncSession) -> tuple[bool, int]:
    """Is the New Enquiry rule on, and its wait in hours."""
    rule = (await nudge_config.load(session)).rule(str(LeadStage.NEW_ENQUIRY))
    return (bool(rule and rule.active), rule.wait_hours if rule else 0)


async def import_customers(session: AsyncSession, rows: list[tuple[int, dict]], *,
                           country_code: str, filename: str, by: str) -> uploads.Report:
    report = uploads.Report()
    numbers: dict[str, tuple[int, dict]] = {}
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
    existing = {customer.whatsapp_number: customer for customer in (await session.execute(
        select(Customer).where(Customer.whatsapp_number.in_(list(numbers))))).scalars()}
    if not any(uploads.row_name(row) for _, row in numbers.values()):
        # Said on screen: the customers still go in, but nameless.
        report.notes.append((1, uploads.NO_NAME))
    now = _now()
    on, wait = await first_message_on(session)
    # Due on the next run: entered the stage as long ago as the rule waits.
    entered = now - timedelta(hours=wait) if on else now
    for number, (line, row) in numbers.items():
        if number in existing:
            report.existing += 1
            # Only a missing name is filled in; nothing else on a known
            # customer changes, and nothing is sent.
            known, name = existing[number], uploads.row_name(row, 160)
            if name and not (known.name or "").strip():
                known.name = name
                report.filled += 1
            continue
        source = (row.get("source") or "").strip()
        customer = Customer(
            whatsapp_number=number,
            name=uploads.row_name(row, 160),
            email=(row.get("email") or "").strip()[:255] or None,
            address_line1=(row.get("address") or "").strip()[:255] or None,
            postal_code=(row.get("postal_code") or "").strip()[:20] or None,
            lead_source=(f"{SOURCE}: {source}" if source else SOURCE)[:80],
            referral_payload={"upload": {"file": filename[:80], "line": line, "by": by[:120]}},
            lead_stage=LeadStage.NEW_ENQUIRY,
            stage_timestamps={str(LeadStage.NEW_ENQUIRY): entered.isoformat()},
        )
        try:
            # One row at a time: a number that arrived since the check above
            # (a WhatsApp message, another upload) is counted, not a failure.
            async with session.begin_nested():
                session.add(customer)
                await session.flush()
        except IntegrityError:
            report.existing += 1
            continue
        report.added += 1
    await session.flush()
    log.info("customers_uploaded", business=tenants.current().key, added=report.added,
             existing=report.existing, names_filled=report.filled, skipped=len(report.skipped),
             by=by)
    return report
