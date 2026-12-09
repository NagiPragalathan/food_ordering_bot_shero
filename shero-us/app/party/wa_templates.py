"""The approved WhatsApp templates Party Orders sends once WhatsApp's 24-hour
window has closed: a stage's reminders, the Later check-in, and the updates
after payment (the Nudges tab picks which one goes where).

WhatsApp delivers an ordinary message only within 24 hours of the customer's
last one; after that only an approved template. Party Orders' own messages
(with their buttons and links) still go whenever the window is open, as
before; a template is the fallback that reaches them after it.

Only templates in the business's catalogue (`catalogue()`: India's number
or the US number) can be chosen: for each, what its {{1}}, {{2}}...
hold, filled per order when it is sent. A template is sent only when it is
approved on the business's own number and its live text still has exactly
those values; otherwise nothing goes and the order's timeline says why.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from app.core.logging import get_logger

log = get_logger(__name__)

# What a template's values can be, and how the Nudges tab names them.
FIELDS: dict[str, str] = {
    "name": "first name",
    "link": "their link (the party page; Pay Now for a quote or a payment)",
    "number": "the party order number",
    "kitchen": "the kitchen's name",
}

# Where a template may be used: a stage's reminders (content.NUDGE_RULES
# keys), the Later check-in, and the updates after payment (paid +
# content.FULFILMENT keys).
EARLY = frozenset({"details", "location", "menu", "cart"})
QUOTE, PAYMENT, LATER = "quote", "payment", "later"
UPDATES = ("paid", "allocated", "preparing", "packed", "dispatched", "delivered")


@dataclass(frozen=True)
class Known:
    values: tuple[str, ...]          # what {{1}}, {{2}}... hold (FIELDS keys)
    slots: frozenset[str]            # where it may be chosen


_ANY_REMINDER = EARLY | {QUOTE, PAYMENT, LATER}

# Approved on the Indian number (checked 2026-12-03), each with values a
# party order has. Templates with a link button, quick replies the party
# journey does not know, or values it cannot fill are left out.
CATALOGUE_IN: dict[str, Known] = {
    # "Hi {{1}}, just checking in — are you still planning your order with us?"
    "dst_rnr_1": Known(("name",), _ANY_REMINDER),
    # "Hi {{1}}, we'd love to help with your catering — let us know a good time to call."
    "dst_rnr_2": Known(("name",), _ANY_REMINDER),
    # "Hi {{1}}, last check-in from our side — reply anytime and we'll pick this back up."
    "dst_rnr_final": Known(("name",), _ANY_REMINDER),
    # "Hi {{1}}, your party order quotation is ready! Open the link ...: {{2}} ..."
    "dst_quotation_party": Known(("name", "link"), frozenset({QUOTE, PAYMENT})),
    # "Hi {{1}}, here's your revised quotation based on the changes you asked for: {{2}} ..."
    "dst_revised_quotation": Known(("name", "link"), frozenset({QUOTE, PAYMENT})),
    # "Hi {{1}}, any questions on the quotation we sent? Happy to walk you through it."
    "dst_quotation_followup": Known(("name",), frozenset({QUOTE, PAYMENT})),
    # "Dear Customer, Kindly confirm if the quoted rate is comfortable for you. ..."
    "price_confirmation": Known((), frozenset({QUOTE})),
    # "Hi {{1}}, let's complete your order. Here's a new payment link: {{2}}. Thank you!"
    "smo_payment_retry": Known(("name", "link"), frozenset({PAYMENT})),
    # "Hi {{1}}, your order is confirmed! We'll share delivery details closer to the date."
    "dst_order_confirmed": Known(("name",), frozenset({"paid"})),
    # "Good news! Your order #{{1}} is ready at {{2}} and will be on its way to you shortly."
    "dst_order_food_ready": Known(("number", "kitchen"), frozenset({"packed"})),
    # "Your order #{{1}} is on its way!"
    "dst_order_out_for_delivery": Known(("number",), frozenset({"dispatched"})),
    # "Hi {{1}}, your order is on the way! We'll let you know as soon as it's delivered."
    "dst_delivery_status": Known(("name",), frozenset({"dispatched"})),
    # "Your order #{{1}} has been delivered. Enjoy your meal!"
    "dst_order_delivered": Known(("number",), frozenset({"delivered"})),
}

# Approved on the US number (checked 2026-12-09). Its party templates
# (smo_us_party_intro/_reminder, party_order_us_*) have buttons or named
# {{name}} values, so they are left out; the two payment ones fit.
CATALOGUE_US: dict[str, Known] = {
    # "Hi {{1}}, let's complete your order. Here's a new payment link: {{2}}. Thank you!"
    "smo_us_payment_retry": Known(("name", "link"), frozenset({PAYMENT})),
    # "Hi {{1}}, your Shero Home Food order is one step away. Complete your payment
    # here: {{2}}. Thank you!"
    "smo_us_payment_reminder": Known(("name", "link"), frozenset({QUOTE, PAYMENT})),
}
# India's, under its old name (tests and older imports).
CATALOGUE = CATALOGUE_IN


def catalogue() -> dict[str, Known]:
    """The templates of the business being served: each number has its own."""
    from app.core.config import settings

    return CATALOGUE_US if (settings.country_code or "").upper() == "US" else CATALOGUE_IN


def choices(slot: str) -> list[str]:
    """The templates that may go in `slot`, in the catalogue's order."""
    return [name for name, known in catalogue().items() if slot in known.slots]


def fits(name: str | None, slot: str) -> bool:
    known = catalogue()
    return not name or (name in known and slot in known[name].slots)


# --- what is approved on the number --------------------------------------------------------
CACHE_SECONDS = 300
_live: dict[str, tuple[float, dict[str, dict]]] = {}
VARIABLE = re.compile(r"\{\{(\d+)\}\}")


def body_of(row: dict) -> str:
    for part in row.get("components") or []:
        if isinstance(part, dict) and str(part.get("type") or "").upper() == "BODY":
            return str(part.get("text") or "").strip()
    return str(row.get("bodyText") or row.get("body") or "").strip()


def _has_buttons(row: dict) -> bool:
    return any(isinstance(part, dict) and str(part.get("type") or "").upper() == "BUTTONS"
               and part.get("buttons") for part in row.get("components") or [])


async def live(*, fresh: bool = False) -> dict[str, dict] | None:
    """The catalogue's templates as they are on the business's own number:
    {name: {status, usable, body, problem}}. None when Gallabox can't be
    reached."""
    from app.core.config import settings
    from app.integrations.gallabox import template_admin, template_status

    channel = settings.gallabox_channel_id or ""
    cached = _live.get(channel)
    if not fresh and cached is not None and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    try:
        rows = await template_admin.list_templates()
        clock = await template_status.gallabox_now()
    except Exception as exc:  # noqa: BLE001 - unknown means not usable
        log.warning("party_templates_unavailable", error=str(exc))
        return None
    found: dict[str, dict] = {}
    ours = catalogue()
    for row in rows:
        name = str(row.get("name") or "")
        known = ours.get(name)
        if known is None:
            continue
        body = body_of(row)
        problem = ""
        if str(row.get("status") or "").lower() != "approved":
            problem = f"not approved on WhatsApp ({row.get('status') or 'unknown'})"
        elif sorted(set(VARIABLE.findall(body)), key=int) != [str(i + 1) for i in
                                                               range(len(known.values))]:
            problem = "its approved text no longer has the values Party Orders fills"
        elif _has_buttons(row):
            problem = "it now has buttons Party Orders can't answer"
        elif not template_status.usable(row, clock):
            problem = "approved too recently, or not usable yet"
        found[name] = {"status": str(row.get("status") or ""), "body": body,
                       "usable": not problem, "problem": problem}
    _live[channel] = (time.monotonic(), found)
    return found


async def ready(name: str) -> tuple[str, str]:
    """(its approved text, "") when `name` can be sent now, else ("", why not)."""
    if name not in catalogue():
        return "", f"{name} is not a template Party Orders can fill"
    rows = await live()
    if rows is None:
        return "", "Gallabox's template list could not be read"
    row = rows.get(name)
    if row is None:
        return "", f"{name} is not on this WhatsApp number"
    if not row["usable"]:
        return "", f"{name}: {row['problem']}"
    return row["body"], ""


def fill(body: str, values: list[str]) -> str:
    return VARIABLE.sub(lambda m: values[int(m.group(1)) - 1]
                        if 0 < int(m.group(1)) <= len(values) else m.group(0), body)


def clear_cache() -> None:
    _live.clear()
