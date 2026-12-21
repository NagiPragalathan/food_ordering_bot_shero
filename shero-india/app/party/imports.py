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
from app.db.models import Customer, PartyOrder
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
DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y",
                "%d/%m/%y", "%d-%m-%y", "%d.%m.%y")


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


async def _add(session: AsyncSession, number: str, row: dict, *, line: int, detail: str,
               due: datetime, today: date) -> list[str]:
    """One new lead; returns what the team should check on it."""
    checks = []
    source = (row.get("source") or "").strip()
    order = await orders.create(
        session, number, source=f"{SOURCE}: {source}"[:60] if source else SOURCE)
    order.customer_name = (row.get("name") or "").strip()[:120] or order.customer_name
    order.email = (row.get("email") or "").strip()[:255] or order.email
    order.event_type = (row.get("event_type") or "").strip()[:60] or None
    raw_date = (row.get("event_date") or "").strip()
    order.event_date = _date(raw_date)
    if raw_date and order.event_date is None:
        checks.append(f"event date {raw_date[:20]!r} not read (the party page asks)")
    elif order.event_date is not None and order.event_date < today:
        checks.append(f"event date {order.event_date:%d %b %Y} is already past")
    raw_guests = (row.get("guests") or "").strip()
    order.guest_count = _guests(raw_guests)
    if raw_guests and order.guest_count is None:
        checks.append(f"guest count {raw_guests[:20]!r} not read")
    order.address = (row.get("address") or "").strip()[:400] or None
    order.postal_code = (row.get("postal_code") or "").strip()[:12] or None
    await orders.move(session, order, c.LINK_SENT, f"uploaded from {detail} (line {line})")
    order.last_activity_at = due
    await session.flush()
    return checks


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
    # Said STOP to the business's messages: never messaged from an upload.
    stopped = set((await session.execute(
        select(Customer.whatsapp_number).where(Customer.whatsapp_number.in_(list(numbers)),
                                               Customer.nudges_opted_out_at.is_not(None))
    )).scalars())
    today = orders.now().date()
    # Due now: a reminder waits from the lead's last activity.
    due = orders.now() - timedelta(hours=(cfg.nudge_hours.get(RULE) or [0])[0])
    detail = f"{filename or 'CSV'}, by {by}"[:200]
    for number, (line, row) in numbers.items():
        if number in existing:
            report.existing += 1
            continue
        if number in stopped:
            report.skipped.append((line, "this number said STOP to our messages"))
            continue
        try:
            # Each row on its own: one that fails is reported, the rest still go in.
            async with session.begin_nested():
                checks = await _add(session, number, row, line=line, detail=detail, due=due,
                                    today=today)
        except Exception as exc:  # noqa: BLE001 - one row never loses the others
            log.error("party_upload_row_failed", line=line, error=str(exc))
            report.skipped.append((line, "could not be added; try it again or add it by hand"))
            continue
        report.notes += [(line, why) for why in checks]
        report.added += 1
    await session.flush()
    log.info("party_leads_uploaded", added=report.added, existing=report.existing,
             skipped=len(report.skipped), by=by)
    return report
