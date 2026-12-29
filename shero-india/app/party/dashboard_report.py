"""The party Dashboard's "Download report": one spreadsheet for its dates, as
SMO India's has. Summary carries the Dashboard's own figures (dashboard.build,
one calculation for both) with how each is counted; the sheets after it list
the rows behind them, so a figure can be checked by adding up a column.

A party order keeps no refund (it is made in Razorpay), so there is no
Refunds sheet, and Summary says so. Spend is on it for an admin only.
Times are India's, as real dates a spreadsheet sorts.
"""

from __future__ import annotations

import io
from datetime import datetime
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.core import locale
from app.db.models import PartyOrder
from app.party import content as c
from app.party import dashboard, orders, payments, rules

HEAD = Font(bold=True, color="FFFFFF")
HEAD_FILL = PatternFill("solid", fgColor="0F766E")
BOLD = Font(bold=True)
FORMATS = {"when": "yyyy-mm-dd hh:mm", "day": "yyyy-mm-dd", "pct": '0.0"%"', "int": "0"}
FUNNELS = {"new": "New enquiries", "again": "Reorder", "uploaded": "Uploaded leads"}


def _money_format() -> str:
    return f'"{locale.symbol()}"#,##0.00'


def _put(cell, value, kind: str = "text") -> None:
    """One typed cell. Text a customer wrote ("=HYPERLINK(...)" as a name)
    stays text, never a formula."""
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub("", value)
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"
    elif kind == "money":
        cell.number_format = _money_format()
    elif kind in FORMATS:
        cell.number_format = FORMATS[kind]


def _sheet(wb: Workbook, title: str, columns: list[tuple[str, str, int]], rows,
           total: list | None = None) -> None:
    ws = wb.create_sheet(title)
    for i, (name, _, width) in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=i, value=name)
        cell.font, cell.fill = HEAD, HEAD_FILL
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    at = 1
    for at, row in enumerate(rows, start=2):
        for i, (value, (_, kind, _)) in enumerate(zip(row, columns), start=1):
            _put(ws.cell(row=at, column=i), value, kind)
    if at > 1:
        ws.auto_filter.ref = ws.dimensions
        for i, (value, (_, kind, _)) in enumerate(zip(total or [], columns), start=1):
            _put(ws.cell(row=at + 1, column=i), value, kind)
            ws.cell(row=at + 1, column=i).font = BOLD


def _summary_rows(d: dict, *, admin: bool) -> list[tuple]:
    more, spend = d["more"], d["spend"]
    rows = [
        ("Total leads", d["leads"], "int", "Party orders started in these dates (Leads sheet)"),
        ("  uploaded people", d["uploaded"], "int",
         "Added from a list: in Total leads, not in the CPL or the conversion"),
        ("Confirmed orders", d["confirmed"], "int",
         "Paid party orders, test payments left out (Orders sheet)"),
        ("  new customers", d["mix"]["new"]["orders"], "int",
         "The customer's first paid party order, by phone number"),
        ("  repeat customers", d["mix"]["repeat"]["orders"], "int", "Had paid for one before"),
        ("Delivered orders", d["delivered"], "int", "Of the confirmed orders"),
        ("Still to deliver", more["waiting"]["count"], "int", "Of the confirmed orders"),
        ("Revenue", d["revenue"], "money", "What the confirmed orders paid (Orders sheet, Paid)"),
        ("Average order", d["average"], "money", "Revenue / confirmed orders"),
        ("Discounts", d["discount"], "money", "Coupons and quote discounts on the confirmed orders"),
        ("Dishes sold", more["dishes"]["quantity"], "int", "On the confirmed orders (Dishes sheet)"),
        ("Not paid", more["unpaid"]["amount"], "money",
         f"{more['unpaid']['count']} party order(s) started in these dates with dishes or a "
         "quote, never paid"),
        ("New customer conversion", d["conversion"].pct, "pct",
         f"{d['conversion'].part} new customer orders / {d['conversion'].whole} leads "
         "excluding uploads"),
        ("Lead conversion", dashboard.share(more["people_paid"], more["people"]), "pct",
         f"{more['people_paid']} of {more['people']} people who came in on these dates "
         "have paid so far"),
        ("Repeat rate", d["repeat_rate"].pct, "pct",
         "Customers with 2 or more paid party orders / all who ever paid, whatever the dates"),
        ("Refunds", None, "text", "Not recorded on a party order: see Razorpay"),
    ]
    if admin and spend is not None:
        # An ad account in another currency: the amount as it is, as text.
        def cost(value):
            return None if value is None else spend["money"](value)
        source = "Google Ads, live" if spend["live"] else "Google Ads, entered by hand"
        rows += [
            ("Ad spend", cost(spend["spend"]), "text", source if spend["spend"] is not None
             else "None for these dates"),
            ("CPL", cost(spend["cpl"]), "text", "Ad spend / leads excluding uploads"),
            ("Cost per order", cost(spend["per_order"]), "text",
             "Ad spend / leads of these dates who paid"),
            ("ROAS", spend["roas"], "text", "What the leads of these dates paid / ad spend"),
            ("Total marketing spend", more["marketing"], "money", "Ad spend + discounts"),
        ]
    return rows


def _dishes_text(order: PartyOrder) -> str:
    return ", ".join(f"{line['quantity']} x {line['name']}" for line in rules.lines(order)) \
        or orders.custom_line(order)


def workbook(d: dict, *, title: str, dates: str, basis: str, cfg, confirmed: list[PartyOrder],
             leads: list[PartyOrder], admin: bool) -> bytes:
    """`d`: dashboard.build's figures; `confirmed` and `leads`: their orders."""
    def when(value):
        value = orders.aware(value)
        return value.astimezone(cfg.tz).replace(tzinfo=None) if value else None

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    for row in ([f"{title} report"], ["Dates", dates], ["Orders counted", basis],
                ["Leads counted", "On the day they came in"], ["Timezone", str(cfg.tz)],
                ["Made", datetime.now(cfg.tz).strftime("%Y-%m-%d %H:%M")], [],
                ["Figure", "Value", "How it is counted"]):
        ws.append(row)
    ws["A1"].font = Font(bold=True, size=14)
    for cell in ws[8]:
        cell.font, cell.fill = HEAD, HEAD_FILL
    for at, (label, value, kind, how) in enumerate(_summary_rows(d, admin=admin), start=9):
        _put(ws.cell(row=at, column=1), label)
        ws.cell(row=at, column=1).font = BOLD
        _put(ws.cell(row=at, column=2), value, kind)
        ws.cell(row=at, column=2).alignment = Alignment(horizontal="right")
        _put(ws.cell(row=at, column=3), how)
    for letter, width in (("A", 28), ("B", 18), ("C", 90)):
        ws.column_dimensions[letter].width = width

    stage = lambda o: c.STAGES.get(o.stage, o.stage)  # noqa: E731
    _sheet(wb, "Orders", [
        ("Party order", "text", 16), ("Paid on", "when", 17), ("Customer", "text", 22),
        ("WhatsApp", "text", 16), ("Came in", "when", 17), ("Came from", "text", 16),
        ("Event", "text", 16), ("Event date", "day", 12), ("Guests", "int", 8),
        ("Kitchen", "text", 20), ("What they ordered", "text", 44), ("Dishes", "money", 12),
        ("Delivery", "money", 11), ("Tax", "money", 10), ("Discount", "money", 11),
        ("Coupon", "text", 12), ("Paid", "money", 12), ("Stage", "text", 18),
        ("Kitchen update", "text", 18), ("Delivered on", "when", 17)],
        [[o.number, when(o.paid_at), o.customer_name or o.profile_name or "",
          f"+{o.whatsapp_number}", when(o.created_at), dashboard.source_of(o.source),
          o.event_type or "", o.event_date, o.guest_count, o.outlet_name or "", _dishes_text(o),
          o.dish_total, o.delivery_fee, o.tax, o.discount, o.promo_code or "",
          dashboard.amount(o), stage(o), c.FULFILMENT.get(o.fulfilment or "", ""),
          when(o.delivered_at)] for o in confirmed],
        [f"Total ({len(confirmed)})"] + [None] * 13 + [d["discount"], None, d["revenue"]])
    _sheet(wb, "Leads", [
        ("Party order", "text", 16), ("Came in", "when", 17), ("Customer", "text", 22),
        ("WhatsApp", "text", 16), ("Came from", "text", 16), ("Event", "text", 16),
        ("Event date", "day", 12), ("Guests", "int", 8), ("Cuisines chosen", "text", 26),
        ("Stage", "text", 22), ("Payment", "text", 16), ("Total", "money", 12),
        ("Paid", "text", 8), ("Closed because", "text", 30)],
        [[o.number, when(o.created_at), o.customer_name or o.profile_name or "",
          f"+{o.whatsapp_number}", dashboard.source_of(o.source), o.event_type or "",
          o.event_date, o.guest_count, ", ".join(map(str, o.cuisines or [])), stage(o),
          payments.STATUSES.get(o.payment_status, o.payment_status), o.total,
          "Yes" if o.paid_at and not o.test_payment else "Test" if o.paid_at else "No",
          o.closed_reason or ""] for o in leads])
    live = admin and d["spend"] is not None and d["spend"]["live"]
    _sheet(wb, "Day by day", [
        ("Date", "day", 12), ("Leads", "int", 9)]
        + [(label, "int", 12) for label in d["day_steps"].values()]
        + [("Confirmed", "int", 11), ("Delivered", "int", 11), ("Revenue", "money", 13)]
        + ([("Ad spend", "text", 14)] if live else []),
        [[r["day"], r["row"].leads, *(r["row"].steps.get(s, 0) for s in d["day_steps"]),
          r["row"].booked, r["row"].delivered, r["row"].revenue]
         + ([d["spend"]["money"](r["row"].spend) if r["row"].spend else ""] if live else [])
         for r in d["all_days"]])
    _sheet(wb, "Funnels", [("Funnel", "text", 18), ("Step", "text", 26), ("Leads", "int", 9),
                           ("Of the first step", "pct", 14)],
           [[FUNNELS[key], step["stage"], step["count"], step["share"]]
            for key, funnel in d["funnels"].items() for step in funnel["steps"]])
    _sheet(wb, "Cuisines", [("Cuisine", "text", 26), ("Orders", "int", 9),
                            ("Revenue", "money", 13), ("Share of revenue", "pct", 12)],
           [[r["cuisine"], r["orders"], r["revenue"], r["share"]] for r in d["cuisines"]])
    _sheet(wb, "Dishes", [("Dish", "text", 34), ("Cuisine", "text", 22), ("Qty sold", "int", 10),
                          ("Orders", "int", 9), ("Dish amount", "money", 13)],
           [[r["name"], r["cuisine"], r["quantity"], r["orders"], r["revenue"]]
            for r in d["more"]["dishes"]["rows"]])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
