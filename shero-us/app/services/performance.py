"""The SMO US Dashboard's performance overview (owner, 18 Dec 2026): the
modules at the top of the page, in the owner's layout.

  KPI row          ad spend, total leads, CPL, booked, delivered, revenue, ROAS
  Order status     delivered / open / cancelled as one bar, with what is behind each
  Customer mix     completed orders and revenue from new and existing customers
  Cuisine          revenue and orders per cuisine
  Target           monthly targets (services/targets.py) against what was done
  Day-wise         ad spend, leads, CPL, booked, delivered, revenue, ROAS per day
  Funnels          the new enquiries (WhatsApp), reorder and uploaded leads funnels, with the largest drop

Every order figure is the whole US business's (services/all_orders.py:
WhatsApp bot + shero.us website + party, delivery day, US Eastern), filtered
by the Dashboard's channel switch. Leads, ad spend, CPL and the funnels are
the WhatsApp bot's: the website reports no leads to us, so its column says
so instead of a made-up zero. Nothing here reads the database: the route
hands in what it loaded, so the figures are the KPI cards' own.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.services.all_orders import Combined, Row

ZERO = Decimal(0)
CENT = Decimal("0.01")


# The KPI cards, in the owner's order: the default before the team arranges them.
# "conversion": new customer conversion, first orders from new customers ÷ new
# leads; "repeat-rate": customers who ordered again ÷ all who ever ordered
# (client review, 28 Dec 2026; services/kpi_rates.py). A dashboard shows the ones it fills.
KPI_KEYS = ["ad-spend", "leads", "cpl", "booked", "delivered", "new-orders", "repeat-orders",
            "revenue", "roas", "cost-per-order", "conversion", "repeat-rate"]


def kpi_order(saved: str | None) -> list[str]:
    """The team's saved order (DASHBOARD_KPI_ORDER): known keys once each, in
    their saved places; a card added since (not in the saved order) goes last."""
    picked = []
    for key in (saved or "").split(","):
        key = key.strip()
        if key in KPI_KEYS and key not in picked:
            picked.append(key)
    return picked + [k for k in KPI_KEYS if k not in picked]


def ratio(a, b, places: str = "0.01") -> Decimal | None:
    """a ÷ b, rounded half up; None when b is nothing (never a made-up 0)."""
    if not b:
        return None
    return (Decimal(a) / Decimal(b)).quantize(Decimal(places), ROUND_HALF_UP)


def share(part, whole) -> Decimal | None:
    """part as a percentage of whole, one decimal (11.5%)."""
    if not whole:
        return None
    return (Decimal(part) * 100 / Decimal(whole)).quantize(Decimal("0.1"), ROUND_HALF_UP)


@dataclass
class Kpis:
    ad_spend: Decimal | None       # None: Meta not set up, not readable, or not the bot's channel
    leads: int | None              # the WhatsApp bot's leads (Total leads); None off the bot's channels
    cpl_leads: int | None          # the leads the CPL divides by; None: not known
    website_leads: int | None      # the website reports none to us: always None for now
    cpl: Decimal | None
    booked: int
    delivered: int
    revenue: Decimal
    roas: Decimal | None           # revenue ÷ ad spend
    # Ad spend ÷ the WhatsApp bot's delivered orders: the bot's ads win the
    # bot's orders (owner, 18 Dec 2026: the card from before, back).
    cost_per_order: Decimal | None = None


def kpis(combined: Combined, bot: bool, leads: int | None, spend: Decimal | None,
         cpl_leads: int | None) -> Kpis:
    """`cpl_leads`: the leads the ad spend is divided by. SMO US: the Meta ad
    leads alone; SMO India: every lead (metrics.counts_uploaded)."""
    t = combined.total
    spend = spend if bot else None
    smo = combined.by_channel.get("smo")
    bot_orders = smo.completed if smo else 0
    leads = leads if bot else None
    cpl_leads = cpl_leads if bot else None
    return Kpis(ad_spend=spend, leads=leads, cpl_leads=cpl_leads, website_leads=None,
                cpl=ratio(spend, cpl_leads) if spend is not None and cpl_leads else None,
                booked=t.orders, delivered=t.completed, revenue=t.revenue,
                roas=ratio(t.revenue, spend) if spend else None,
                cost_per_order=ratio(spend, bot_orders) if spend is not None and bot_orders else None)


def out_for_delivery(rows: list[Row]) -> tuple[int, Decimal]:
    """Open orders already on their way (ours: Out for Delivery; the website's: out_for_delivery)."""
    on_way = [r for r in rows if r.bucket == "open"
              and r.status.lower().replace("_", " ") == "out for delivery"]
    return len(on_way), sum((r.total for r in on_way), ZERO).quantize(CENT)


def order_status(combined: Combined, rows: list[Row], refunds: int, refunded: Decimal) -> dict:
    t = combined.total
    out_count, out_total = out_for_delivery(rows)
    parts = [("delivered", "Delivered", t.completed), ("open", "Open", t.open),
             ("cancelled", "Cancelled", t.cancelled)]
    return {"booked": t.orders,
            "parts": [{"key": k, "label": label, "count": n, "share": share(n, t.orders)}
                      for k, label, n in parts],
            "open_paid": t.open_paid, "open_paid_total": t.open_paid_total,
            "open_unpaid": t.open_unpaid, "open_unpaid_total": t.open_unpaid_total,
            "out_for_delivery": out_count, "out_for_delivery_total": out_total,
            "cancelled_total": t.cancelled_total, "cancelled_unpaid": t.cancelled_unpaid,
            "refunds": refunds, "refunded": refunded}


def customer_mix(combined: Combined) -> dict:
    """New and existing customers' orders, each a share of the two together:
    SMO US's delivered orders, SMO India's booked (paid) orders. (Against
    delivered alone, India's 7 new of 11 booked read as 175%.)"""
    t = combined.total
    whole = t.new_customers + t.existing_customers
    return {"total": whole,
            "new": {"orders": t.new_customers, "revenue": t.new_revenue,
                    "share": share(t.new_customers, whole)},
            "existing": {"orders": t.existing_customers, "revenue": t.existing_revenue,
                         "share": share(t.existing_customers, whole)}}


def cuisines(combined: Combined) -> list[dict]:
    """Largest revenue first; each bar against the largest."""
    rows = sorted(combined.by_cuisine, key=lambda r: -r["revenue"])
    top = rows[0]["revenue"] if rows else ZERO
    return [{**r, "bar": float(r["revenue"] / top * 100) if top else 0.0,
             "share": share(r["revenue"], combined.total.revenue)} for r in rows]


def days(combined: Combined, leads_by_day: dict[date, int] | None,
         spend_by_day: dict[date, Decimal] | None,
         steps_by_day: dict[date, dict] | None = None,
         cpl_leads_by_day: dict[date, int] | None = None) -> tuple[list[dict], dict]:
    """One row per day with anything in it (spend, leads, a funnel step, an
    order), and the totals. Leads, spend and steps are absent (None) when
    they are not this view's. Steps (metrics.daily_steps) follow the
    Dashboard's Count by, so each step's column adds up to the funnel's.
    `cpl_leads_by_day`: the leads the spend is divided by, when not every
    lead (SMO US: the Meta ad leads)."""
    if cpl_leads_by_day is None:
        cpl_leads_by_day = leads_by_day
    orders = {d["day"]: d for d in combined.by_day}
    every = set(orders) | set(leads_by_day or {}) | set(spend_by_day or {}) | set(steps_by_day or {})
    out = []
    for day in sorted(every):
        f = orders[day]["figures"] if day in orders else None
        spend = (spend_by_day or {}).get(day) if spend_by_day is not None else None
        leads = (leads_by_day or {}).get(day, 0) if leads_by_day is not None else None
        cpl_leads = (cpl_leads_by_day or {}).get(day, 0)
        booked, delivered = (f.orders, f.completed) if f else (0, 0)
        revenue = f.revenue if f else ZERO
        steps = (steps_by_day or {}).get(day, {}) if steps_by_day is not None else None
        # revenue alone: an order paid on an earlier day, delivered on this one.
        if not (booked or delivered or revenue or leads or spend or any((steps or {}).values())):
            continue
        out.append({"day": day, "spend": spend, "leads": leads, "steps": steps,
                    "cpl": ratio(spend, cpl_leads) if spend and cpl_leads else None,
                    "booked": booked, "delivered": delivered, "revenue": revenue,
                    "roas": ratio(revenue, spend) if spend else None,
                    "channels": orders[day]["channels"] if day in orders else {}})
    spend_total = sum((d["spend"] or ZERO for d in out), ZERO) if spend_by_day is not None else None
    leads_total = sum(d["leads"] or 0 for d in out) if leads_by_day is not None else None
    cpl_leads_total = sum((cpl_leads_by_day or {}).values())
    revenue_total = sum((d["revenue"] for d in out), ZERO)
    step_totals = None
    if steps_by_day is not None:
        step_totals = {}
        for d in out:
            for stage, n in (d["steps"] or {}).items():
                step_totals[stage] = step_totals.get(stage, 0) + n
    totals = {"spend": spend_total, "leads": leads_total, "steps": step_totals,
              "cpl": ratio(spend_total, cpl_leads_total) if spend_total and cpl_leads_total else None,
              "booked": sum(d["booked"] for d in out), "delivered": sum(d["delivered"] for d in out),
              "revenue": revenue_total,
              "roas": ratio(revenue_total, spend_total) if spend_total else None}
    return out, totals


def funnel(rows: list[dict], link=None) -> dict:
    """Steps with their share of the first step, and the largest drop between
    two steps (where most people are lost). A step that outnumbers the first
    (counted by when each step happened) gets no share."""
    if not rows:
        return {"steps": [], "drop": None}
    top = rows[0]["count"]
    steps = []
    for r in rows:
        pct = share(r["count"], top)
        steps.append({**r, "href": link(r) if link else None,
                      "share": pct if pct is not None and pct <= 100 else None,
                      "bar": min(float(r["count"]) / top * 100, 100.0) if top else (100.0 if r["count"] else 0.0)})
    drop = None
    for before, after in zip(steps, steps[1:]):
        lost = before["count"] - after["count"]
        if lost > 0 and (drop is None or lost > drop["lost"]):
            drop = {"lost": lost, "from": before["stage"], "to": after["stage"]}
    return {"steps": steps, "drop": drop}
