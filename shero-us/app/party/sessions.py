"""An event's meal sessions, as the party page's first step collects them.

One session (a single meal) or several (breakfast, lunch, snacks, dinner,
maybe on different days), each with its meal, date, serving time and guests:

    [{"meal": "Lunch", "date": "2026-12-25", "time": "12:30", "guests": 40},
     {"meal": "Dinner", "date": "2026-12-25", "time": "19:30", "guests": 60}]

Kept on the order as PartyOrder.meal_sessions. Everything that reads one
date, time and guest count (the dashboard's lists, the bulk rules, the CSV,
reminders) reads event_date / serving_time (the earliest session) and
guest_count (the most guests at one session), set from the sessions here.

Each session is checked against the settings on the Party admin page:
  * at least min_guests guests (the page shows min_guests_text() in a popup);
  * enough notice: notice_hours_day before a daytime serving, and
    notice_hours_night before one between night_from and night_until
    (9 PM to 6 AM by default) - the time counted in the business's timezone.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from app.db.models import PartyOrder
from app.party.config import PartyConfig

MEALS = ("Breakfast", "Lunch", "Snacks", "Dinner")
# The page's starting time for each meal (the customer can change it).
MEAL_TIMES = {"Breakfast": "08:00", "Lunch": "12:30", "Snacks": "16:30", "Dinner": "19:30"}
MAX_SESSIONS = 6
MEAL_MAX = 30
MAX_GUESTS = 100000


def _hm(value: str) -> time | None:
    parts = str(value or "").strip().split(":")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None
    if len(parts) != 2 or not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return time(hour, minute)


def clock(value: str) -> str:
    """"19:30" as "7:30 PM"."""
    moment = _hm(value)
    if moment is None:
        return value or ""
    return f"{moment.hour % 12 or 12}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def day(value: str | date) -> str:
    """"2026-12-25" as "Fri 25 Dec 2026"."""
    try:
        when = value if isinstance(value, date) else date.fromisoformat(str(value))
    except ValueError:
        return str(value or "")
    return when.strftime("%a %d %b %Y").replace(" 0", " ")


def is_night(cfg: PartyConfig, moment: time) -> bool:
    """Is this serving time in the night window (night_from to night_until)?"""
    start, end = _hm(cfg.night_from), _hm(cfg.night_until)
    if start is None or end is None or start == end:
        return False
    if start < end:
        return start <= moment < end
    return moment >= start or moment < end


def notice_hours(cfg: PartyConfig, moment: time) -> int:
    return cfg.notice_hours_night if is_night(cfg, moment) else cfg.notice_hours_day


def notice_text(cfg: PartyConfig) -> str:
    """The policy in words, as the page shows it under the sessions."""
    return (f"We need at least {cfg.notice_hours_day} hours' notice for daytime serving and "
            f"{cfg.notice_hours_night} hours for serving between {clock(cfg.night_from)} and "
            f"{clock(cfg.night_until)}.")


def _now(cfg: PartyConfig) -> datetime:
    return datetime.now(cfg.tz)


def clean(cfg: PartyConfig, raw, *, now: datetime | None = None,
          max_days_ahead: int | None = None) -> tuple[list[dict], str]:
    """The sessions the page sent, checked and in time order; or [] and what
    to tell the customer. `raw` is a list of {meal, date, time, guests}."""
    if not isinstance(raw, list) or not raw:
        return [], "Please add the meal session: its date, serving time and guests."
    if len(raw) > MAX_SESSIONS:
        return [], f"Please keep it to {MAX_SESSIONS} sessions at most, or talk to our team."
    now = now or _now(cfg)
    today = now.date()
    furthest = today + timedelta(days=cfg.max_days_ahead if max_days_ahead is None
                                 else max_days_ahead)
    made, seen = [], set()
    for index, item in enumerate(raw, start=1):
        item = item if isinstance(item, dict) else {}
        meal = " ".join(str(item.get("meal") or "").split())[:MEAL_MAX]
        name = meal or f"Session {index}"
        try:
            when = date.fromisoformat(str(item.get("date") or ""))
        except ValueError:
            return [], f"{name}: please choose the date."
        moment = _hm(str(item.get("time") or ""))
        if moment is None:
            return [], f"{name}: please choose the serving time."
        try:
            guests = int(str(item.get("guests") or "").strip())
        except ValueError:
            return [], f"{name}: please enter how many guests you expect."
        if not meal:
            return [], f"Session {index}: please choose the meal (breakfast, lunch...)."
        if when < today:
            return [], f"{meal}: that date has passed. Please choose another."
        if when > furthest:
            return [], f"{meal}: that date is too far ahead. Please choose an earlier date, " \
                       "or talk to our team."
        if guests < 1 or guests > MAX_GUESTS:
            return [], f"{meal}: please check the number of guests."
        if guests < cfg.min_guests:
            return [], cfg.min_guests_text()
        serving = datetime.combine(when, moment, tzinfo=now.tzinfo)
        needed = notice_hours(cfg, moment)
        if serving - now < timedelta(hours=needed):
            night = is_night(cfg, moment)
            return [], (f"{meal} on {day(when)} at {clock(moment.strftime('%H:%M'))} is too "
                        f"soon: we need at least {needed} hours' notice for "
                        + (f"serving between {clock(cfg.night_from)} and "
                           f"{clock(cfg.night_until)}." if night else "daytime serving.")
                        + " Please choose a later time.")
        key = (when, moment)
        if key in seen:
            return [], f"Two sessions are on {day(when)} at {clock(moment.strftime('%H:%M'))}. " \
                       "Please change one."
        seen.add(key)
        made.append({"meal": meal, "date": when.isoformat(),
                     "time": moment.strftime("%H:%M"), "guests": guests})
    made.sort(key=lambda s: (s["date"], s["time"]))
    return made, ""


def key(session: dict) -> str:
    """A meal session's key on the cart's lines (`session`): its date and
    meal, "2026-12-24|Breakfast". Dishes are chosen per meal (owner, 17 Dec
    2026: an order for breakfast and lunch on the 24th and dinner on the
    26th got the same dishes three times)."""
    return f"{session.get('date') or ''}|{session.get('meal') or ''}"


def keys(order: PartyOrder) -> list[str]:
    """The order's meal keys in order; none when it has one meal or none, so
    its dishes are one list, as before."""
    found = [key(s) for s in (order.meal_sessions or []) if isinstance(s, dict)]
    return found if len(found) > 1 else []


def label(order: PartyOrder, wanted: str | None) -> str:
    """ "Breakfast · Thu 24 Dec, 8:00 AM" for a meal key; "" when unknown."""
    for s in order.meal_sessions or []:
        if isinstance(s, dict) and key(s) == wanted:
            return line(s)
    return ""


def meal_of(order: PartyOrder, wanted, meal_keys: list[str] | None = None) -> str | None:
    """The meal a dish is for: its own, while that meal is on the order; the
    first meal for a dish saved before dishes were chosen per meal (17 Dec
    2026) or whose meal is gone; None when the order has one meal or none."""
    meal_keys = keys(order) if meal_keys is None else meal_keys
    if not meal_keys:
        return None
    return wanted if wanted in meal_keys else meal_keys[0]


def settle(order: PartyOrder) -> bool:
    """Write each dish's meal as meal_of reads it, so the page, the team's
    page and the cart agree on it; a dish then twice in one meal is added
    up. Called before the dishes change. True when anything changed."""
    meal_keys = keys(order)
    items = [item for item in order.items or [] if isinstance(item, dict)]
    kept: dict[tuple, dict] = {}
    changed = len(items) != len(order.items or [])
    for item in items:
        meal = meal_of(order, item.get("session"), meal_keys)
        if (item.get("session") or None) != meal:
            changed = True
            item = {**item, "session": meal} if meal else \
                {k: v for k, v in item.items() if k != "session"}
        place = (meal, item.get("retailer_id"))
        if place in kept:
            changed = True
            kept[place]["quantity"] = int(kept[place].get("quantity") or 0) + \
                int(item.get("quantity") or 0)
        else:
            kept[place] = dict(item)
    if changed:
        order.items = list(kept.values())
    return changed


def _carry(order: PartyOrder, made: list[dict]) -> None:
    """The cart follows a change of meals: a dish stays with its meal when
    that meal is kept (by its date and meal, else at the same place in the
    list); a dish of a meal taken away goes. Going from one meal to several,
    the dishes stay with the first; from several to one, they are merged."""
    old = [key(s) for s in (order.meal_sessions or []) if isinstance(s, dict)]
    new = [key(s) for s in made]
    if not order.items or old == new:
        return
    several = len(new) > 1
    kept: dict[tuple, dict] = {}
    for item in order.items:
        if not isinstance(item, dict):
            continue
        was = item.get("session")
        if not several:
            now = None
        elif was in new:
            now = was
        elif was in old and old.index(was) < len(new):
            now = new[old.index(was)]
        elif was is None and len(old) <= 1:
            now = new[0]
        else:
            continue                                   # its meal was taken away
        place = (now, item.get("retailer_id"))
        if place in kept:                              # two meals merged: add them up
            kept[place]["quantity"] = int(kept[place].get("quantity") or 0) + \
                int(item.get("quantity") or 0)
        else:
            kept[place] = {**item, "session": now} if now else \
                {k: v for k, v in item.items() if k != "session"}
    order.items = list(kept.values())


def apply(order: PartyOrder, made: list[dict]) -> None:
    """Keep the sessions, and the one date, time and guest count read
    everywhere else: the first session's, and the most guests at one."""
    settle(order)            # a dish from before per-meal dishes: the first meal's, then carried
    _carry(order, made)
    order.meal_sessions = made
    first = made[0]
    order.event_date = date.fromisoformat(first["date"])
    order.serving_time = first["time"]
    order.guest_count = max(s["guests"] for s in made)


def of(order: PartyOrder) -> list[dict]:
    """The order's sessions; one made of its date, time and guests for an
    order from before sessions (or none when it has no date yet)."""
    if order.meal_sessions:
        return [s for s in order.meal_sessions if isinstance(s, dict)]
    if order.event_date is None:
        return []
    return [{"meal": "", "date": order.event_date.isoformat(),
             "time": order.serving_time or "", "guests": order.guest_count or 0}]


def line(session: dict) -> str:
    """"Lunch · Fri 25 Dec 2026 · 12:30 PM · 40 guests"."""
    parts = [session.get("meal") or "", day(session.get("date") or ""),
             clock(session.get("time") or "")]
    if session.get("guests"):
        parts.append(f"{session['guests']} guests")
    return " · ".join(p for p in parts if p)


# --- the team's own edit (the admin order page) ---------------------------------------------
def as_text(order: PartyOrder) -> str:
    """The sessions as the admin order page's box shows them, one a line:
    "Lunch, 2026-12-25, 12:30, 40"."""
    return "\n".join(", ".join(str(s.get(k) or "") for k in ("meal", "date", "time", "guests"))
                     for s in (order.meal_sessions or []) if isinstance(s, dict))


def from_text(text: str) -> list[dict]:
    """The admin box back to sessions, in time order. The team may set any
    date and guest count (no notice or fewest-guests check: they agreed it
    with the customer), but each line must be whole. Raises ValueError."""
    made, seen = [], set()
    lines = [line_ for line_ in str(text or "").replace("\r\n", "\n").split("\n") if line_.strip()]
    if len(lines) > MAX_SESSIONS * 2:
        raise ValueError(f"Keep it to {MAX_SESSIONS * 2} sessions at most.")
    for number, raw in enumerate(lines, start=1):
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) != 4:
            raise ValueError(f"Session line {number}: write meal, date, time, guests, such as "
                             "Lunch, 2026-12-25, 12:30, 40.")
        meal, raw_date, raw_time, raw_guests = parts
        meal = " ".join(meal.split())[:MEAL_MAX]
        if not meal:
            raise ValueError(f"Session line {number}: give the meal (Breakfast, Lunch...).")
        try:
            when = date.fromisoformat(raw_date)
        except ValueError:
            raise ValueError(f"Session line {number}: give the date as YYYY-MM-DD.") from None
        moment = _hm(raw_time)
        if moment is None:
            raise ValueError(f"Session line {number}: give the time as HH:MM, such as 12:30.")
        try:
            guests = int(raw_guests.replace(" ", ""))
        except ValueError:
            raise ValueError(f"Session line {number}: guests is a whole number.") from None
        if not 1 <= guests <= MAX_GUESTS:
            raise ValueError(f"Session line {number}: please check the number of guests.")
        if (when, moment) in seen:
            raise ValueError(f"Two sessions are on {day(when)} at "
                             f"{clock(moment.strftime('%H:%M'))}.")
        seen.add((when, moment))
        made.append({"meal": meal, "date": when.isoformat(),
                     "time": moment.strftime("%H:%M"), "guests": guests})
    made.sort(key=lambda s: (s["date"], s["time"]))
    return made
