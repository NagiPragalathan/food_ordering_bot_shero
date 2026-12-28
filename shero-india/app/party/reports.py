"""Party Orders' Customers, Kitchens and Payouts pages, and the Dashboard's
funnel cards: read from the party orders themselves, so they show Party
Orders' business and nothing of SMO's.

    Customers   everyone who started a party order, by WhatsApp number: their
                orders, how many were paid and for how much, their points
    Kitchens    the business's kitchens (shared with SMO: a party order goes
                to the kitchen that delivers to its address) and the party
                orders each has had, with what is owed for them
    Payouts     what each kitchen is owed for its paid party orders: the PPP
                of the dishes (the party menu's price to Shero), by dates
    Prep sheet  one order's dishes for the kitchen (prep_sheet()), to print:
                by meal, with sizes and quantities, never prices or a phone
    Funnel      the Dashboard's funnel row (funnel()): lead to qualified,
                qualified to order, average order value, repeat orders, the
                executives' conversion and response time, what the reminders
                won back, and paid orders by event type
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Outlet, PartyEvent, PartyOrder
from app.party import content as c
from app.party import nudges, orders, rules

ZERO = Decimal("0.00")
NO_KITCHEN = "No kitchen yet"
# What a card shows when there is nothing to divide by.
NONE = "—"


# --- Customers -------------------------------------------------------------------
def _who(q: str) -> list:
    q = (q or "").strip()
    if not q:
        return []
    return [or_(PartyOrder.customer_name.ilike(f"%{q}%"),
                PartyOrder.profile_name.ilike(f"%{q}%"),
                PartyOrder.whatsapp_number.like(f"%{orders.digits(q) or q}%"))]


async def customer_count(session: AsyncSession, q: str = "") -> int:
    return int(await session.scalar(
        select(func.count(func.distinct(PartyOrder.whatsapp_number))).where(*_who(q))) or 0)


async def customers(session: AsyncSession, *, q: str = "", offset: int = 0,
                    limit: int = 50) -> list[dict]:
    """One page of party customers, the latest active first."""
    paid = PartyOrder.paid_at.is_not(None)
    real = paid & PartyOrder.test_payment.is_(False)
    where = _who(q)
    last = func.max(func.coalesce(PartyOrder.last_activity_at, PartyOrder.created_at))
    rows = (await session.execute(
        select(PartyOrder.whatsapp_number, func.count(PartyOrder.id),
               func.coalesce(func.sum(case((paid, 1), else_=0)), 0),
               func.coalesce(func.sum(case((real, PartyOrder.amount_paid), else_=0)), 0),
               last, func.min(PartyOrder.created_at),
               func.coalesce(func.sum(case((real, 1), else_=0)), 0))
        .where(*where).group_by(PartyOrder.whatsapp_number)
        .order_by(last.desc()).offset(offset).limit(limit))).all()
    numbers = [row[0] for row in rows]
    latest: dict[str, PartyOrder] = {}
    if numbers:
        for order in (await session.execute(
                select(PartyOrder).where(PartyOrder.whatsapp_number.in_(numbers))
                .order_by(PartyOrder.created_at))).scalars():
            latest[order.whatsapp_number] = order
    found = []
    for number, count, paid_count, spent, last_at, first_at, real_paid in rows:
        order = latest.get(number)
        found.append({"number": number, "orders": int(count), "paid": int(paid_count or 0),
                      # Paid for real (not a test payment): such a number can't be deleted.
                      "real_paid": int(real_paid or 0),
                      "spent": rules.money(spent or 0), "last_at": last_at,
                      "first_at": first_at,
                      "name": (order.customer_name or order.profile_name or "") if order else "",
                      "email": (order.email or "") if order else "",
                      # The name they gave (not WhatsApp's), for the edit form.
                      "customer_name": (order.customer_name or "") if order else "",
                      "latest": order.number if order else "",
                      "stage": order.stage if order else ""})
    return found


# --- Kitchens and Payouts -----------------------------------------------------------
@dataclass
class KitchenLine:
    outlet_id: object
    name: str
    code: str = ""
    city: str = ""
    active: bool = True
    orders: int = 0            # every party order sent to it
    open: int = 0              # still open, not paid
    paid: int = 0              # paid (test payments left out)
    sales: Decimal = ZERO      # what those customers paid
    food: Decimal = ZERO       # their dishes, at the menu price
    discount: Decimal = ZERO
    ppp: Decimal = ZERO        # what the kitchen is owed: the dishes at the PPP
    missing_ppp: int = 0       # paid orders with a dish that has no PPP
    rows: list = field(default_factory=list)


def _owed(order: PartyOrder) -> Decimal | None:
    return rules.ppp_total(order)


def _add(line: KitchenLine, order: PartyOrder) -> None:
    line.paid += 1
    line.sales = rules.money(line.sales + (order.amount_paid or order.total or 0))
    line.food = rules.money(line.food + (order.dish_total or 0))
    line.discount = rules.money(line.discount + (order.discount or 0))
    owed = _owed(order)
    every_line_priced = owed is not None and all(
        item["line_ppp"] is not None for item in rules.lines(order))
    if owed is not None:
        line.ppp = rules.money(line.ppp + owed)
    if not every_line_priced:
        line.missing_ppp += 1
    line.rows.append({"order": order, "ppp": owed, "complete": every_line_priced})


async def kitchens(session: AsyncSession) -> list[KitchenLine]:
    """Every kitchen with its party orders (and one line for orders that have
    no kitchen yet, when there are any)."""
    lines: dict[object, KitchenLine] = {}
    for outlet in (await session.execute(
            select(Outlet).order_by(Outlet.is_active.desc(), Outlet.name))).scalars():
        lines[outlet.id] = KitchenLine(outlet.id, outlet.name, outlet.code, outlet.city,
                                       outlet.is_active)
    for order in (await session.execute(select(PartyOrder))).scalars():
        line = lines.get(order.outlet_id)
        if line is None:
            key = order.outlet_id or None
            line = lines.setdefault(key, KitchenLine(
                key, order.outlet_name or NO_KITCHEN, active=key is not None))
        line.orders += 1
        if order.paid_at is None and order.closed_at is None:
            line.open += 1
        if order.paid_at is not None and not order.test_payment:
            _add(line, order)
    return list(lines.values())


PAYOUT_BY = {"paid": "Paid date", "event": "Event date"}


async def payouts(session: AsyncSession, between: list, *,
                  with_tests: bool = False) -> list[KitchenLine]:
    """What each kitchen is owed for the paid party orders in the dates."""
    where = [PartyOrder.paid_at.is_not(None), *between]
    if not with_tests:
        where.append(PartyOrder.test_payment.is_(False))
    names = {o.id: o for o in (await session.execute(select(Outlet))).scalars()}
    lines: dict[object, KitchenLine] = {}
    for order in (await session.execute(
            select(PartyOrder).where(*where)
            .order_by(PartyOrder.event_date, PartyOrder.paid_at))).scalars():
        outlet = names.get(order.outlet_id)
        key = order.outlet_id or None
        line = lines.get(key)
        if line is None:
            line = lines[key] = KitchenLine(
                key, outlet.name if outlet else (order.outlet_name or NO_KITCHEN),
                outlet.code if outlet else "", outlet.city if outlet else "")
        line.orders += 1
        _add(line, order)
    return sorted(lines.values(), key=lambda line: (-line.ppp, line.name))


def payout_totals(lines: list[KitchenLine]) -> dict:
    return {"orders": sum(line.paid for line in lines),
            "sales": rules.money(sum((line.sales for line in lines), ZERO)),
            "food": rules.money(sum((line.food for line in lines), ZERO)),
            "ppp": rules.money(sum((line.ppp for line in lines), ZERO)),
            "missing": sum(line.missing_ppp for line in lines)}


def day(value: date | None) -> str:
    return value.isoformat() if value else ""


# --- The kitchen's prep sheet ---------------------------------------------------------
def dish_and_size(name: str) -> tuple[str, str]:
    """A cart line's name as the dish and its size: the party menu names a
    line "Veg Biryani · Large tray" (menu.Dish.line_name); a dish from before
    sizes has no size."""
    dish, sep, size = (name or "").rpartition(" · ")
    return (dish, size) if sep and dish else (name or "", "")


def _customer_first(order: PartyOrder) -> str:
    """Their first name only, or "—" (never "there", nor their number)."""
    name = order.customer_name or order.profile_name
    return c.first_name(name) if (name or "").strip() else NONE


def _sheet_sessions(order: PartyOrder) -> list[dict]:
    from app.party import sessions as meal_sessions

    return [{"meal": s.get("meal") or "", "day": meal_sessions.day(s.get("date") or ""),
             "time": meal_sessions.clock(s.get("time") or ""), "guests": s.get("guests") or ""}
            for s in meal_sessions.of(order)]


def _sheet_meals(order: PartyOrder) -> list[dict]:
    """The dishes by meal (rules.groups: one group, no label, for an order
    with one meal), each with its size and quantity; no prices."""
    meals = []
    for group in rules.groups(order):
        dishes = []
        for line in group["lines"]:
            dish, size = dish_and_size(line["name"])
            dishes.append({"dish": dish, "size": size, "quantity": line["quantity"]})
        meals.append({"label": group["label"], "dishes": dishes,
                      "quantity": sum(d["quantity"] for d in dishes)})
    return meals


def _sheet_custom(order: PartyOrder) -> dict:
    """The customised quote they asked for, as the kitchen needs it: the
    items (size, quantity, meal), dietary and cuisine wishes, the note."""
    custom = orders.custom_of(order)
    items = [{"dish": item["name"], "size": item.get("size") or "",
              "quantity": item.get("quantity") or "",
              "meal": orders.meal_short(item.get("session"))}
             for item in custom.get("items") or []]
    return {"items": items,
            "diet": ", ".join(orders.DIETS[d] for d in custom.get("diet") or []
                              if d in orders.DIETS),
            "cuisines": ", ".join(custom.get("cuisines") or []),
            "note": custom.get("note") or ""}


def prep_sheet(order: PartyOrder) -> dict:
    """One party order as the kitchen's prep sheet: the event, the kitchen,
    where it goes, who for (first name only), the dishes by meal with their
    size and quantity, and what they asked for besides. No prices, no PPP,
    no phone number: the sheet is handed to the kitchen."""
    from app.party import menu as party_menu

    address = ", ".join(part for part in (order.address, order.postal_code) if part)
    return {
        "number": order.number,
        "event_type": order.event_type or "",
        "sessions": _sheet_sessions(order),
        "guests": order.guest_count or "",
        "kitchen": order.outlet_name or NO_KITCHEN,
        "address": address,
        "first_name": _customer_first(order),
        "food": party_menu.FOOD_SHORT.get(order.food_preference or "", ""),
        "cuisines": ", ".join(order.cuisines or []),
        "meals": _sheet_meals(order),
        "custom": _sheet_custom(order),
        "customisation": bool(order.customisation),
        "special_instructions": order.special_instructions or "",
        "paid": order.is_paid,
    }


# --- The Dashboard's funnel cards ----------------------------------------------------
# Qualified: the event details and a delivery location are in, so the menu
# opened (PO_MENU_VIEWED) - or any stage after it.
QUALIFIED_FROM = c.FUNNEL.index(c.MENU_VIEWED)
# Went to an executive: reached one of these, or had an executive's task.
EXECUTIVE_STAGES = (c.BULK_REVIEW, c.EXECUTIVE)
# The event types listed by name on their card; the rest are "Other".
TOP_EVENT_TYPES = 4
OTHER = "Other"
# A task closed by the customer's own move (they came back, changed the
# order or paid) is not the team answering: left out of the response time.
BY_CUSTOMER = "the customer"


def reminders_sent(order: PartyOrder) -> int:
    """How many reminders the order has had, all stages together. Keys with
    a colon ("PO_CART_CREATED:escalated", "feedback:waiting") are marks, not
    counts, and are left out."""
    total = 0
    for key, value in (order.nudges_sent or {}).items():
        if ":" in str(key):
            continue
        try:
            total += max(int(value or 0), 0)
        except (TypeError, ValueError):
            continue
    return total


def next_follow_up(order: PartyOrder, cfg) -> str:
    """When the order is followed up next, for the CSV and the CRM: the Later
    date they asked for ("24 Dec, 10:00 AM"); else what happens next by
    itself, as the order's page says it ("Reminder 2 at Fri 19 Dec, 06:30 PM",
    "To an executive at ..."); "" when nothing is due (paid, closed)."""
    if order.followup_at is not None:
        return orders.aware(order.followup_at).astimezone(cfg.tz).strftime("%d %b, %I:%M %p")
    return nudges.next_nudge(order, cfg)


def created_between(first: date | None, last: date | None, tz) -> list:
    """Party orders started (created) on the local days from `first` to
    `last` in `tz`, both included; an open end is no limit."""
    def start(local_day: date) -> datetime:
        return datetime.combine(local_day, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
    where = []
    if first:
        where.append(PartyOrder.created_at >= start(first))
    if last:
        where.append(PartyOrder.created_at < start(last + timedelta(days=1)))
    return where


def percent(part: int, whole: int) -> str:
    """"42%"; "—" when there is nothing to count."""
    if not whole:
        return NONE
    return f"{round(100 * part / whole)}%"


def duration(minutes: float | None) -> str:
    """"45 min", "2 h 5 min", "3 h"; "—" when there is none."""
    if minutes is None:
        return NONE
    whole = int(round(minutes))
    hours, rest = divmod(whole, 60)
    if not hours:
        return f"{rest} min"
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _real_paid(order: PartyOrder) -> bool:
    """Paid, and not with a test payment (as the Dashboard's other cards)."""
    return order.paid_at is not None and not order.test_payment


def _qualified(order: PartyOrder) -> bool:
    reached = [order.stage, *(order.stage_times or {})]
    return any(stage in c.FUNNEL and c.FUNNEL.index(stage) >= QUALIFIED_FROM
               for stage in reached)


def _to_executive(order: PartyOrder, had_task: set) -> bool:
    reached = {order.stage, *(order.stage_times or {})}
    return (bool(reached & set(EXECUTIVE_STAGES)) or order.needs_executive
            or order.id in had_task)


def _event_types(paid: list[PartyOrder]) -> list[tuple[str, int]]:
    """Paid orders by event type, the most first; past the top few, "Other"."""
    counts: dict[str, int] = {}
    for order in paid:
        name = " ".join((order.event_type or "").split()) or OTHER
        counts[name] = counts.get(name, 0) + 1
    named = sorted(((n, k) for n, k in counts.items() if n != OTHER),
                   key=lambda pair: (-pair[1], pair[0].casefold()))
    shown, rest = named[:TOP_EVENT_TYPES], named[TOP_EVENT_TYPES:]
    other = counts.get(OTHER, 0) + sum(k for _, k in rest)
    return shown + ([(OTHER, other)] if other else [])


async def _repeat_count(session: AsyncSession, paid: list[PartyOrder]) -> int:
    """How many of these paid orders came from a number that had paid for a
    party order before (any time before, test payments left out)."""
    numbers = {order.whatsapp_number for order in paid}
    if not numbers:
        return 0
    earliest: dict[str, datetime] = {}
    for number, paid_at in (await session.execute(
            select(PartyOrder.whatsapp_number, func.min(PartyOrder.paid_at))
            .where(PartyOrder.whatsapp_number.in_(numbers), PartyOrder.paid_at.is_not(None),
                   PartyOrder.test_payment.is_(False))
            .group_by(PartyOrder.whatsapp_number))).all():
        earliest[number] = orders.aware(paid_at)
    return sum(1 for order in paid
               if earliest.get(order.whatsapp_number) is not None
               and earliest[order.whatsapp_number] < orders.aware(order.paid_at))


async def _team_events(session: AsyncSession, created: list) -> list[tuple]:
    """The executive-task events (raised and closed) of the orders in the dates."""
    return list((await session.execute(
        select(PartyEvent.party_id, PartyEvent.data)
        .join(PartyOrder, PartyOrder.id == PartyEvent.party_id)
        .where(PartyEvent.kind == "team", *created))).all())


async def funnel(session: AsyncSession, first: date | None, last: date | None, tz) -> dict:
    """The Dashboard's funnel cards for the party orders started between the
    dates: {"cards": [{"key", "label", "value", "hint"}], "event_types":
    [(event type, paid orders)]}. A card with nothing to divide by shows "—"."""
    created = created_between(first, last, tz)
    leads = list((await session.execute(select(PartyOrder).where(*created))).scalars())
    paid = [order for order in leads if _real_paid(order)]
    qualified = [order for order in leads if _qualified(order)]

    team = await _team_events(session, created)
    had_task = {party_id for party_id, data in team if (data or {}).get("task")}
    # How long each task the team closed stayed open (orders.resolve keeps it).
    waits = [float(data["minutes"]) for _, data in team
             if isinstance((data or {}).get("minutes"), (int, float))
             and (data or {}).get("by") != BY_CUSTOMER]
    to_executive = [order for order in leads if _to_executive(order, had_task)]
    reminded = [order for order in leads if reminders_sent(order) > 0]

    takings = rules.money(sum((Decimal(str(order.amount_paid if order.amount_paid is not None
                                           else order.total or 0)) for order in paid), ZERO))
    repeat = await _repeat_count(session, paid)

    def paid_of(group: list[PartyOrder]) -> int:
        return sum(1 for order in group if _real_paid(order))

    cards = [
        {"key": "qualified", "label": "Lead → qualified",
         "value": percent(len(qualified), len(leads)),
         "hint": f"{len(qualified)} of {len(leads)} leads gave the event and location "
                 "(reached the menu)"},
        {"key": "converted", "label": "Qualified → order",
         "value": percent(paid_of(qualified), len(qualified)),
         "hint": f"{paid_of(qualified)} of {len(qualified)} qualified leads paid"},
        {"key": "aov", "label": "Average order value",
         "value": rules.show(takings / len(paid)) if paid else NONE,
         "hint": f"amount paid ÷ {len(paid)} paid order{'' if len(paid) == 1 else 's'}"},
        {"key": "repeat", "label": "Repeat order rate",
         "value": percent(repeat, len(paid)),
         "hint": f"{repeat} of {len(paid)} paid orders from a number that had paid before"},
        {"key": "executive", "label": "Executive conversion",
         "value": percent(paid_of(to_executive), len(to_executive)),
         "hint": f"{paid_of(to_executive)} of {len(to_executive)} orders that went to an "
                 "executive paid"},
        {"key": "sla", "label": "Average response time",
         "value": duration(sum(waits) / len(waits) if waits else None),
         "hint": f"how long an executive's task stayed open, {len(waits)} closed by the team"},
        {"key": "recovery", "label": "Retargeting recovery",
         "value": percent(paid_of(reminded), len(reminded)),
         "hint": f"{paid_of(reminded)} of {len(reminded)} orders sent a reminder paid"},
    ]
    return {"cards": cards, "event_types": _event_types(paid), "top": TOP_EVENT_TYPES,
            "leads": len(leads), "paid": len(paid), "takings": takings}
