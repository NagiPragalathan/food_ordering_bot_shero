"""The rest of Party Orders' Dashboard, as SMO India's has it: More detail,
the stuck orders, how the leads converted, the menu charts, the cuisines
chosen, the paid orders still to deliver and the recent orders. Party Orders'
own figures only; party/dashboard.py calls build() with what it has read.

What a party order does not record is not shown: a refund is made in Razorpay
and never written on the order, and a paid one cannot be cancelled here.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PartyEvent, PartyOrder
from app.party import content as c
from app.party import menu as party_menu
from app.party import orders, rules
from app.services import kpi_rates

ZERO = Decimal("0")
OFF_MENU = "Not on the menu now"
NO_CUISINE = "Any cuisine"
# An event this close with no kitchen update yet is stuck.
KITCHEN_DAYS = 1
RECENT = 8
WAITING = 8
CHUNK = 500


def percent(part, whole) -> float:
    return round(float(100 * part / whole), 1) if whole else 0.0


def bars(rows: list[dict], key: str) -> list[dict]:
    """`bar`: each row's length against the longest one."""
    top = max((row[key] for row in rows), default=0)
    for row in rows:
        row["bar"] = percent(row[key], top)
    return rows


async def kitchen_minutes(session: AsyncSession, confirmed: list[PartyOrder]) -> list[float]:
    """Payment to the order's first kitchen update (Kitchen allocated,
    Preparing ... on its page), in minutes, for the orders that have one. Read
    from the timeline: the order itself keeps no time for it."""
    starts = tuple(f"{label} (by " for label in c.FULFILMENT.values())
    paid = {order.id: orders.aware(order.paid_at) for order in confirmed}
    ids, first = list(paid), {}
    for at in range(0, len(ids), CHUNK):
        rows = await session.execute(
            select(PartyEvent.party_id, PartyEvent.at, PartyEvent.detail)
            .where(PartyEvent.kind == "team", PartyEvent.party_id.in_(ids[at:at + CHUNK]))
            .order_by(PartyEvent.at))
        for party_id, when, detail in rows.all():
            if (detail or "").startswith(starts):
                first.setdefault(party_id, orders.aware(when))
    return [max((when - paid[i]).total_seconds() / 60, 0.0) for i, when in first.items()]


def stuck(waiting: list[PartyOrder], today: date) -> list[dict]:
    """Paid orders that need a look: the event day has passed and nobody
    marked it delivered, or it is here and the kitchen has not started."""
    found = []
    for order in waiting:
        if order.event_date is None:
            continue
        if order.event_date < today:
            why = "Event day passed, not marked delivered"
        elif not order.fulfilment and order.event_date <= today + timedelta(days=KITCHEN_DAYS):
            why = ("Event is today" if order.event_date == today else "Event is tomorrow") \
                + ", no kitchen update yet"
        else:
            continue
        found.append({"order": order, "why": why})
    return sorted(found, key=lambda row: (row["order"].event_date, row["order"].number))


def dishes_sold(confirmed: list[PartyOrder], menu: party_menu.PartyMenu) -> dict:
    """Every dish on the confirmed orders, the most ordered first, a dish's
    sizes together. An order quoted for a custom menu lists no dishes."""
    of_line = {dish.size_id(size): dish for dish in menu.dishes for size in dish.sizes}
    rows: dict[tuple, dict] = {}
    for order in confirmed:
        seen = set()
        for line in rules.lines(order):
            dish = of_line.get(line["retailer_id"])
            key = ("menu", dish.code) if dish else ("gone", line["name"])
            cuisine = (dish.cuisine_shown or NO_CUISINE) if dish else OFF_MENU
            row = rows.setdefault(key, {
                "name": dish.name if dish else (line["name"] or "?"), "cuisine": cuisine,
                "slug": (party_menu.slug(dish.cuisine_shown) or party_menu.ANY_CUISINE)
                if dish else "", "quantity": 0, "orders": 0, "revenue": ZERO})
            row["quantity"] += line["quantity"]
            row["revenue"] += line["line_total"]
            if key not in seen:
                row["orders"] += 1
                seen.add(key)
    found = sorted(rows.values(), key=lambda r: (-r["quantity"], -r["orders"], r["name"].lower()))
    total = sum((row["revenue"] for row in found), ZERO)
    cuisines: dict[str, dict] = {}
    for row in found:
        row["share"] = percent(row["revenue"], total)
        group = cuisines.setdefault(row["cuisine"], {"name": row["cuisine"], "quantity": 0})
        group["quantity"] += row["quantity"]
    return {"rows": bars(found, "quantity"), "quantity": sum(r["quantity"] for r in found),
            "revenue": total,
            "cuisines": sorted(cuisines.values(), key=lambda g: (-g["quantity"], g["name"]))}


def live_menu(menu: party_menu.PartyMenu) -> dict:
    """The dishes on sale now, by cuisine, most first."""
    rows = [{"name": tab["name"], "slug": tab["slug"], "live": tab["on_sale"]}
            for tab in party_menu.cuisine_tabs(menu)]
    rows.sort(key=lambda r: (-r["live"], r["name"].lower()))
    return {"rows": bars(rows, "live"), "live": sum(r["live"] for r in rows),
            "cuisines": sum(1 for r in rows if r["live"]), "categories": len(menu.categories())}


async def build(session: AsyncSession, *, confirmed: list[PartyOrder], paid: list[PartyOrder],
                firsts: set, leads: list, came: list, spend: dict | None, same_money: bool,
                menu: party_menu.PartyMenu, today: date) -> dict:
    """`confirmed`: the paid orders of the dates; `paid`: every one ever;
    `firsts`: the ids of each customer's first;
    `leads` and `came`: the leads of the dates and their SQL conditions."""
    def phone(order) -> str:
        return kpi_rates.phone10(order.whatsapp_number) or order.number

    # What was asked for in these dates and never paid.
    started = list((await session.execute(
        select(PartyOrder).where(*came).order_by(PartyOrder.created_at.desc()))).scalars())
    unpaid = [(order, rules.money(order.total or 0) or rules.subtotal(order))
              for order in started if order.paid_at is None]
    unpaid = [(order, value) for order, value in unpaid if value > 0]

    times = await kitchen_minutes(session, confirmed)
    ever: dict[str, int] = {}
    for order in paid:
        ever[phone(order)] = ever.get(phone(order), 0) + 1
    buyers = {phone(order) for order in confirmed}

    # Lead conversion counts people: one who planned twice is one lead.
    people: dict[str, bool] = {}
    for lead in leads:
        if not lead.uploaded:
            key = kpi_rates.phone10(lead.number) or lead.number
            people[key] = people.get(key, False) or lead.paid

    waiting = [order for order in confirmed if not _delivered(order)]
    all_waiting = sorted((order for order in paid if not _delivered(order)),
                         key=lambda o: (o.event_date or date.max, o.number))
    discount = sum((rules.money(o.discount) for o in confirmed), ZERO)
    marketing = None
    if spend is not None and spend["spend"] is not None and not spend.get("partial") \
            and same_money:
        marketing = Decimal(spend["spend"]) + discount

    chosen: dict[str, int] = {}
    for order in started:
        for name in dict.fromkeys(order.cuisines or []):
            chosen[str(name)] = chosen.get(str(name), 0) + 1
    return {
        "unpaid": {"count": len(unpaid), "amount": sum((v for _, v in unpaid), ZERO),
                   "closed": sum(1 for order, _ in unpaid if order.closed_at is not None)},
        "kitchen": {"count": len(times), "median": median(times) if times else None,
                    "slowest": max(times) if times else None},
        "waiting": {"count": len(waiting),
                    "no_update": sum(1 for o in waiting if not o.fulfilment),
                    "steps": [(label, sum(1 for o in waiting if o.fulfilment == key))
                              for key, label in c.FULFILMENT.items() if key != "delivered"]},
        "dish_total": sum((rules.money(o.dish_total) for o in confirmed), ZERO),
        "buyers": len(buyers), "buyers_new": len({phone(o) for o in confirmed if o.id in firsts}),
        "repeat_customers": sum(1 for key in buyers if ever.get(key, 0) > 1),
        "people": len(people), "people_paid": sum(people.values()),
        "marketing": marketing,
        "stuck": stuck(waiting, today),
        "dishes": dishes_sold(confirmed, menu), "live": live_menu(menu),
        "chosen": bars([{"name": name, "count": n} for name, n in sorted(
            chosen.items(), key=lambda kv: (-kv[1], kv[0]))], "count"),
        "chosen_none": sum(1 for order in started if not order.cuisines),
        "to_deliver": all_waiting[:WAITING], "to_deliver_total": len(all_waiting),
        "recent": started[:RECENT],
    }


def _delivered(order: PartyOrder) -> bool:
    return order.delivered_at is not None or order.stage == c.DELIVERED
