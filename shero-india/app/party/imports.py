"""Party leads uploaded from a CSV (Orders tab > Upload CSV): enquiries the
client has elsewhere, added without the tech team.

Columns, by the Orders tab's own CSV names: WhatsApp number (needed), Customer
name, Email, Event type, Event date, Guest count, Delivery address, PIN code.
A number that already has a party order is left exactly as it is (never
overwritten or messaged again); a row without a usable number is reported by
its line. A value that cannot be read (a date, a guest count) is left empty for
the party page to ask.

Each new lead starts at "Party link sent" with its first event-details reminder
due straight away: the nudge job (nudges.py, every few minutes) sends it. The
lead has never written, so WhatsApp takes only an approved template: the one
the Nudges tab chose for event-details reminder 1, carrying the party page
link. Then reminder 2 and the executive hand-over on the usual timings. Every
rule the bot's own leads follow applies - Party Orders off or in test mode
(only the test numbers), the follow-ups switch, the sending hours, an
unapproved template (recorded on the timeline as not sent), STOP.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import uploads
from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.party import content as c
from app.party import orders
from app.party.config import PartyConfig

log = get_logger(__name__)

SOURCE = "Upload"
RULE = "details"            # c.NUDGE_STAGES[c.LINK_SENT]
COLUMNS: dict[str, tuple[str, ...]] = {
    "whatsapp": ("WhatsApp number", "WhatsApp", "Phone", "Mobile", "Number", "Contact"),
    "name": ("Customer name", "Name", "Full name"),
    "email": ("Email", "Email address", "E-mail"),
    "event_type": ("Event type", "Event", "Occasion"),
    "event_date": ("Event date", "Date"),
    "guests": ("Guest count", "Guests", "Pax"),
    "address": ("Delivery address", "Address"),
    "postal_code": ("PIN code", "PIN", "Pincode", "Postal code"),
    "source": ("Source", "Lead source"),
}
DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y")


def first_template(cfg: PartyConfig) -> str:
    """What reaches an uploaded lead first: event-details reminder 1's template."""
    return cfg.template_for(RULE, 1)


def _date(raw: str) -> date | None:
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime((raw or "").strip(), fmt).date()
        except ValueError:
            continue
    return None


def _guests(raw: str) -> int | None:
    # The first number in the cell: "50-60" is 50 guests, "120.0" is 120.
    value = ""
    for ch in (raw or "").replace(",", ""):
        if ch.isdigit():
            value += ch
        elif value:
            break
    return int(value) if value and 0 < int(value) < 100000 else None


async def import_leads(session: AsyncSession, cfg: PartyConfig, rows: list[tuple[int, dict]], *,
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
    existing = set((await session.execute(
        select(PartyOrder.whatsapp_number).where(PartyOrder.whatsapp_number.in_(list(numbers)))
    )).scalars())
    # Due now: a reminder waits from the lead's last activity.
    due = orders.now() - timedelta(hours=(cfg.nudge_hours.get(RULE) or [0])[0])
    detail = f"{filename or 'CSV'}, by {by}"[:200]
    for number, (line, row) in numbers.items():
        if number in existing:
            report.existing += 1
            continue
        source = (row.get("source") or "").strip()
        order = await orders.create(
            session, number, source=f"{SOURCE}: {source}"[:60] if source else SOURCE)
        order.customer_name = (row.get("name") or "").strip()[:120] or order.customer_name
        order.email = (row.get("email") or "").strip()[:255] or order.email
        order.event_type = (row.get("event_type") or "").strip()[:60] or None
        order.event_date = _date(row.get("event_date", ""))
        order.guest_count = _guests(row.get("guests", ""))
        order.address = (row.get("address") or "").strip()[:400] or None
        order.postal_code = (row.get("postal_code") or "").strip()[:12] or None
        await orders.move(session, order, c.LINK_SENT, f"uploaded from {detail} (line {line})")
        order.last_activity_at = due
        report.added += 1
    await session.flush()
    log.info("party_leads_uploaded", added=report.added, existing=report.existing,
             skipped=len(report.skipped), by=by)
    return report
