"""The Dashboard's "Download report": one spreadsheet for a date range.

Summary carries the Dashboard's own figures (services/metrics.py, one
calculation for both), each with how it is counted. The sheets after it list
the rows behind them, so every figure can be checked by adding up a column:

- Orders: every real paid order paid in the range (count = Paid orders, the
  Kept column adds up to Revenue, Discount to Discounts).
- Leads: everyone who first messaged in the range (count = Leads; "Paid" yes
  = the paying leads behind Lead conversion).
- Refunds: money given back in the range (adds up to Refunded).
- Funnel, Came in, Cuisines: as the Dashboard shows them.

Times are the business's own (report timezone), as real dates a spreadsheet
sorts. Test-page payments are in none of it.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import locale, tenants
from app.core.config import settings
from app.db.models import Customer, Order, Outlet
from app.services import locations, metrics, repeat
from app.sft import periods

HEAD = Font(bold=True, color="FFFFFF")
HEAD_FILL = PatternFill("solid", fgColor="0F766E")
BOLD = Font(bold=True)
MUTED = Font(color="6B7280")
WHEN = "yyyy-mm-dd hh:mm"


def _local(value: datetime | None, zone: ZoneInfo) -> datetime | None:
    """A naive local time for the cell (spreadsheets have no timezones)."""
    if value is None:
        return None
    if value.tzinfo is None:                     # SQLite hands back naive UTC
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(zone).replace(tzinfo=None)


def _num(value) -> float | None:
    return None if value is None else float(Decimal(value))


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


class _Sheet:
    """A sheet with a header row, typed columns and safe text."""

    def __init__(self, wb: Workbook, title: str, columns: list[tuple[str, str, int]], *, first=False):
        self.ws = wb.active if first else wb.create_sheet()
        self.ws.title = title
        self.kinds = [kind for _, kind, _ in columns]
        self.ws.append([name for name, _, _ in columns])
        for i, (_, _, width) in enumerate(columns, start=1):
            cell = self.ws.cell(row=1, column=i)
            cell.font, cell.fill = HEAD, HEAD_FILL
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            self.ws.column_dimensions[get_column_letter(i)].width = width
        self.ws.freeze_panes = "A2"

    def add(self, values: list, font: Font | None = None) -> None:
        r = self.ws.max_row + 1
        for i, (value, kind) in enumerate(zip(values, self.kinds), start=1):
            cell = self.ws.cell(row=r, column=i, value=value)
            safe_text(cell)
            if kind == "money":
                cell.number_format = money_format()
            elif kind == "when":
                cell.number_format = WHEN
            elif kind == "pct":
                cell.number_format = "0%"
            if font:
                cell.font = font

    def done(self) -> None:
        if self.ws.max_row > 1:
            self.ws.auto_filter.ref = self.ws.dimensions


def safe_text(cell) -> None:
    """Text from customers ("=HYPERLINK(...)" as a name) stays text, never a formula."""
    if isinstance(cell.value, str) and cell.value[:1] in ("=", "+", "-", "@"):
        cell.data_type = "s"


def money_format() -> str:
    """Amounts as numbers, shown in this business's currency."""
    return f'"{locale.symbol()}"#,##0.00'


async def workbook(session: AsyncSession, rng: periods.Range, by: str, *,
                   with_spend: bool = False, channel: str = "all") -> bytes:
    zone = ZoneInfo(settings.report_timezone)
    s = await metrics.summary(session, rng, by, with_spend=with_spend)
    wb = Workbook()
    _summary(wb, s, zone)
    await _orders(wb, session, rng, zone)
    if metrics.revenue_on_delivery() and not metrics.on_delivery():
        # SMO India: revenue is from the orders delivered in the dates, not the
        # paid ones above, so its orders get their own sheet.
        await _orders(wb, session, rng, zone, revenue=True)
    await _repeat_customers(wb, session, rng, zone)
    await _leads(wb, session, rng, zone)
    await _refunds(wb, session, rng, zone)
    _funnel(wb, s)
    if s.came_in:
        _came_in(wb, s)
    _cuisines(wb, s)
    if s.campaigns is not None:
        _campaigns(wb, s.campaigns)
    await _whole_business(wb, session, rng, channel, s)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _summary(wb: Workbook, s: metrics.Summary, zone: ZoneInfo) -> None:
    rng, st = s.rng, s.stats
    delivered = st.get("order_basis") == "delivered"
    ws = wb.active
    ws.title = "Summary"
    if rng.first and rng.last:
        dates = f"{rng.first:%d %b %Y} to {rng.last:%d %b %Y}"
    elif rng.first:
        dates = f"From {rng.first:%d %b %Y}"
    else:
        dates = "All time"
    basis = ("By conversion date: each sale and each step on the day it happened, "
             "whenever the lead came in") if s.by_event else \
            ("By the date leads came in (orders and revenue by "
              + ("delivery day)" if delivered else
                 "payment date and delivery date)" if st["revenue_on_delivery"] else "payment date)")
             if rng.first or rng.last else "All time")
    made = datetime.now(zone).strftime("%Y-%m-%d %H:%M")
    for row in ([f"{tenants.current().name} report"], ["Dates", f"{rng.label} · {dates}"],
                ["Counted", basis],
                ["Timezone", settings.report_timezone if not delivered else
                 f"Leads: {settings.report_timezone}. Orders and revenue: {st['order_timezone']}"],
                ["Made", made], []):
        ws.append(row)
    ws["A1"].font = Font(bold=True, size=14)
    for r in range(2, 6):
        ws.cell(row=r, column=1).font = MUTED

    header = ws.max_row + 1
    ws.append(["Figure", "Value", "How it is counted"])
    for c in range(1, 4):
        ws.cell(row=header, column=c).font, ws.cell(row=header, column=c).fill = HEAD, HEAD_FILL

    avg = st["average_order"]
    by_delivery = st["revenue_on_delivery"] and not delivered      # SMO India
    orders_label = "Completed orders" if delivered else "Paid orders"
    orders_how = ("Real paid orders that were delivered, each on its delivery day (US Eastern), "
                  "as the shero.us website counts them (Orders sheet, Counted on). Test payments, "
                  "cancelled, unpaid and not-yet-delivered orders are not counted."
                  if delivered else
                  "Real paid orders, on the day paid (Orders sheet). Test payments are not counted.")
    converted_how = ("Customers with a real paid order in these dates, whenever they came in"
                     f" ({s.new_buyers} new + {st['converted'] - s.new_buyers} earlier leads:"
                     " see Came in)") if s.by_event else \
        "Of these dates' leads, those with a real paid order (whenever)"
    everyone = st["counts_uploaded"]        # SMO US: uploaded people are in Total leads
    rows = ([("Total leads", st["total_leads"], "int",
              "Everyone who came in in these dates: the leads who messaged plus the uploaded people "
              "(the two rows below)")] if everyone else []) + [
        ("Leads", st["leads"], "int",
         "The food business's leads who first messaged the bot in these dates (Leads sheet). "
         "Conversion, the funnel and cuisines are over these. Shero Food Training leads are on "
         "SFT's own dashboard."),
        ("  from a Meta ad", st["meta_leads"], "int", "Leads who came from a Meta ad (Came from = Meta Ad)"),
        ("Uploaded" if everyone else "Uploaded (not leads)", st["uploaded"], "int",
         "People added from an uploaded list in these dates: "
         + ("in Total leads, not in conversion or cost per lead" if everyone else
            "not counted in Leads, conversion or cost per lead")),
        (orders_label, st["paid_orders"], "int", orders_how),
        ("Revenue", _num(st["revenue"]), "money",
         f"What the {st['revenue_orders']} order(s) delivered in these dates kept, on the day delivered, "
         "whenever they were paid: total minus any part refund (Revenue sheet, Kept column)" if by_delivery else
         f"What the {orders_label.lower()} kept: total minus any part refund (Orders sheet, Kept column)"),
        ("Average order", _num(avg), "money",
         "What the paid orders kept (Orders sheet) / Paid orders" if by_delivery else f"Revenue / {orders_label}"),
        ("Discounts given", _num(st["discount"]), "money",
         f"Coupons and loyalty the {orders_label.lower()} were given (Orders sheet, Discount column)"),
        ("Refunded", _num(st["refunded"]), "money",
         f"Money given back on {st['refunded_orders']} order(s), on the day it went back (Refunds sheet)"),
        ("Converted (customers who paid)", st["converted"], "int", converted_how),
        ("Lead conversion", (st["cohort_paid"] / st["customers"]) if st["customers"] else None, "pct",
         f"{st['cohort_paid']} of {st['customers']} food leads from these dates have paid so far "
         "(Leads sheet, For = Food and Paid = Yes)"),
        ("Repeat customers", st["repeat"], "int",
         ("Customers with a completed order in these dates and 2 or more completed orders in all "
          if delivered else "Customers who paid in these dates and have 2 or more paid orders in all ")
         + "(Repeat customers sheet: each one's order dates, reorders and days between orders)"),
        ("Revenue, last 30 days", _num(st["revenue_30d"]), "money",
         "The 30 days up to today, whatever dates the report covers"),
    ]
    if delivered:
        rows += [
            ("Paid, awaiting delivery", st["awaiting_orders"], "int",
             f"Paid, not delivered yet, due in these dates or paid in them: "
             f"{locale.money(st['awaiting_total'])}. Not in Completed orders or Revenue yet."),
            ("Open / unpaid", st["unpaid_orders"], "int",
             f"Placed in these dates and never paid (link sent, expired): "
             f"{locale.money(st['unpaid_total'])}. Never counted."),
        ]
    if s.ads is not None:
        if s.ads.error is None:
            rows += [
                ("Ad spend (Meta)", _num(s.ads.total), "money", "Read from Meta for the same dates"),
                ("Cost per lead (CPL)", _num(s.costs and s.costs["cpl"]), "money",
                 "Ad spend / leads from this business's Meta ads" if everyone else
                 "Ad spend / every lead (the Leads figure)"),
                ("Cost per Meta lead", _num(s.costs and s.costs["per_lead"]), "money",
                 "Ad spend / leads from a Meta ad"),
                (f"Cost per {'completed' if delivered else 'paid'} order",
                 _num(s.costs and s.costs["per_order"]), "money",
                 f"Ad spend / {orders_label.lower()}"),
                ("Ads + discounts", _num(s.costs and s.costs["marketing"]), "money",
                 "What winning these orders cost in all"),
            ]
        else:
            rows.append(("Ad spend (Meta)", None, "int", f"Could not be read from Meta: {s.ads.error}"))
    for label, value, kind, how in rows:
        ws.append([label, value, how])
        cell = ws.cell(row=ws.max_row, column=2)
        cell.number_format = {"money": money_format(), "pct": "0%", "int": "0"}[kind]
        ws.cell(row=ws.max_row, column=1).font = BOLD
        ws.cell(row=ws.max_row, column=3).alignment = Alignment(wrap_text=True, vertical="top")
        safe_text(ws.cell(row=ws.max_row, column=3))
    ws.column_dimensions["A"].width = 32
    ws.column_dimensions["B"].width = 16
    ws.column_dimensions["C"].width = 90


async def _paid_counts(session: AsyncSession, ids: list) -> dict:
    """Per customer: every real paid order's (paid day, order id), oldest first."""
    out: dict = {}
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        rows = await session.execute(
            select(Order.customer_id, metrics.paid_on(), Order.id)
            .where(Order.customer_id.in_(part), *metrics.real_paid()))
        for cid, when, oid in rows:
            out.setdefault(cid, []).append((when, oid))
    for v in out.values():
        v.sort(key=lambda t: (t[0] is None, t[0]))
    return out


def _items(items: list) -> tuple[int, str]:
    lines = [i for i in (items or []) if isinstance(i, dict)]
    count = sum(int(i.get("quantity") or 1) for i in lines)
    return count, ", ".join(f"{int(i.get('quantity') or 1)}× {i.get('name') or '?'}" for i in lines)


async def _orders(wb: Workbook, session: AsyncSession, rng: periods.Range, zone: ZoneInfo,
                  revenue: bool = False) -> None:
    """The orders the figures count; `revenue`: those the Revenue is from."""
    counted, day, on_delivery = (
        (metrics.revenue_in(rng), metrics.revenue_day(), metrics.revenue_on_delivery()) if revenue else
        (metrics.orders_in(rng), metrics.order_day(), metrics.on_delivery()))
    sheet = _Sheet(wb, "Revenue" if revenue else "Orders", [
        ("Order", "text", 14), ("Paid at", "when", 17), ("Customer", "text", 22),
        ("WhatsApp", "text", 16), ("Came in", "when", 17), ("Came in (group)", "text", 14),
        ("Came from", "text", 12), ("Ad", "text", 26), ("Customer's order", "text", 10),
        ("State", "text", 14), ("ZIP / PIN", "text", 10), ("Kitchen", "text", 20),
        ("Items", "int", 7), ("What they ordered", "text", 40),
        ("Dishes", "money", 11), ("Delivery", "money", 10), ("Tax", "money", 9),
        ("Discount", "money", 10), ("Promo code", "text", 12), ("Total", "money", 11),
        ("Refunded", "money", 10), ("Kept", "money", 11), ("Stage", "text", 18),
        ("Counted on", "when", 17),
    ])
    rows = (await session.execute(
        select(Order, Customer, Outlet.name)
        .join(Customer, Customer.id == Order.customer_id)
        .outerjoin(Outlet, Outlet.id == Order.outlet_id)
        .where(*counted).order_by(day, Order.order_number))).all()
    count_zone = ZoneInfo((metrics.revenue_range if revenue else metrics.order_range)(rng).tz)
    history = await _paid_counts(session, list({c.id for _, c, _ in rows}))
    country = locations.country_code()
    totals = {"discount": Decimal(0), "total": Decimal(0), "refund": Decimal(0), "kept": Decimal(0)}
    for o, c, kitchen in rows:
        place = [oid for _, oid in history.get(c.id, [])]
        nth = _ordinal(place.index(o.id) + 1) if o.id in place else ""
        count, what = _items(o.items)
        zip_code = o.postal_code or c.postal_code
        refund = Decimal(o.refund_amount or 0)
        kept = Decimal(o.total or 0) - refund
        _, group = metrics.came_in_month(c.created_at, rng) if c.created_at else ((), "")
        sheet.add([
            o.order_number, _local(o.paid_at or o.created_at, zone), c.shown_name or "",
            f"+{c.whatsapp_number}", _local(c.created_at, zone), group,
            c.lead_source or "", (c.referral_payload or {}).get("headline") or "", nth,
            locations.state_of(zip_code, country) or "", zip_code or "", kitchen or "",
            count, what, _num(o.dish_total), _num(o.delivery_fee), _num(o.tax),
            _num(o.discount), o.promo_code or "", _num(o.total), _num(refund) if refund else None,
            _num(kept), o.stage,
            _local((o.delivered_at or o.slot_starts_at) if on_delivery
                   else (o.paid_at or o.created_at), count_zone),
        ])
        totals["discount"] += Decimal(o.discount or 0)
        totals["total"] += Decimal(o.total or 0)
        totals["refund"] += refund
        totals["kept"] += kept
    sheet.done()
    if rows:
        blank = [None] * len(sheet.kinds)
        blank[0] = f"Total ({len(rows)} orders)"
        blank[17], blank[19] = _num(totals["discount"]), _num(totals["total"])
        blank[20], blank[21] = _num(totals["refund"]), _num(totals["kept"])
        sheet.add(blank, font=BOLD)


async def _repeat_customers(wb: Workbook, session: AsyncSession, rng: periods.Range,
                            zone: ZoneInfo) -> None:
    """Everyone who paid in these dates and has 2+ real paid orders in all
    (the Dashboard's "Repeat customers" tile), with every order: when, how
    far apart, what they spent. Whenever they first came in, so a customer
    from an earlier month who reordered now is here (services/repeat.py)."""
    sheet = _Sheet(wb, "Repeat customers", [
        ("Customer", "text", 22), ("WhatsApp", "text", 16), ("Came in", "when", 17),
        ("Came from", "text", 12), ("Paid orders (all)", "int", 9), ("Reorders", "int", 9),
        ("Paid in these dates", "int", 9), ("First paid", "when", 17), ("Last paid", "when", 17),
        ("Days since last order", "int", 9), ("Average days between", "int", 10),
        ("Days between orders", "text", 16), ("Paid order numbers", "text", 40),
        ("Paid order dates", "text", 48), ("Total paid (all)", "money", 12),
        ("Average order", "money", 11), ("Last order stage", "text", 16),
    ])
    paid_now = dict((await session.execute(
        select(Order.customer_id, func.count(Order.id)).where(*metrics.orders_in(rng))
        .group_by(Order.customer_id))).all())
    histories = await repeat.histories(session, list(paid_now), counted=metrics.done())
    repeaters = [cid for cid, h in histories.items() if h.repeat]
    customers = {c.id: c for c in (await session.execute(
        select(Customer).where(Customer.id.in_(repeaters)))).scalars()} if repeaters else {}
    now = datetime.now(timezone.utc)
    rows = sorted(repeaters, key=lambda cid: histories[cid].last_paid_at, reverse=True)
    for cid in rows:
        h, c = histories[cid], customers.get(cid)
        if c is None:
            continue
        sheet.add([
            c.shown_name or "", f"+{c.whatsapp_number}", _local(c.created_at, zone),
            c.lead_source or "", h.paid_orders, h.reorders, paid_now.get(cid, 0),
            _local(h.first_paid_at, zone), _local(h.last_paid_at, zone),
            (now - h.last_paid_at).days, h.average_days_between,
            ", ".join(str(d) for d in h.days_between),
            ", ".join(o.number for o in h.orders),
            ", ".join(_local(o.paid_at, zone).strftime("%Y-%m-%d") for o in h.orders),
            _num(h.total_kept), _num(h.average_order), h.orders[-1].stage,
        ])
    sheet.done()
    if not rows:
        sheet.add(["No customer who paid in these dates has 2 or more paid orders."], font=MUTED)


async def _leads(wb: Workbook, session: AsyncSession, rng: periods.Range, zone: ZoneInfo) -> None:
    sheet = _Sheet(wb, "Leads", [
        ("Customer", "text", 22), ("WhatsApp", "text", 16), ("Email", "text", 24),
        ("Came in", "when", 17), ("Came from", "text", 12), ("Ad", "text", 26),
        ("Ad id", "text", 18), ("Campaign id", "text", 18), ("State", "text", 14),
        ("ZIP / PIN", "text", 10), ("Stage now", "text", 18), ("Cuisine", "text", 14),
        ("Paid", "text", 6), ("Paid orders", "int", 8), ("Paid in all", "money", 11),
        ("First paid", "when", 17), ("Last active", "when", 17),
    ])
    customers = (await session.execute(
        select(Customer).where(*metrics.joined_in(rng)).order_by(Customer.created_at))).scalars().all()
    money: dict = {}
    ids = [c.id for c in customers]
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        for cid, n, total, first in await session.execute(
                select(Order.customer_id, func.count(Order.id),
                       func.sum(Order.total - func.coalesce(Order.refund_amount, 0)),
                       func.min(metrics.paid_on()))
                .where(Order.customer_id.in_(part), *metrics.real_paid())
                .group_by(Order.customer_id)):
            money[cid] = (int(n), total, first)
    country = locations.country_code()
    for c in customers:
        n, total, first = money.get(c.id, (0, None, None))
        ref = c.referral_payload or {}
        sheet.add([
            c.shown_name or "", f"+{c.whatsapp_number}", c.email or "", _local(c.created_at, zone),
            c.lead_source or "", ref.get("headline") or "", c.ad_id or "", c.campaign_id or "",
            locations.state_of(c.postal_code, country) or "", c.postal_code or "",
            c.lead_stage or "", c.cuisine_preference or "", "Yes" if n else "No",
            n, _num(total) if n else None, _local(first, zone), _local(c.last_seen_at, zone),
        ])
    sheet.done()


async def _refunds(wb: Workbook, session: AsyncSession, rng: periods.Range, zone: ZoneInfo) -> None:
    sheet = _Sheet(wb, "Refunds", [
        ("Order", "text", 14), ("Refunded on", "when", 17), ("Customer", "text", 22),
        ("WhatsApp", "text", 16), ("Order total", "money", 11), ("Refunded", "money", 11),
        ("Reason", "text", 40),
    ])
    rows = (await session.execute(
        select(Order, Customer).join(Customer, Customer.id == Order.customer_id)
        .where(*metrics.refunded_in(rng)).order_by(Order.refunded_at))).all()
    for o, c in rows:
        sheet.add([o.order_number, _local(o.refunded_at or o.paid_at or o.created_at, zone),
                   c.shown_name or "", f"+{c.whatsapp_number}", _num(o.total),
                   _num(o.refund_amount), o.refund_reason or ""])
    sheet.done()


def _funnel(wb: Workbook, s: metrics.Summary) -> None:
    sheet = _Sheet(wb, "Funnel", [("Step", "text", 22), ("Customers", "int", 11),
                                  ("Of the first step", "pct", 14)])
    for row in s.funnel:
        sheet.add([row["stage"], row["count"],
                   row["percent"] / 100 if row["percent"] is not None else None])
    if s.by_event:
        sheet.add([])
        sheet.add(["Each step counts the customers who reached it in these dates, whenever "
                   "they came in, so no step is a share of another."], font=MUTED)


def _campaigns(wb: Workbook, t) -> None:
    """Meta ads by campaign, as the Dashboard's table shows it."""
    sheet = _Sheet(wb, "Meta campaigns", [
        ("Campaign", "text", 40), ("Spend", "money", 12), ("Meta conversations", "int", 13),
        ("Form leads", "int", 10), ("New leads", "int", 10), ("Paid", "int", 8),
        ("Revenue", "money", 12), ("Cost / lead", "money", 12), ("Cost / paid", "money", 12)])
    for r in [*t.rows, t.ad_total, t.total]:
        sheet.add([r.name, _num(r.spend), r.conversations, r.form_leads, r.leads, r.paid,
                   _num(r.revenue), _num(r.per_lead), _num(r.per_paid)],
                  font=BOLD if r is t.ad_total or r is t.total else None)
    sheet.add([])
    sheet.add(["Spend and conversations are Meta's (as of the download); leads, paid and revenue "
               "are ours, each lead matched to the ad it came from. Meta counts a chat its ad "
               "started within 7 days of a click, also from someone who messaged before; a lead "
               "is counted once, on the day they first wrote. The rows add up to Leads."], font=MUTED)


def _came_in(wb: Workbook, s: metrics.Summary) -> None:
    sheet = _Sheet(wb, "Came in", [("Came in", "text", 16), ("Buyers", "int", 9),
                                   ("Paid in these dates", "money", 18)])
    for row in s.came_in:
        sheet.add([row["label"], row["buyers"], _num(row["revenue"])])


def _cuisines(wb: Workbook, s: metrics.Summary) -> None:
    sheet = _Sheet(wb, "Cuisines", [("Cuisine chosen", "text", 22), ("Leads", "int", 9),
                                    ("Of them paid", "int", 12)])
    for row in s.cuisines_chosen:
        sheet.add([row["name"], row["count"], row["paid"]])


async def _whole_business(wb: Workbook, session: AsyncSession, rng: periods.Range,
                          channel: str, s: metrics.Summary) -> None:
    """SMO US with the website's Orders API connected: the Dashboard's
    whole-business block as two sheets, for its channel switch's choice. "By
    channel" holds the same figures as the block's cards; "All orders" the
    rows behind them (services/all_orders.py)."""
    from app.services import all_orders, website_orders

    if tenants.current().key != tenants.US.key or not website_orders.configured():
        return
    days = all_orders.days_of(rng)
    if days is None:
        return
    first, last = days
    loaded = await all_orders.load(session, first, last, with_check=False)
    rows = all_orders.pick(loaded.rows, channel)
    combined = all_orders.combine(loaded.rows, channel, first, last, loaded.prior)
    # --- KPIs: the Dashboard's cards, in its order, with the same numbers ---
    t, split = combined.total, combined.by_channel
    bot = channel in ("all", "smo")
    st = s.stats
    kpis = _Sheet(wb, "KPIs", [("KPI", "text", 30), ("Value", "text", 16), ("Detail", "text", 70)])
    money = lambda v: _num(v)  # noqa: E731
    lines = []
    if bot and s.ads is not None and s.ads.error is None:
        lines.append(("Ad spend", money(s.ads.total), "money", "Meta ads, WhatsApp bot"))
    if bot:
        lines.append(("Total leads", st["total_leads"], "int",
                      f"{st['leads']} who messaged ({st['meta_leads']} from our Meta ads) "
                      f"+ {st['uploaded']} uploaded"))
    if bot:
        for src in st.get("lead_sources", []):
            lines.append((f"  from {src['label']}", src["leads"], "int",
                          f"{src['paid']} of them have paid so far"))
        lines.append(("  uploaded people", st["uploaded"], "int",
                      "added from an uploaded list in these dates; not in conversion or CPL"))
    if bot and s.costs:
        lines.append(("CPL", money(s.costs["cpl"]), "money",
                      f"ad spend / {st['meta_leads']} Meta ad leads"))
    lines += [
        ("Total orders booked", t.orders, "int", "every order: completed, cancelled and open"),
        ("Revenue", money(t.revenue), "money",
         f"what customers paid, tips included; tips {locale.money(t.tips)}, without tips {locale.money(t.revenue_without_tips)}"),
        ("Completed orders", t.completed, "int",
         f"SMO {split['smo'].completed} · Website {split['website'].completed} · Party {split['party'].completed}"
         if channel == "all" else "paid and delivered, on the delivery day"),
        ("Orders (new customers)", t.new_customers, "int", "the customer's first completed order ever, any channel"),
        ("Orders (existing customers)", t.existing_customers, "int", "the customer had ordered before, any channel"),
        ("Cancelled orders", t.cancelled, "int",
         f"{locale.money(t.cancelled_total)}; {t.cancelled_unpaid} never paid ({locale.money(t.cancelled_unpaid_total)}, no money taken)"),
        ("Open orders", t.open, "int",
         f"{t.open_paid} paid, awaiting delivery {locale.money(t.open_paid_total)}; {t.open_unpaid} unpaid {locale.money(t.open_unpaid_total)}"),
    ]
    lines += [
        ("Average order", money(t.average), "money", "revenue / completed orders"),
        ("Discounts", money(t.discount), "money",
         f"delivery fees {locale.money(t.delivery_fees)}; tax {locale.money(t.tax)}"),
        ("Repeat customers", len(combined.repeat_customers), "int",
         "2+ completed orders up to the end of these dates, any channel (same phone)"),
        ("Dishes sold", t.items, "int",
         f"list price {locale.money(t.mrp)} - discounts {locale.money(t.discount)} + delivery fees "
         f"{locale.money(t.delivery_fees)} + tax {locale.money(t.tax)} + tips {locale.money(t.tips)} "
         f"= revenue {locale.money(t.revenue)}"
         + (f" ({'+' if t.unexplained > 0 else '-'}{locale.money(abs(t.unexplained))} from orders whose "
            "own fields do not add up)" if abs(t.unexplained) >= Decimal("0.01") else "")),
        ("Kitchen payout", money(t.ppp), "money", f"revenue after kitchens {locale.money(t.after_kitchens)}"),
    ]
    for label, value, kind, how in lines:
        kpis.add([label, value, how])
        if kind == "money":
            kpis.ws.cell(row=kpis.ws.max_row, column=2).number_format = money_format()
    kpis.ws.append([])
    kpis.ws.append([f"{first:%d %b %Y} to {last:%d %b %Y}. Orders and revenue: US Eastern, completed "
                    f"orders on their delivery day. Leads: {settings.report_timezone}. Channel: "
                    f"{all_orders.CHANNELS[channel]}. The same numbers as the Dashboard's cards."])
    kpis.done()

    # --- Day by day: every KPI per day, and a total row equal to the cards ---
    leads_by_day = {}
    if bot:
        for d in await metrics.daily(session, rng):
            leads_by_day[d["day"]] = d["total_leads"]
    keys = ["smo", "website", "party"] if channel == "all" else [channel]
    cols = [("Day", "text", 12)] + ([("Leads", "int", 8)] if bot else []) + [("Orders booked", "int", 9)]
    cols += [(f"Completed {all_orders.CHANNELS[k]}", "int", 11) for k in keys] + [("Completed", "int", 10)]
    cols += [(f"Revenue {all_orders.CHANNELS[k]}", "money", 13) for k in keys] + [("Revenue", "money", 13)]
    cols += [("Tips", "money", 9), ("New customers' orders", "int", 10),
             ("Existing customers' orders", "int", 10), ("Cancelled", "int", 9),
             ("Cancelled $", "money", 11), ("Open", "int", 8), ("Discounts", "money", 11),
             ("Kitchen payout", "money", 12)]
    daily = _Sheet(wb, "Day by day", cols)
    for d in combined.by_day:
        f = d["figures"]
        if not (f.orders or leads_by_day.get(d["day"])):
            continue
        per = d["channels"]
        daily.add([d["day"].strftime("%a %d %b %Y")] + ([leads_by_day.get(d["day"], 0)] if bot else [])
                  + [f.orders] + [per.get(k, {}).get("orders", 0) for k in keys] + [f.completed]
                  + [_num(per.get(k, {}).get("revenue", 0)) for k in keys] + [_num(f.revenue)]
                  + [_num(f.tips), f.new_customers, f.existing_customers, f.cancelled,
                     _num(f.cancelled_total), f.open, _num(f.discount), _num(f.ppp)])
    daily.add(["Total"] + ([st["total_leads"]] if bot else []) + [t.orders]
              + [split[k].completed for k in keys] + [t.completed]
              + [_num(split[k].revenue) for k in keys] + [_num(t.revenue)]
              + [_num(t.tips), t.new_customers, t.existing_customers, t.cancelled,
                 _num(t.cancelled_total), t.open, _num(t.discount), _num(t.ppp)], font=BOLD)
    daily.done()
    # Right after the Summary: the KPIs, then the days.
    for title in ("Day by day", "KPIs"):
        wb.move_sheet(title, offset=-(wb.sheetnames.index(title) - 1))

    sheet = _Sheet(wb, "By channel", [
        ("Channel", "text", 18), ("Orders booked", "int", 9), ("Completed orders", "int", 11),
        ("New customers' orders", "int", 10), ("Existing customers' orders", "int", 10),
        ("Revenue", "money", 13),
        ("Tips", "money", 10), ("Revenue without tips", "money", 13), ("Average order", "money", 11),
        ("Discounts", "money", 11), ("Delivery fees", "money", 11), ("Tax", "money", 10),
        ("Cancelled", "int", 9), ("Cancelled $", "money", 11), ("Open, paid", "int", 9),
        ("Open, paid $", "money", 11), ("Open, unpaid", "int", 9), ("Open, unpaid $", "money", 11),
        ("Dishes sold", "int", 9), ("List price", "money", 11), ("Kitchen payout", "money", 12),
        ("Revenue after kitchens", "money", 13),
    ])
    keys = ["smo", "website", "party"] if channel == "all" else [channel]
    for label, f in [(all_orders.CHANNELS[k], combined.by_channel[k]) for k in keys] + \
            ([(f"Total ({all_orders.CHANNELS[channel]})", combined.total)] if channel == "all" else []):
        sheet.add([label, f.orders, f.completed, f.new_customers, f.existing_customers, _num(f.revenue), _num(f.tips), _num(f.revenue_without_tips),
                   _num(f.average), _num(f.discount), _num(f.delivery_fees), _num(f.tax),
                   f.cancelled, _num(f.cancelled_total), f.open_paid, _num(f.open_paid_total),
                   f.open_unpaid, _num(f.open_unpaid_total), f.items, _num(f.mrp), _num(f.ppp),
                   _num(f.after_kitchens)],
                  font=BOLD if label.startswith("Total") else None)
    sheet.ws.append([])
    sheet.ws.append([f"{first:%d %b %Y} to {last:%d %b %Y}, US Eastern. Completed = paid and "
                     "delivered, on its delivery day; cancelled and open on the day placed. The "
                     "website's copy of the WhatsApp bot's orders is not added (same orders)."
                     + (f" Website figures unavailable: {loaded.website_error}"
                        if loaded.website_error else "")])
    sheet.done()

    for title, key, rows_of in (("By cuisine", "cuisine", combined.by_cuisine),):
        cols = [(key.title(), "text", 34)] + ([("Cuisine", "text", 16)] if key == "kitchen" else []) + [
            ("Completed orders", "int", 11), ("Revenue", "money", 13), ("Kitchen payout", "money", 13),
            ("Left after kitchens", "money", 13)]
        part = _Sheet(wb, title, cols)
        for r in rows_of:
            part.add([r[key]] + ([r["cuisine"]] if key == "kitchen" else []) +
                     [r["orders"], _num(r["revenue"]), _num(r["ppp"]), _num(r["after_kitchens"])])
        part.done()

    from app.admin.routes.all_orders import COLUMNS, csv_rows
    kinds = {"Items": "int", "List price": "money", "Discount": "money", "Delivery fee": "money",
             "Tax": "money", "Tip": "money", "Total": "money", "Refunded": "money",
             "Revenue": "money", "Kitchen payout": "money"}
    orders = _Sheet(wb, "All orders", [(c, kinds.get(c, "text"), 14) for c in COLUMNS])
    for values in csv_rows(sorted(rows, key=lambda r: (str(r.counted_on), r.id))):
        orders.add([float(v) if kinds.get(c) == "money" and v != "" else v
                    for c, v in zip(COLUMNS, values)])
    orders.done()
