"""All orders (SMO US): the WhatsApp bot's, the shero.us website's and party
orders in one list, counted as the Dashboard's whole-business block counts
them (services/all_orders.py), with filters and a CSV of the same rows."""

from __future__ import annotations

import io
from functools import partial
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import listing
from app.admin.deps import render, require_admin
from app.admin.routes.dashboard import channel_of, dashboard_range
from app.core import csv_safe, tenants
from app.db.models import AdminUser
from app.db.session import get_session
from app.services import all_orders
from app.sft import periods

router = APIRouter(tags=["admin"])

PAYMENTS = {"": "Any payment", "paid": "Paid", "unpaid": "Not paid", "refunded": "Refunded"}
BUCKETS = {"": "Every status", "completed": "Completed", "cancelled": "Cancelled", "open": "Open"}
CUSTOMERS = {"": "Every customer", "new": "New customers", "existing": "Existing customers",
             "repeat": "Repeat customers"}


def _range(request: Request) -> periods.Range:
    """The Dashboard's range (all time included, as the Dashboard has it)."""
    return dashboard_range(request)


def filtered(rows: list[all_orders.Row], q, repeat: set | None = None) -> list[all_orders.Row]:
    bucket = q.get("bucket") or ""
    kitchen = q.get("kitchen") or ""
    payment = q.get("payment") or ""
    customer = q.get("customer") or ""
    search = " ".join((q.get("q") or "").lower().split())
    out = []
    for r in rows:
        if bucket and r.bucket != bucket:
            continue
        if kitchen and r.cuisine != kitchen:
            continue
        if customer == "repeat":
            # The Repeat customers card's people: their completed orders here.
            if r.bucket != "completed" or r.phone10 not in (repeat or set()):
                continue
        elif customer and r.customer_type != customer:
            continue
        if payment == "paid" and r.payment_status != "paid":
            continue
        if payment == "unpaid" and r.paid:
            continue
        if payment == "refunded" and r.payment_status != "refunded" and r.refunded <= 0:
            continue
        if search:
            digits = "".join(ch for ch in search if ch.isdigit())
            hay = f"{r.id} {r.customer}".lower()
            if search not in hay and not (len(digits) >= 4 and digits in "".join(
                    ch for ch in r.phone if ch.isdigit())):
                continue
        out.append(r)
    out.sort(key=lambda r: (str(r.counted_on), r.id), reverse=True)
    return out


async def _load(request: Request, session: AsyncSession):
    rng = _range(request)
    first, last = all_orders.days_of(rng)
    loaded = await all_orders.load(session, first, last, with_check=False,
                                   fresh=request.query_params.get("refresh") == "1")
    channel = channel_of(request)
    picked = all_orders.pick(loaded.rows, channel)
    repeat = all_orders.repeat_phones(picked, all_orders.prior_for(loaded.prior, channel))
    return rng, first, last, loaded, channel, filtered(picked, request.query_params, repeat)


@router.get("/all-orders", name="admin_all_orders")
async def all_orders_page(request: Request, session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    if tenants.current().key != tenants.US.key:
        return RedirectResponse(request.url_for("admin_orders"), status_code=303)
    rng, first, last, loaded, channel, rows = await _load(request, session)
    query = dict(request.query_params)
    # 50 a page (the reader can choose more); totals and the CSV stay over all of them.
    pager = listing.Page.of(request.query_params.get("page"), 50, len(rows), per=request)
    return render(request, "admin/all_orders.html", {
        "current_user": current_user, "rng": rng, "first": first, "last": last,
        "rows": rows, "page_rows": rows[pager.offset:pager.offset + pager.size], "page": pager,
        "url_with": partial(listing.url_with, request),
        "channel": channel, "channels": all_orders.CHANNELS,
        "buckets": BUCKETS, "payments": PAYMENTS, "customers": CUSTOMERS,
        "kitchens": [*all_orders.CUISINES, "Other"], "q": query,
        "website_on": loaded.website_on, "error": loaded.website_error,
        "csv_url": str(request.url_for("admin_all_orders_csv")) + "?" + urlencode(query),
        "dashboard_query": urlencode({**rng.query(), "channel": channel}),
        "totals": all_orders.combine(rows, "all", first, last).total,
        # The list's own footer: every listed order added up, rounded once.
        "footer": {"items": sum(r.items for r in rows),
                   "discount": all_orders.cents(sum((r.discount for r in rows), all_orders.ZERO)),
                   "tip": all_orders.cents(sum((r.tip for r in rows), all_orders.ZERO)),
                   "total": all_orders.cents(sum((r.total for r in rows), all_orders.ZERO))},
        "presets": periods.PRESETS,
    })


COLUMNS = ["Order ID", "Channel", "Delivery day / day counted", "Placed at (UTC)", "Customer",
           "Phone", "Kitchen", "Cuisine", "Items", "List price", "Discount", "Delivery fee", "Tax",
           "Tip", "Total", "Refunded", "Revenue", "Kitchen payout", "Payment status",
           "Payment method", "Customer type",
           "Status", "Bucket"]


def csv_rows(rows: list[all_orders.Row]) -> list[list]:
    return [[r.id, all_orders.CHANNELS.get(r.channel, r.channel)
             + (f" ({r.sub_channel})" if r.sub_channel else ""),
             r.counted_on.isoformat() if r.counted_on else "",
             r.placed_at.isoformat() if r.placed_at else "", r.customer, r.phone, r.kitchen,
             r.cuisine, r.items, str(all_orders.cents(r.mrp)), str(all_orders.cents(r.discount)), str(all_orders.cents(r.delivery_fee)),
             str(all_orders.cents(r.tax)), str(all_orders.cents(r.tip)), str(all_orders.cents(r.total)), str(all_orders.cents(r.refunded)),
             str(all_orders.cents(r.revenue)) if r.bucket == "completed" else "", str(all_orders.cents(r.ppp)), r.payment_status,
             r.payment_method, r.customer_type, r.status, r.bucket] for r in rows]


@router.get("/all-orders.csv", name="admin_all_orders_csv")
async def all_orders_csv(request: Request, session: AsyncSession = Depends(get_session),
                         current_user: AdminUser = Depends(require_admin)):
    rng, first, last, loaded, channel, rows = await _load(request, session)
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(COLUMNS)
    writer.writerows(csv_rows(rows))
    name = f"shero-us-all-orders-{first}-to-{last}.csv"
    return Response(out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "Cache-Control": "no-store"})

