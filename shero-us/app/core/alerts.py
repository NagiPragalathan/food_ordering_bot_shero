"""Which log events become a notification for the team (the dashboard's bell),
and the queue they wait in.

The apps already log every event that matters by name (payment_amount_mismatch,
shadowfax_booking_failed, sft_attention_raised...). `capture`, a structlog
processor, looks each log line up here and queues a notification for the
business it happened in; services/notify.py saves the queue to that
business's database every few seconds. So a new alert is one line in
CATALOGUE, not a change at the place it happens.

Each business has its own bell: SMO US and SMO India ("smo", each in its own
database), Shero Food Training ("sft") and Party Orders ("party").

Four kinds: money, delivery, people (a lead or order that needs a person) and
system (the bot or a job failed). Every log line at error level is a
notification even when it is not listed (kind: system), so a failure nobody
foresaw still reaches the bell. A notification carries the event's ids and
error text only: never a phone number or what a customer wrote.
"""

from __future__ import annotations

import re
from collections import deque
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import Any

from app.core import tenants

MONEY, DELIVERY, PEOPLE, SYSTEM = "money", "delivery", "people", "system"
KINDS = {MONEY: "Money", DELIVERY: "Delivery", PEOPLE: "Needs a person", SYSTEM: "Bot & system"}
# What the dashboard's bell, its page and a browser push show: what the team
# can act on. The bot's own errors (SYSTEM) are technical: they are kept, and
# read by the developers through the MCP connector (system_errors), never
# shown to the business.
SHOWN_KINDS = {k: v for k, v in KINDS.items() if k != SYSTEM}
SMO, SFT, PARTY = "smo", "sft", "party"
AREAS = {SMO: "Orders", SFT: "Shero Food Training", PARTY: "Party Orders"}
# Party Orders (app/party): its own events (party_...) are Party Orders'.
# On smo.shero.us it runs for SMO US only (app/party/config.available).
HAS_PARTY = find_spec("app.party") is not None

CATALOGUE: dict[str, tuple[str, str]] = {
    # --- money ---------------------------------------------------------------------
    "payment_amount_mismatch": (MONEY, "A payment does not match the order's amount"),
    "payment_found_paid_at_expiry": (MONEY, "A payment arrived as its link was expiring"),
    "payment_key_missing": (MONEY, "Payments are not set up: no gateway key"),
    "cancel_refund_failed": (MONEY, "Order cancelled, but the refund failed"),
    "refund_after_delivery_failed": (MONEY, "A refund failed"),
    "pos_cancel_refund_failed": (MONEY, "POS cancel: the refund failed, do it by hand"),
    "stripe_refund_failed": (MONEY, "Stripe refused a refund"),
    "razorpay_refund_failed": (MONEY, "Razorpay refused a refund"),
    "sft_paid_twice": (MONEY, "An SFT lead paid twice: refund one payment"),
    "sft_checkout_failed": (MONEY, "SFT checkout could not be opened"),
    "sft_stripe_no_lead": (MONEY, "An SFT payment arrived with no matching lead"),
    "party_pay_page_failed": (MONEY, "A party order's pay page failed"),
    "party_confirm_failed": (MONEY, "A party payment could not be confirmed"),
    "party_link_failed": (MONEY, "A party payment link could not be made"),
    # --- delivery ------------------------------------------------------------------
    "shiprocket_booking_failed": (DELIVERY, "Shiprocket booking failed"),
    "shadowfax_booking_failed": (DELIVERY, "Shadowfax booking failed"),
    "shiprocket_answer_lost": (DELIVERY, "Shiprocket did not answer: check its dashboard"),
    "shadowfax_answer_lost": (DELIVERY, "Shadowfax did not answer a booking"),
    "shiprocket_cancel_failed": (DELIVERY, "A Shiprocket rider could not be cancelled"),
    "shadowfax_cancel_failed": (DELIVERY, "A Shadowfax rider could not be cancelled"),
    "shadowfax_shipment_failed": (DELIVERY, "A Shadowfax delivery failed"),
    "shiprocket_shipment_cancelled_by_shiprocket": (DELIVERY, "Shiprocket cancelled a shipment"),
    "shiprocket_awb_missing": (DELIVERY, "Shiprocket gave no AWB: no rider is being searched"),
    "uber_delivery_failed": (DELIVERY, "Uber could not deliver an order"),
    "cancel_courier_not_released": (DELIVERY, "Order cancelled, but the rider was not released"),
    "courier_tracking_failed": (DELIVERY, "A delivery could not be tracked"),
    "party_shiprocket_booking_failed": (DELIVERY, "Party order: Shiprocket booking failed"),
    "party_shiprocket_cancel_failed": (DELIVERY, "Party order: rider could not be cancelled"),
    "party_shadowfax_failed": (DELIVERY, "Party order: Shadowfax failed"),
    "party_delivery_check_failed": (DELIVERY, "Party order: delivery status check failed"),
    # --- a lead or an order that needs a person -----------------------------------
    "payment_success": (PEOPLE, "New paid order"),
    # "Talk to us": Gallabox has no API to put the chat in an agent's inbox,
    # so this is how the team learns a customer is waiting for a person.
    "handed_over_to_agent": (PEOPLE, "A customer asked to talk to the team"),
    "sft_attention_raised": (PEOPLE, "An SFT lead needs the team"),
    "sft_paid": (PEOPLE, "New SFT enrollment"),
    "party_order_submitted": (PEOPLE, "New party order request"),
    "party_needs_executive": (PEOPLE, "A party order needs an executive"),
    "party_order_paid": (PEOPLE, "A party order was paid"),
    # --- the bot and its jobs (errors not listed are added as they happen) ---------
    "nudge_send_failed": (SYSTEM, "A nudge could not be sent"),
    "nudge_customer_failed": (SYSTEM, "A customer's nudge step failed"),
    "sft_nudge_failed": (SYSTEM, "An SFT lead's follow-up step failed"),
    "sft_nudge_job_failed": (SYSTEM, "The SFT follow-up job failed"),
    "party_nudge_failed": (SYSTEM, "A party order's follow-up failed"),
    "party_send_failed": (SYSTEM, "A Party Orders message could not be sent"),
    "unhandled_integration_error": (SYSTEM, "A connected service returned an error"),
    "sft_team_alert_failed": (SYSTEM, "SFT's team alert could not be sent"),
    "party_team_alert_failed": (SYSTEM, "Party Orders' team alert could not be sent"),
    "sft_platform_failed": (SYSTEM, "The course platform refused an enrollment"),
}
# Never a notification: their own failures (a loop), and noise.
SILENT = {"notification_save_failed", "notification_hook_failed", "push_send_failed"}
# What a notification may show of the log line, in this order.
SHOWN = ("order_number", "number", "template", "key", "priority", "reason", "why", "kind",
         "service", "status", "paid", "expected", "error")
LABELS = {"order_number": "Order", "number": "Order", "template": "Template", "key": "Step",
          "priority": "Priority", "reason": "Reason", "why": "Why", "kind": "Kind",
          "service": "Service", "status": "Status", "paid": "Paid", "expected": "Expected",
          "error": "Error"}

QUEUE: deque[dict[str, Any]] = deque(maxlen=2000)

# An error's text often quotes what another service answered (Gallabox,
# Shiprocket, Stripe...: "POST /x returned 421: {json}"), and that answer can
# echo the customer's phone number or email. So of a quoted answer only its
# message is kept, and anything that looks like a number or an email is
# masked, before it is shown or saved.
_BODY = re.compile(r"^(?P<head>[^{]{0,160}?):?\s*(?P<body>\{.*)$", re.S)
_MESSAGE = re.compile(r'"(?:message|error|description|detail|reason)"\s*:\s*"((?:[^"\\]|\\.){0,200})"')
_HTML = re.compile(r"<!DOCTYPE|<html[\s>]|<body[\s>]|<pre>", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_DIGITS = re.compile(r"\+?\d[\d\s().-]{5,}\d")


def scrub(value: object, limit: int = 220) -> str:
    """`value` as a notification may show it: no phone number, no email, and
    of another service's quoted answer only what it said went wrong."""
    try:
        text = str(value)
    except Exception:  # noqa: BLE001
        return ""
    # An error page (HTML) says nothing a person can read: only what came before it.
    page = _HTML.search(text)
    if page:
        text = text[:page.start()].rstrip(" :") + " (an error page)"
    found = _BODY.match(text)
    if found:
        said = "; ".join(dict.fromkeys(_MESSAGE.findall(found.group("body"))))
        text = found.group("head").strip() + (f": {said}" if said else "")
    text = _EMAIL.sub("[email]", text)
    text = _DIGITS.sub(lambda m: m.group(0) if sum(ch.isdigit() for ch in m.group(0)) < 7
                       else "[number]", text)
    return " ".join(text.split())[:limit]


def area_of(event: str) -> str:
    if event.startswith("sft_"):
        return SFT
    if HAS_PARTY and event.startswith("party_"):
        return PARTY
    return SMO


def entry(event: str, level: str, fields: dict) -> dict | None:
    """The notification for one log line, or None when it is not one."""
    if event in SILENT:
        return None
    known = CATALOGUE.get(event)
    if known is None and level not in ("error", "critical"):
        return None
    kind, title = known or (SYSTEM, "Error: " + event.replace("_", " "))
    subject = str(fields.get("order_number") or fields.get("number") or fields.get("lead_id")
                  or fields.get("customer_id") or "")[:80]
    shown = []
    for key in SHOWN:
        value = fields.get(key)
        if value is None or value is False or (isinstance(value, str) and not value):
            continue
        # An order number is shown as it is; everything else is scrubbed.
        text = str(value)[:80] if key in ("order_number", "number") else scrub(value)
        if text:
            shown.append(f"{LABELS[key]}: {text}")
    return {
        "tenant": tenants.current().key, "area": area_of(event), "kind": kind, "event": event[:60],
        "level": "urgent" if level in ("error", "critical") or kind == MONEY else "info",
        "title": title[:160], "detail": " · ".join(shown)[:600], "ref": f"{event}:{subject}"[:160],
        "order": str(fields.get("order_number") or fields.get("number") or "")[:60],
        "lead": str(fields.get("lead_id") or "")[:60] if event.startswith("sft_") else "",
        "at": datetime.now(timezone.utc),
    }


def capture(_logger: Any, level: str, event_dict: dict) -> dict:
    """structlog processor: queue the notification, pass the line on unchanged.
    Never raises: logging must not fail because of the bell."""
    try:
        event = event_dict.get("event")
        if isinstance(event, str):
            found = entry(event, str(event_dict.get("level") or level), event_dict)
            if found is not None:
                QUEUE.append(found)
    except Exception:  # noqa: BLE001
        pass
    return event_dict
