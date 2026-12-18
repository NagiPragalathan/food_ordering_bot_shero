"""A party order's state: creating one, its timeline, its stage and tags, and
the executive's tasks."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import Customer, PartyEvent, PartyOrder
from app.party import content as c

log = get_logger(__name__)

DETAIL_MAX = 800
# How an executive's task raised for silence starts (nudges.py): it closes by
# itself when the customer moves on.
NO_RESPONSE = "No response"
# No 0/O or 1/I: the id is read out on the phone.
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(when: datetime | None) -> datetime | None:
    """SQLite hands datetimes back without a timezone; they are UTC."""
    if when is None:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def digits(number: str | None) -> str:
    return "".join(ch for ch in (number or "") if ch.isdigit())


def new_number(at: datetime | None = None) -> str:
    code = "".join(secrets.choice(ALPHABET) for _ in range(5))
    return f"PO-{(at or now()):%y%m%d}-{code}"


async def current(session: AsyncSession, number: str) -> PartyOrder | None:
    """The party order this number is working on: their newest open one,
    one still being planned before one already paid for."""
    number = digits(number)
    if not number:
        return None
    return (await session.execute(
        select(PartyOrder).where(PartyOrder.whatsapp_number == number,
                                 PartyOrder.closed_at.is_(None))
        .order_by(PartyOrder.paid_at.is_not(None), PartyOrder.created_at.desc())
        .limit(1))).scalars().first()


# After the team closes an order, the customer's next words still get an
# answer for this long (router.after_closing): without it, a "hi" from them
# reached the ordering bot, which (keywords only) said nothing (17 Dec 2026).
CLOSED_REPLY_DAYS = 7
# "Your order was closed" is said at most once in this long; writing again
# within it hands the chat to the team.
CLOSED_REPLY_HOURS = 24


async def recently_closed(session: AsyncSession, number: str) -> PartyOrder | None:
    """Their newest party order closed in the last CLOSED_REPLY_DAYS, if any."""
    number = digits(number)
    if not number:
        return None
    since = now() - timedelta(days=CLOSED_REPLY_DAYS)
    return (await session.execute(
        select(PartyOrder).where(PartyOrder.whatsapp_number == number,
                                 PartyOrder.closed_at.is_not(None),
                                 PartyOrder.closed_at >= since)
        .order_by(PartyOrder.closed_at.desc()).limit(1))).scalars().first()


async def told_closed_lately(session: AsyncSession, order: PartyOrder) -> bool:
    """Was "your order was closed" said in the last CLOSED_REPLY_HOURS?"""
    since = now() - timedelta(hours=CLOSED_REPLY_HOURS)
    return (await session.execute(
        select(PartyEvent.id).where(PartyEvent.party_id == order.id,
                                    PartyEvent.kind == "closed_reply",
                                    PartyEvent.at >= since).limit(1))).first() is not None


async def reopen(session: AsyncSession, order: PartyOrder, why: str) -> None:
    """A closed order back on the list, so the team sees the customer's message."""
    order.closed_at, order.closed_reason = None, None
    await event(session, order, "reopened", why)


async def by_token(session: AsyncSession, token: str, *, lock: bool = False) -> PartyOrder | None:
    """The order a link is for. `lock` holds its row until the change is
    committed, where the database has row locks (SQLite has one writer)."""
    if not token or len(token) > 40:
        return None
    query = select(PartyOrder).where(PartyOrder.token == token)
    if lock:
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


async def by_number(session: AsyncSession, number: str, *,
                    lock: bool = False) -> PartyOrder | None:
    """`lock` holds the row until the change is committed (as by_token): two
    presses of "Book a rider" then run one after the other, and the second
    finds the rider already booked."""
    query = select(PartyOrder).where(PartyOrder.number == (number or "").strip().upper())
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalar_one_or_none()


async def create(session: AsyncSession, number: str, *, profile_name: str | None = None,
                 source: str = "WhatsApp") -> PartyOrder:
    """A new enquiry. A name and email we already have for this number (an
    earlier party order, or the ordering bot's customer) are carried over."""
    number = digits(number)
    name, email = await _known(session, number)
    order = PartyOrder(
        number=new_number(), token=secrets.token_urlsafe(18)[:24], whatsapp_number=number,
        customer_name=name, email=email,
        profile_name=" ".join((profile_name or "").split())[:120] or None,
        source=source[:60], stage=c.NEW, step=c.IDLE,
        stage_times={c.NEW: now().isoformat()}, currency=settings.currency.upper(),
        items=[], bulk_reasons=[], nudges_sent={}, last_activity_at=now(),
    )
    session.add(order)
    await session.flush()
    await event(session, order, "stage", f"New party lead from {source}", data={"to": c.NEW})
    log.info("party_order_created", number=order.number, number_tail=number[-4:])
    return order


async def _known(session: AsyncSession, number: str) -> tuple[str | None, str | None]:
    earlier = (await session.execute(
        select(PartyOrder).where(PartyOrder.whatsapp_number == number,
                                 PartyOrder.customer_name.is_not(None))
        .order_by(PartyOrder.created_at.desc()).limit(1))).scalars().first()
    if earlier is not None:
        return earlier.customer_name, earlier.email
    customer = (await session.execute(
        select(Customer).where(Customer.whatsapp_number == number))).scalars().first()
    if customer is not None and customer.name:
        return customer.name, customer.email
    return None, None


_last_stamp: list[datetime] = []


def _stamp() -> datetime:
    """Now, and always later than the event before it: some clocks (Windows)
    tick too coarsely to keep a reply after the message it answers."""
    at = now()
    if _last_stamp and at <= _last_stamp[0] and _last_stamp[0] - at < timedelta(seconds=5):
        at = _last_stamp[0] + timedelta(microseconds=1)
    _last_stamp[:] = [at]
    return at


async def event(session: AsyncSession, order: PartyOrder, kind: str, detail: str = "", *,
                data: dict | None = None) -> PartyEvent:
    row = PartyEvent(party_id=order.id, at=_stamp(), kind=kind, stage=order.stage,
                     detail=(detail or "")[:DETAIL_MAX], data=data or {})
    session.add(row)
    return row


async def timeline(session: AsyncSession, order: PartyOrder, limit: int = 200) -> list[PartyEvent]:
    rows = (await session.execute(
        select(PartyEvent).where(PartyEvent.party_id == order.id)
        .order_by(PartyEvent.at.desc()).limit(limit))).scalars().all()
    return list(rows)


def touch(order: PartyOrder) -> None:
    """They moved: the follow-up clock starts again from now."""
    order.last_activity_at = now()


def reached(order: PartyOrder, stage: str) -> bool:
    return stage in (order.stage_times or {})


async def move(session: AsyncSession, order: PartyOrder, stage: str, why: str = "", *,
               forward_only: bool = False) -> bool:
    """Put the order in `stage`; False when nothing changed. `forward_only`
    (the party page): never back to an earlier stage of the funnel."""
    if order.stage == stage:
        return False
    if forward_only and c.FUNNEL.index(stage) < c.FUNNEL.index(order.stage):
        return False
    before = order.stage
    order.stage = stage
    times = dict(order.stage_times or {})
    times.setdefault(stage, now().isoformat())
    order.stage_times = times
    await event(session, order, "stage",
                f"{c.STAGES.get(before, before)} → {c.STAGES.get(stage, stage)}"
                + (f": {why}" if why else ""), data={"from": before, "to": stage})
    if order.needs_executive and (order.executive_reason or "").startswith(NO_RESPONSE):
        await resolve(session, order, "moved on by themselves", by="the customer")
    return True


async def need_executive(session: AsyncSession, order: PartyOrder, reason: str) -> bool:
    """Give the order to the party team; False when it already is theirs."""
    if order.needs_executive:
        return False
    order.needs_executive = True
    order.executive_reason = reason[:300]
    order.executive_since = now()
    await event(session, order, "team", f"For an executive: {reason}", data={"task": True})
    log.info("party_needs_executive", number=order.number, reason=reason[:120])
    return True


async def resolve(session: AsyncSession, order: PartyOrder, outcome: str, *, by: str) -> None:
    if not order.needs_executive:
        return
    since = aware(order.executive_since)
    minutes = int((now() - since).total_seconds() // 60) if since else None
    order.needs_executive = False
    order.executive_reason = None
    order.executive_since = None
    await event(session, order, "team", f"Task closed by {by}: {outcome}",
                data={"minutes": minutes, "by": by})


async def close(session: AsyncSession, order: PartyOrder, reason: str, *, by: str = "the bot") -> None:
    if order.closed_at is not None:
        return
    order.closed_at = now()
    order.closed_reason = reason[:120]
    order.step = c.DONE
    order.followup_at = None
    order.needs_executive = False
    order.with_team = False
    await event(session, order, "closed", f"Closed by {by}: {reason}")


def first(order: PartyOrder) -> str:
    return c.first_name(order.customer_name or order.profile_name)


def label(order: PartyOrder) -> str:
    """How the team sees them: their name and the end of their number."""
    return (f"{order.customer_name or order.profile_name or 'Unknown'} "
            f"(***{order.whatsapp_number[-4:]})")


def masked(order: PartyOrder) -> str:
    """Their number as the bot shows it back: +91 ••••• 1234."""
    number = order.whatsapp_number or ""
    if len(number) < 6:
        return "this number"
    country = number[:-10] if len(number) > 10 else ""
    return (f"+{country} " if country else "") + "••••• " + number[-4:]


def tags(order: PartyOrder) -> list[str]:
    """The CRM tags as they stand: journey stage, response, retargeting."""
    return [t for t in (order.stage, order.response_tag, order.retarget_tag) if t]


# The customised quote's questions (the party page, as in the client's flow
# image): where the items came from, and the additional details.
SOURCES = {"suggested": "Picked from suggested items", "custom": "Typed their own items"}
DIETS = {"veg": "Veg", "nonveg": "Non-Veg", "jain": "Jain"}
CUISINES_MAX, CUISINE_NAME_MAX = 12, 40


def custom_of(order: PartyOrder) -> dict:
    """The customised quote they asked for: {"items": [{name, quantity,
    size?, session? (its meal)}],
    "note" (special requests), "diet" (DIETS keys), "cuisines", "source"
    (SOURCES key or "")}."""
    raw = order.custom_request if isinstance(order.custom_request, dict) else {}
    return custom_meals(order, clean_custom_extras(raw, {
        "items": [i for i in raw.get("items") or [] if isinstance(i, dict) and i.get("name")],
        "note": str(raw.get("note") or "")}))


def clean_custom_extras(raw: dict, custom: dict) -> dict:
    """`custom` with the additional details from `raw`, cleaned: dietary
    preference, cuisine preference and where the items came from."""
    diet = [d for d in DIETS if d in (raw.get("diet") or [])]
    cuisines, seen = [], set()
    for name in raw.get("cuisines") or []:
        name = " ".join(str(name or "").split())[:CUISINE_NAME_MAX]
        if name and name.casefold() not in seen and len(cuisines) < CUISINES_MAX:
            seen.add(name.casefold())
            cuisines.append(name)
    source = str(raw.get("source") or "")
    return {**custom, "diet": diet, "cuisines": cuisines,
            "source": source if source in SOURCES else ""}


def custom_asked(custom: dict) -> bool:
    """They told us something about the customised quote."""
    return bool(custom.get("items") or custom.get("note") or custom.get("diet")
                or custom.get("cuisines"))


def custom_line(order: PartyOrder) -> str:
    """The custom menu in one line, for the team: "Masala Dosa x 50, Veg
    Biryani x 30; less spicy"."""
    return custom_line_of(custom_of(order))


CUSTOM_SIZE_MAX = 40


def custom_item_text(item: dict) -> str:
    """ "Masala Dosa (Large Tray) x 50"; the size and quantity when given."""
    name = item["name"] + (f" ({item['size']})" if item.get("size") else "")
    return f"{name} x {item['quantity']}" if item.get("quantity") else name


def meal_short(meal: str | None) -> str:
    """A meal key ("2026-12-26|Dinner") as "Dinner, Sat 26 Dec"."""
    from app.party import sessions

    if not meal or "|" not in meal:
        return ""
    when, name = meal.split("|", 1)
    day = sessions.day(when).rsplit(" ", 1)[0] if when else ""
    return ", ".join(part for part in (name, day) if part)


def custom_meals(order: PartyOrder, custom: dict) -> dict:
    """Each quote item's meal, as the order's dishes have one
    (sessions.meal_of): kept while that meal is on the order, else the
    first meal; no meal when the order has one meal or none."""
    from app.party import sessions

    meal_keys = sessions.keys(order)
    items = []
    for item in custom.get("items") or []:
        meal = sessions.meal_of(order, item.get("session"), meal_keys)
        item = {k: v for k, v in item.items() if k != "session"}
        items.append({**item, "session": meal} if meal else item)
    return {**custom, "items": items}


def keep_custom_details(before: dict | None, after: dict) -> dict:
    """The team edits the quote's items as text ("Masala Dosa x 50"): each
    item keeps the size and meal the customer chose, matched by its name."""
    pool = [i for i in ((before or {}).get("items") or []) if isinstance(i, dict)]
    items = []
    for item in after.get("items") or []:
        match = next((p for p in pool
                      if str(p.get("name") or "").casefold() == item["name"].casefold()), None)
        if match is not None:
            pool.remove(match)
            item = {**item, **{k: match[k] for k in ("size", "session") if match.get(k)}}
        items.append(item)
    return {**after, "items": items}


def custom_line_of(custom: dict) -> str:
    rows = [i for i in custom.get("items") or [] if i.get("name")]
    if any(i.get("session") for i in rows):
        # Several meals: each meal's items under it, in the order they came.
        by_meal: dict[str, list[dict]] = {}
        for item in rows:
            by_meal.setdefault(item.get("session") or "", []).append(item)
        items = "; ".join((f"{meal_short(meal)}: " if meal else "")
                          + ", ".join(custom_item_text(i) for i in mine)
                          for meal, mine in by_meal.items())
    else:
        items = ", ".join(custom_item_text(i) for i in rows)
    diet = ", ".join(DIETS[d] for d in custom.get("diet") or [] if d in DIETS)
    cuisines = ", ".join(custom.get("cuisines") or [])
    return "; ".join(part for part in (
        items, f"Diet: {diet}" if diet else "", f"Cuisines: {cuisines}" if cuisines else "",
        custom.get("note") or "") if part)


def custom_extras_line(custom: dict) -> str:
    """The additional details alone, for the admin page: "Diet: Veg, Jain ·
    Cuisines: South Indian · Picked from suggested items"."""
    diet = ", ".join(DIETS[d] for d in custom.get("diet") or [] if d in DIETS)
    return " · ".join(part for part in (
        f"Diet: {diet}" if diet else "",
        f"Cuisines: {', '.join(custom.get('cuisines') or [])}" if custom.get("cuisines") else "",
        SOURCES.get(custom.get("source") or "", "")) if part)


def event_line(order: PartyOrder) -> str:
    """"Birthday · Sat 12 Dec 2026 · 60 guests · serving 1:00 PM"; with the
    meal ("Lunch · ...") and the food ("· Veg") when the page has them, and
    every session when there are several: "Birthday · Lunch Fri 25 Dec
    12:30 PM (40 guests), Dinner Fri 25 Dec 7:30 PM (60 guests) · Veg"."""
    from app.party import menu as party_menu
    from app.party import sessions as meal_sessions

    parts = []
    if order.event_type:
        parts.append(order.event_type)
    made = meal_sessions.of(order) if order.meal_sessions else []
    if len(made) > 1:
        parts.append(", ".join(
            f"{s['meal']} {meal_sessions.day(s['date'])[:-5]} {meal_sessions.clock(s['time'])}"
            f" ({s['guests']} guests)" for s in made))
    else:
        if made and made[0].get("meal") not in (None, "", "Party"):
            parts.append(made[0]["meal"])
        if order.event_date:
            parts.append(order.event_date.strftime("%a %d %b %Y").replace(" 0", " "))
        if order.guest_count:
            parts.append(f"{order.guest_count} guests")
        if order.serving_time:
            parts.append(f"serving {clock(order.serving_time)}")
    if order.food_preference in party_menu.FOOD_SHORT:
        parts.append(party_menu.FOOD_SHORT[order.food_preference])
    return " · ".join(parts)


def clock(value: str | None) -> str:
    """"13:30" as "1:30 PM"."""
    try:
        hour, minute = (int(p) for p in (value or "").split(":")[:2])
    except ValueError:
        return value or ""
    suffix = "AM" if hour < 12 else "PM"
    return f"{hour % 12 or 12}:{minute:02d} {suffix}"


CUSTOM_ITEMS_MAX, CUSTOM_NAME_MAX, CUSTOM_NOTE_MAX = 30, 80, 1000


def custom_text(order: PartyOrder) -> str:
    """The custom menu's dishes as the admin box shows them: "Masala Dosa x 50"
    one a line."""
    return "\n".join(f"{i['name']} x {i['quantity']}" if i.get("quantity") else i["name"]
                     for i in custom_of(order)["items"])


def custom_from_text(items_text: str, note: str) -> dict | None:
    """The admin boxes back to a custom request ({"items", "note"}); None
    when both are empty. "Masala Dosa x 50", "Masala Dosa, 50" and
    "Masala Dosa" all work. Raises ValueError."""
    import re

    items = []
    for number, raw in enumerate(
            (r for r in str(items_text or "").replace("\r\n", "\n").split("\n") if r.strip()),
            start=1):
        raw = " ".join(raw.split())
        match = re.match(r"^(.*?)(?:\s*[x×,]\s*|\s+)(\d{1,6})$", raw, flags=re.IGNORECASE)
        name, quantity = (match.group(1), int(match.group(2))) if match else (raw, None)
        name = name.strip(" ,-")[:CUSTOM_NAME_MAX]
        if not name:
            raise ValueError(f"Custom menu line {number}: give the dish name.")
        items.append({"name": name, "quantity": quantity})
        if len(items) > CUSTOM_ITEMS_MAX:
            raise ValueError(f"Keep the custom menu to {CUSTOM_ITEMS_MAX} dishes.")
    note = str(note or "").replace("\r\n", "\n").strip()[:CUSTOM_NOTE_MAX]
    if not items and not note:
        return None
    return {"items": items, "note": note}
