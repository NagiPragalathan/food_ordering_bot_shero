"""Conversations and follow-ups, a tab of its own on every dashboard (client
review, 28 Dec 2026, point 4: "in separate tab ... as per the customers"):
every customer of the dates with their chat and follow-ups together, what the
follow-ups did, and the wording of each.

This module holds the shape they share and the Party Orders one; the ordering
bot's and SFT's are in services/chats.py (SMO US's app). Reading only: nothing
here sends, and nothing is changed.

`on_record` says how much there is to read, so a figure is never taken for
more than the messages it is counted from.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PartyEvent, PartyOrder
from app.sft import periods

PER_PAGE = 25        # customers a page
LINES = 60           # messages shown of one chat, the latest
THEM, US, NOTE = "them", "us", "note"
# Which customers (?show=).
SHOWS = {"": "All", "wrote": "Wrote or replied", "silent": "Followed up, no answer",
         "undelivered": "A follow-up not delivered"}


@dataclass
class Ask:
    """What the page was asked for: the search, the filter, the page, the dates."""
    query: str = ""
    show: str = ""
    page: str | None = None
    range: str | None = None
    first: str | None = None
    last: str | None = None
    keep: dict = field(default_factory=dict)

    @classmethod
    def of(cls, request) -> Ask:
        q = request.query_params
        show = q.get("show") or ""
        custom = periods.CUSTOM if q.get("from") or q.get("to") else None
        return cls((q.get("q") or "").strip(), show if show in SHOWS else "", q.get("page"),
                   custom or q.get("range"), q.get("from"), q.get("to"),
                   {key: q[key] for key in ("tab", "show") if q.get(key)})


@dataclass
class Person:
    """One customer in the dates, before their chat is read."""
    key: object
    name: str
    number: str
    stage: str
    wrote: int = 0
    sent: int = 0                # follow-ups, the undelivered ones too
    missed: int = 0
    replied: bool = False        # tapped a follow-up's button
    last: datetime | None = None

    def seen(self, at: datetime | None) -> None:
        at = aware(at)
        if at is not None and (self.last is None or at > self.last):
            self.last = at

    def shows(self, show: str) -> bool:
        spoke = bool(self.wrote or self.replied)
        return {"wrote": spoke, "silent": bool(self.sent) and not spoke,
                "undelivered": bool(self.missed)}.get(show, True)

    def matches(self, query: str) -> bool:
        digits = "".join(ch for ch in query if ch.isdigit())
        return query.lower() in self.name.lower() or bool(len(digits) >= 3 and digits in self.number)


@dataclass
class Line:
    at: datetime
    side: str                    # THEM, US or NOTE
    text: str
    note: str = ""               # what it was, or how it went
    bad: bool = False
    when: str = ""


@dataclass
class Chat:
    name: str
    number: str
    stage: str
    lines: list[Line]
    person: Person
    link: str = ""
    last: str = ""
    earlier: int = 0             # messages before the ones shown


@dataclass
class Message:
    """One follow-up message: its wording and what it did."""
    name: str
    text: str = ""
    sent: int = 0
    delivered: int | None = None  # None: not known for this bot
    not_delivered: int = 0
    replied: int = 0


@dataclass
class View:
    stats: list[tuple] = field(default_factory=list)       # label, value, note, tone
    messages: list[Message] = field(default_factory=list)
    chats: list[Chat] = field(default_factory=list)
    on_record: str = ""
    note: str = ""
    more: str = ""                                         # the Nudges page
    # Is a delivery report kept per message?
    delivery: bool = False
    ask: Ask = field(default_factory=Ask)
    keep: dict = field(default_factory=dict)               # the form's other fields
    rng: periods.Range | None = None
    presets: dict = field(default_factory=lambda: periods.PRESETS)
    tabs: list[tuple] = field(default_factory=list)        # show, label, customers
    page: object = None                                    # a listing.Page

    def choose(self, people: list[Person], ask: Ask, rng: periods.Range) -> list[Person]:
        """The page's customers, newest first, and the counts of each filter."""
        from app.admin import listing        # app.admin imports this module

        found = [p for p in people if not ask.query or p.matches(ask.query)]
        self.ask, self.rng, self.keep = ask, rng, ask.keep
        self.tabs = [(key, label, sum(p.shows(key) for p in found)) for key, label in SHOWS.items()]
        found = sorted((p for p in found if p.shows(ask.show)), reverse=True,
                       key=lambda p: (p.last or datetime.min.replace(tzinfo=timezone.utc), p.number))
        self.page = listing.Page.of(ask.page, PER_PAGE, len(found))
        return found[self.page.offset:self.page.offset + self.page.size]


def aware(at: datetime | None) -> datetime | None:
    return at.replace(tzinfo=timezone.utc) if at is not None and at.tzinfo is None else at


def percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "—"


def moment(at: datetime | None, tz: str) -> str:
    if at is None:
        return ""
    return aware(at).astimezone(ZoneInfo(tz)).strftime("%d %b, %I:%M %p").lstrip("0")


def chat(person: Person, lines: list[Line], tz: str, link: str = "") -> Chat:
    """A customer's chat oldest message first, cut to its latest LINES."""
    lines = sorted(lines, key=lambda line: aware(line.at))
    shown = lines[-LINES:]
    for line in shown:
        line.when = moment(line.at, tz)
    return Chat(name=person.name or "No name", number=person.number, stage=person.stage, lines=shown,
                person=person, link=link, last=moment(person.last, tz), earlier=len(lines) - len(shown))


# --- Party Orders ------------------------------------------------------------------------
_SAID = {"said": THEM, "sent": US}
_NOTES = {"nudge": "Follow-up", "not_sent": "Not sent", "send_failed": "Not delivered",
          "team": "Team", "stage": "Stage"}


async def party(session: AsyncSession, rng: periods.Range, ask: Ask, *, stages: dict, link, more: str) -> View:
    """`link(number)`: an order's own page."""
    from app.party import nudge_views

    where, tz = rng.where(PartyEvent.at), rng.tz
    people: dict = {}

    def person(order: PartyOrder) -> Person:
        return people.setdefault(order.id, Person(order.id, order.customer_name or order.profile_name or "",
                                                  order.whatsapp_number, stages.get(order.stage, order.stage)))

    rows = sorted(await nudge_views.sent(session, where), key=lambda row: aware(row.event.at))
    said_last = dict((await session.execute(
        select(PartyEvent.party_id, func.max(PartyEvent.at))
        .where(PartyEvent.kind == "said").group_by(PartyEvent.party_id))).all())
    first: dict = {}
    replied, paid, missed = set(), set(), 0
    messages: dict[str, Message] = {}
    for row in rows:
        event, paid_at, went = row.event, row.order.paid_at, row.status in ("sent", "template")
        name = event.detail.split(" (")[0].split(": WhatsApp")[0]
        message = messages.setdefault(name, Message(name))
        who = person(row.order)
        who.seen(event.at)
        who.sent += 1
        who.missed += not went
        if not went:
            missed += 1
            message.not_delivered += 1
            continue
        message.sent += 1
        at = first.setdefault(event.party_id, aware(event.at))
        last = aware(said_last.get(event.party_id))
        if last is not None and last > aware(event.at):
            message.replied += 1
        if last is not None and last > at:
            replied.add(event.party_id)
        if paid_at is not None and aware(paid_at) > at:
            paid.add(event.party_id)
    sent = sum(m.sent for m in messages.values())
    view = View(more=more, messages=sorted(messages.values(), key=lambda m: -(m.sent + m.not_delivered)))
    view.stats = [
        ("Follow-ups sent", sent, f"to {len(first)} leads", "default"),
        ("Not sent or refused", missed, "24 hours over with no template, or WhatsApp refused it",
         "warn" if missed else "default"),
        ("Leads who replied", len(replied), f"{percent(len(replied), len(first))} of those messaged", "default"),
        ("Paid after a follow-up", len(paid), f"{percent(len(paid), len(first))} of those messaged", "default")]

    numbers = {}
    for order, wrote, last in (await session.execute(
            select(PartyOrder, func.count(PartyEvent.id), func.max(PartyEvent.at))
            .join(PartyEvent, PartyEvent.party_id == PartyOrder.id)
            .where(PartyEvent.kind == "said", *where).group_by(PartyOrder.id))).all():
        who = person(order)
        who.wrote = wrote
        who.seen(last)
    chosen = view.choose(list(people.values()), ask, rng)
    lines: dict = {p.key: [] for p in chosen}
    if chosen:
        numbers = dict((await session.execute(select(PartyOrder.id, PartyOrder.number)
                                              .where(PartyOrder.id.in_(list(lines))))).all())
        for event in (await session.execute(select(PartyEvent).where(
                PartyEvent.party_id.in_(list(lines)),
                PartyEvent.kind.in_((*_SAID, *_NOTES))))).scalars():
            lines[event.party_id].append(Line(
                event.at, _SAID.get(event.kind, NOTE), event.detail, _NOTES.get(event.kind, ""),
                event.kind in ("not_sent", "send_failed")))
    view.chats = [chat(p, lines[p.key], tz, link(numbers[p.key])) for p in chosen]
    talked = await session.scalar(select(func.count(func.distinct(PartyEvent.party_id)))
                                  .where(PartyEvent.kind == "said")) or 0
    leads = await session.scalar(select(func.count(PartyOrder.id))) or 0
    view.on_record = f"Messages on record for {talked} of {leads} party leads, all dates."
    return view
