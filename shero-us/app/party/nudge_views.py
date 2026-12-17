"""What the Party Orders Nudges tab shows, laid out like the other bots'
Nudges page (admin/nudges.html): the leads the follow-ups are working on,
every message they sent, and a report by stage.

A follow-up is recorded on the order's timeline (orders.event):

    nudge        a stage's reminder or the Later check-in; data["how"] says
                 how it went ("template", "link", "buttons"; "" when WhatsApp
                 refused it). Older ones have only the words: "(failed)".
    not_sent     WhatsApp's 24 hours were over and no usable template was
                 chosen for it (data["what"] is the reminder).
    send_failed  a template that WhatsApp refused (data["template"]); a
                 refused message of the bot's own also has its "nudge" row,
                 so only the template ones are counted here.

The hand-over to an executive after the reminders is a "team" event that
starts with "For an executive: No response for".
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PartyEvent, PartyOrder
from app.party import content as c
from app.party import nudges, wa_templates
from app.party.config import PartyConfig
from app.party.orders import NO_RESPONSE, aware

SECTIONS = {"rules": "Targeting Rules", "sequence": "Later & updates", "messages": "Messages",
            "leads": "Leads", "sent": "Sent messages", "report": "Report"}
LATER = "later"
LATER_NAME = "Later check-in"
# The Sent tab's status filter, and how each one reads.
STATUSES = {"sent": "Sent", "template": "Sent as template", "not_sent": "Not sent",
            "failed": "Failed"}
HANDOVER = f"For an executive: {NO_RESPONSE} for "
# Enough for the party volume; the list says when it stops there.
MOST = 5000
# The updates after payment that may go as a template (the Later & updates tab).
UPDATE_LABELS = {"paid": "Payment received", **c.FULFILMENT}


# --- one follow-up ----------------------------------------------------------------------
def _what(data: dict | None) -> str:
    return str((data or {}).get("what") or "")


def is_nudge(kind: str, data: dict | None, detail: str = "") -> bool:
    """Is this timeline row one of the follow-ups (not a quote, an update...)?"""
    what = _what(data)
    ours = what.startswith("nudge_") or what == "later_due" \
        or detail.startswith("The Later check-in is due")
    if kind == "nudge":
        return True
    if kind == "not_sent":
        return ours
    if kind == "send_failed":
        return ours and bool((data or {}).get("template"))
    return False


def status_of(kind: str, data: dict | None, detail: str = "") -> str:
    """sent / template / not_sent / failed (STATUSES)."""
    data = data or {}
    if kind == "not_sent":
        return "not_sent"
    if kind == "send_failed":
        return "failed"
    if "how" in data:
        if not data["how"]:
            return "failed"
        return "template" if data["how"] == "template" else "sent"
    if detail.endswith("(failed)"):
        return "failed"
    return "template" if data.get("template") or "(template" in detail else "sent"


def rule_of(stage: str | None, data: dict | None, detail: str = "") -> str:
    """The Targeting Rules row it belongs to: a NUDGE_RULES key, or "later"."""
    what = _what(data)
    if what == "later_due" or detail.startswith(("Later check-in", "The Later check-in")):
        return LATER
    parts = what.split("_")
    if what.startswith("nudge_") and len(parts) >= 2 and parts[1] in c.NUDGE_RULES:
        return parts[1]
    rule = c.NUDGE_STAGES.get(stage or "")
    return rule[0] if rule else ""


def rule_name(key: str) -> str:
    return LATER_NAME if key == LATER else c.NUDGE_RULES.get(key, key or "Other")


def reminder_of(data: dict | None) -> int | None:
    """Which reminder of its stage (1, 2...): the second template repeats,
    so "nudge_cart_2" may be the 2nd or a later one."""
    what = _what(data)
    tail = what.rsplit("_", 1)[-1]
    return int(tail) if what.startswith("nudge_") and tail.isdigit() else None


@dataclass
class Sent:
    """A row of the Sent messages list."""
    event: PartyEvent
    order: PartyOrder
    status: str
    rule: str

    @property
    def template(self) -> str:
        return str((self.event.data or {}).get("template") or "")

    @property
    def what(self) -> str:
        name = rule_name(self.rule)
        which = reminder_of(self.event.data)
        if self.rule == LATER or which is None:
            return name
        return f"{name} · reminder {which}{'+' if which >= 2 else ''}"


async def _events(session: AsyncSession, where: list, *, kinds=("nudge", "not_sent",
                                                                 "send_failed")) -> list:
    return (await session.execute(
        select(PartyEvent, PartyOrder).join(PartyOrder, PartyOrder.id == PartyEvent.party_id)
        .where(PartyEvent.kind.in_(kinds), *where)
        .order_by(PartyEvent.at.desc()).limit(MOST))).all()


async def sent(session: AsyncSession, where: list) -> list[Sent]:
    """Every follow-up in the dates (`where` on PartyEvent.at), newest first.
    Test numbers' are in too (the page marks them): in Test mode they are the
    only ones the follow-ups reach."""
    rows = []
    for ev, order in await _events(session, where):
        if not is_nudge(ev.kind, ev.data, ev.detail):
            continue
        rows.append(Sent(ev, order, status_of(ev.kind, ev.data, ev.detail),
                         rule_of(ev.stage, ev.data, ev.detail)))
    return rows


def summary(rows: list[Sent]) -> dict:
    out = {key: 0 for key in STATUSES}
    for row in rows:
        out[row.status] += 1
    out["total"] = len(rows)
    out["orders"] = len({row.order.id for row in rows})
    return out


# --- report ------------------------------------------------------------------------------
COLUMNS = ("Sent", "As template", "Not sent", "Failed", "Orders reached", "Replied after",
           "Replied %", "Paid after", "Paid %", "To an executive")


@dataclass
class Row:
    key: str
    name: str
    sent: int = 0
    template: int = 0
    not_sent: int = 0
    failed: int = 0
    handed: int = 0
    # Order -> when this row's first follow-up reached it.
    first: dict[uuid.UUID, datetime] = field(default_factory=dict)
    replied: set[uuid.UUID] = field(default_factory=set)
    paid: set[uuid.UUID] = field(default_factory=set)

    @property
    def reached(self) -> int:
        return len(self.first)

    @property
    def any(self) -> bool:
        return bool(self.sent or self.not_sent or self.failed or self.handed)

    def _percent(self, part: set) -> int | None:
        return round(100 * len(part) / len(self.first)) if self.first else None

    @property
    def replied_percent(self) -> int | None:
        return self._percent(self.replied)

    @property
    def paid_percent(self) -> int | None:
        return self._percent(self.paid)

    def cells(self) -> list:
        def pct(value):
            return "" if value is None else f"{value}%"
        return [self.name, self.sent, self.template, self.not_sent, self.failed, self.reached,
                len(self.replied), pct(self.replied_percent), len(self.paid),
                pct(self.paid_percent), self.handed]


@dataclass
class Report:
    rows: list[Row]
    total: Row


async def report(session: AsyncSession, where: list) -> Report:
    """By Targeting Rules row: what went in the dates, and what the orders
    did after their first follow-up of that row (wrote on WhatsApp, paid)."""
    found = await _events(session, where, kinds=("nudge", "not_sent", "send_failed", "team"))
    found.reverse()                                   # oldest first: the first follow-up
    ids = {order.id for _, order in found}
    last_said = dict((await session.execute(
        select(PartyEvent.party_id, PartyEvent.at)
        .where(PartyEvent.kind == "said", PartyEvent.party_id.in_(list(ids)))
        .order_by(PartyEvent.at))).all()) if ids else {}
    rows = {key: Row(key, name) for key, name in [*c.NUDGE_RULES.items(), (LATER, LATER_NAME)]}
    total = Row("", "All stages")
    for ev, order in found:
        if ev.kind == "team":
            if not ev.detail.startswith(HANDOVER):
                continue
            row = rows.get(rule_of(ev.stage, None))
            for one in (row, total):
                if one is not None:
                    one.handed += 1
            continue
        if not is_nudge(ev.kind, ev.data, ev.detail):
            continue
        key = rule_of(ev.stage, ev.data, ev.detail)
        row = rows.setdefault(key, Row(key, rule_name(key)))
        status = status_of(ev.kind, ev.data, ev.detail)
        for one in (row, total):
            if status == "not_sent":
                one.not_sent += 1
            elif status == "failed":
                one.failed += 1
            else:
                one.sent += 1
                one.template += status == "template"
        if status in ("not_sent", "failed"):
            continue
        at = aware(ev.at)
        said, paid = aware(last_said.get(order.id)), aware(order.paid_at)
        for one in (row, total):
            first = one.first.setdefault(order.id, at)
            if said is not None and said > first:
                one.replied.add(order.id)
            if paid is not None and paid > first:
                one.paid.add(order.id)
    return Report(rows=list(rows.values()), total=total)


# --- leads -------------------------------------------------------------------------------
FLOWS = {
    **{key: (name, f"Open orders at this stage: {name.lower()}")
       for key, name in c.NUDGE_RULES.items()},
    LATER: (LATER_NAME, "Asked to be written to again on a day"),
    "executive": ("With an executive", "Handed over: the team follows up, the bot waits"),
    "stopped": ("Stopped", "Sent STOP: no reminders"),
}


def flow_of(order: PartyOrder) -> str:
    """Which Leads tile an open, unpaid order is in."""
    if order.opted_out:
        return "stopped"
    if order.needs_executive or order.with_team:
        return "executive"
    if order.followup_at is not None:
        return LATER
    rule = c.NUDGE_STAGES.get(order.stage)
    return rule[0] if rule else ""


async def leads(session: AsyncSession) -> list[tuple[PartyOrder, str]]:
    """The open, unpaid orders the follow-ups are working on, with their
    tile (FLOWS), the latest move first."""
    found = (await session.execute(
        select(PartyOrder).where(PartyOrder.closed_at.is_(None), PartyOrder.paid_at.is_(None))
        .order_by(PartyOrder.last_activity_at.desc()).limit(MOST))).scalars().all()
    return [(order, flow) for order in found if (flow := flow_of(order))]


def due(order: PartyOrder, cfg: PartyConfig) -> datetime | None:
    """When the next follow-up or hand-over is due, for sorting."""
    if order.followup_at is not None:
        return aware(order.followup_at)
    todo = nudges.plan(order, cfg)
    if todo is None:
        return None
    return todo.reminder or todo.escalation


# --- templates -------------------------------------------------------------------------
def uses(cfg: PartyConfig) -> dict[str, list[str]]:
    """Template name -> where the settings use it ("Cart abandoned · 1st"...)."""
    out: dict[str, list[str]] = {}
    for key, name in c.NUDGE_RULES.items():
        if key in cfg.nudges_off:
            continue
        for which, template in enumerate(cfg.nudge_templates.get(key) or [], start=1):
            label = f"{name} · {'1st' if which == 1 else 'later'}"
            out.setdefault(template, []).append(label)
    if cfg.later_template:
        out.setdefault(cfg.later_template, []).append(LATER_NAME)
    for key, template in (cfg.update_templates or {}).items():
        if template:
            out.setdefault(template, []).append(f"Update: {UPDATE_LABELS.get(key, key)}")
    return out


def blocked(cfg: PartyConfig, live: dict | None) -> list[str]:
    """Templates the settings use that WhatsApp would not take now."""
    if live is None:
        return []
    return sorted(name for name in uses(cfg)
                  if name and not (live.get(name) or {}).get("usable"))


def waiting(live: dict | None) -> list[str]:
    """The catalogue's templates still waiting for Meta's approval."""
    return sorted(name for name, row in (live or {}).items()
                  if str(row.get("status") or "").lower() in ("pending", "in_review", "submitted"))


def catalogue_rows(cfg: PartyConfig, live: dict | None) -> list[dict]:
    used = uses(cfg)
    rows = []
    for name, known in wa_templates.catalogue().items():
        row = (live or {}).get(name)
        if live is None:
            state = "unknown"
        elif row is None:
            state = "missing"
        elif row["usable"]:
            state = "approved"
        elif str(row.get("status") or "").lower() == "approved":
            state = "not_usable"
        else:
            state = str(row.get("status") or "unknown").lower()
        rows.append({"name": name, "known": known, "row": row, "state": state,
                     "used": used.get(name, [])})
    return rows
