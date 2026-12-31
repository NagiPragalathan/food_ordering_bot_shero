"""Admin dashboard: the numbers worth seeing on arrival.

The figures come from services/metrics.py, the same calculation the
"Download report" spreadsheet (services/report.py) uses.
"""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import listing
from app.admin.deps import render, require_admin
from app.core import locale, tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import AdminUser, LeadStage, Order, OrderStage
from app.db.session import get_session
from app.services import (all_orders, business_orders, menu_overview, metrics, reorder_funnel,
                          website_orders)
from app.sft import periods

log = get_logger(__name__)
router = APIRouter(tags=["admin"])

# Kept here for anything that read them from the dashboard.
FUNNEL = metrics.FUNNEL

ACTIVE_ORDER_STAGES = [
    OrderStage.PAID_SLOT_BOOKED,
    OrderStage.SENT_TO_KITCHEN,
    OrderStage.OUT_FOR_DELIVERY,
]


@router.get("/", name="admin_dashboard")
async def dashboard(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    # The header's date range (?range=, or ?range=custom&from=&to=), in this
    # business's timezone. "All time" by default, so the page opens as before.
    rng = dashboard_range(request)
    # What the range counts by (?by=): "converted" (default) counts each funnel
    # step and each conversion on the day it happened; "lead" counts the
    # customers who first messaged in the range. All time is the same either way.
    by = periods.basis(request.query_params.get("by"))
    # Ad spend and its costs: admins only (spend stays internal).
    # ?refresh=1 (the campaign table's "Refresh now") asks Meta again now.
    s = await metrics.summary(session, rng, by, with_spend=current_user.is_admin,
                              fresh=request.query_params.get("refresh") == "1")

    # The whole US business (SMO US only, once the website's Orders API key
    # is set): the bot's orders with the website's own, one rule for all
    # (services/all_orders.py). ?channel= picks all, smo, website or party.
    # Who is looking (overview(): an admin may arrange the KPI cards).
    request.state.admin_user = current_user
    # How far customers who already paid get with their next order.
    reorder = await reorder_funnel.counts(session, rng)
    us = await us_business(request, session, rng, s, reorder, by_event=s.by_event)
    # Everywhere else (SMO India): the same KPI row over the bot's own
    # orders, on this business's own rules (services/business_orders.py).
    biz = None if us is not None else await business_block(request, session, rng, s, reorder,
                                                           by_event=s.by_event)

    # "Needs attention" is what is open right now, whatever the range.
    active = await session.execute(
        select(Order)
        .where(Order.stage.in_([str(st) for st in ACTIVE_ORDER_STAGES]))
        .order_by(Order.created_at.desc())
        .limit(8)
    )
    recent = await session.execute(
        select(Order).where(*rng.where(Order.created_at))
        .order_by(Order.created_at.desc()).limit(8)
    )

    menu = await menu_overview.load(session, rng)
    return render(request, "admin/dashboard.html", {
        "current_user": current_user,
        "ads": s.ads,
        "costs": s.costs,
        "campaigns": s.campaigns,
        # Each long list on the page has its own pager (own_pager).
        "campaigns_pager": own_pager(request, "meta", 25, len(s.campaigns.rows), anchor="meta-campaigns") if s.campaigns else None,
        "refresh_url": str(request.url.include_query_params(refresh="1")),
        "rng_query": urlencode({**rng.query(), "by": by}),
        # A funnel step opens the Customers who reached it: the same dates, by
        # when they first messaged (the funnel's own group of people).
        "funnel_query": urlencode({**rng.query(), "date": "came", "at": "reached"}),
        # Every step opens the customers its number counted (owner, 18 Dec 2026).
        "funnel_link": funnel_link(rng, s.by_event),
        "stats": s.stats,
        "funnel": s.funnel,
        # How far customers who already paid get with their next order.
        "reorder_funnel": reorder,
        "new_buyers": s.new_buyers,
        "cuisines_chosen": s.cuisines_chosen,
        # The Menu section as charts (services/menu_overview.py).
        "menu": menu,
        # Most ordered dishes: one cuisine (?dish_cuisine=) or all, paged.
        "dish_view": dish_view(request, menu),
        "active_orders": list(active.scalars()),
        "recent_orders": list(recent.scalars()),
        "rng": rng,
        "presets": periods.PRESETS,
        "by": by,
        "by_event": s.by_event,
        "bases": periods.BASES,
        "missing_credentials": settings.missing_credentials(),
        "channel": _channel(),
        "us": us,
        "biz": biz,
        # The bot's own sections (leads, funnel, Meta ads) are the WhatsApp
        # channel's: hidden when the switch shows only the website or party.
        "show_bot": us is None or us["channel"] in ("all", "smo"),
    })


def dish_view(request: Request, menu) -> dict:
    """The Menu's Most ordered dishes: every cuisine or the one picked
    (?dish_cuisine=<slug>, "none" for dishes no longer on the menu), every
    dish sold, 10 to a page (owner, 18 Dec 2026: "proper paginations")."""
    pick = (request.query_params.get("dish_cuisine") or "all").strip()
    row = next((r for r in menu.ordered if (r.slug or "none") == pick), None)
    if row is None:
        pick = "all"
    dishes = row.ranked if row is not None else menu.ranked_all
    page, url = own_pager(request, "dish", 10, len(dishes), anchor="dishes")

    def chip(slug: str) -> str:
        return listing.url_with(request, dish_cuisine=None if slug == "all" else slug,
                                dish_page=None) + "#dishes"
    return {"pick": pick, "row": row, "rows": dishes[page.offset:page.offset + page.size],
            "page": page, "url": url, "chip": chip}


def own_pager(request: Request, key: str, size: int, total: int, anchor: str | None = None):
    """A list's own pager on a page of several (owner, 18 Dec 2026: "proper
    paginations"): its page and rows per page in the URL as ?<key>_page= and
    ?<key>_per=, so paging one list leaves the others where they are; links
    come back to the list (#<key>). Returns (page, url_with)."""
    q = request.query_params
    page = listing.Page.of(q.get(f"{key}_page"), size, total, per=q.get(f"{key}_per") or "")

    def url(**changes):
        mapped = {(f"{key}_page" if k == "page" else f"{key}_per" if k == "per" else k): v
                  for k, v in changes.items()}
        if "per" in changes:                      # a new page size starts on page 1
            mapped[f"{key}_page"] = None
        return listing.url_with(request, **mapped) + f"#{anchor or key}"
    return page, url


def paged_url(request: Request, key: str):
    """url_with for a second pager on one page: its `page` is `key`."""
    def build(**changes):
        renamed = {(key if k == "page" else k): v for k, v in changes.items() if k != "per"}
        return listing.url_with(request, **renamed) + f"#{key}"
    return build


def channel_of(request: Request) -> str:
    key = (request.query_params.get("channel") or "all").strip()
    return key if key in all_orders.CHANNELS else "all"


async def us_business(request: Request, session: AsyncSession, rng: periods.Range,
                      s: metrics.Summary | None = None, reorder: list | None = None, *,
                      by_event: bool = False) -> dict | None:
    """The whole-business block for the Dashboard, or None where there is
    none (SMO India; the website's Orders API not connected)."""
    if tenants.current().key != tenants.US.key or not website_orders.configured():
        return None
    channel = channel_of(request)
    query = urlencode({**rng.query(), "channel": channel})
    base = {"channel": channel, "channels": all_orders.CHANNELS, "labels": all_orders.ATTENTION_LABELS,
            "query": query,
            # The Leads card opens Customers on everyone it counts: who messaged
            # and who was uploaded in these dates.
            "leads_query": urlencode({**rng.query(), "date": "came"}),
            "uploaded_query": urlencode({**rng.query(), "date": "came", "origin": "uploaded"})}
    first, last = all_orders.days_of(rng)
    loaded = await all_orders.load(session, first, last,
                                   fresh=request.query_params.get("refresh") == "1")
    rows = loaded.rows
    combined = all_orders.combine(rows, channel, first, last, loaded.prior)
    attention = all_orders.needs_attention(
        all_orders.pick(rows, channel), loaded.reconcile if channel in ("all", "smo") else None)
    day_channels = ["smo", "website", "party"] if channel == "all" else [channel]
    # The day table and the Needs attention list page on their own (?days_page=,
    # ?alerts_page=), so a long range stays readable; totals stay over all.
    day_rows = [d for d in combined.by_day if d["orders"] or d["cancelled"]]
    days_page = listing.Page.of(request.query_params.get("days_page"), 31, len(day_rows))
    alerts_page = listing.Page.of(request.query_params.get("alerts_page"), 10, len(attention))
    perf = await overview(request, session, first, last, combined, all_orders.pick(rows, channel),
                          channel, s, reorder or [], by_event, link=funnel_link(rng, by_event),
                          reorder_link=lambda row: urlencode({**rng.query(), "reorder": row["step"]}),
                          extra={**us_words(request, query, combined, all_orders.pick(rows, channel)),
                                 "unread": loaded.website_error},
                          month_days=lambda f, t: _us_month_days(session, channel, f, t),
                          picked=rng.first is not None)
    return {**base, "needs_range": False, "first": first, "last": last, "combined": combined,
            "perf": perf,
            "day_rows": day_rows[days_page.offset:days_page.offset + days_page.size],
            "days_page": days_page, "days_url": paged_url(request, "days_page"),
            "alert_rows": attention[alerts_page.offset:alerts_page.offset + alerts_page.size],
            "alerts_page": alerts_page, "alerts_url": paged_url(request, "alerts_page"),
            "attention": attention, "error": loaded.website_error, "day_channels": day_channels}


async def _us_month_days(session, channel: str, first, today):
    """SMO US this month so far day by day, for the RNR card, and what could not be read."""
    loaded = await all_orders.load(session, first, today, with_check=False)
    return all_orders.combine(loaded.rows, channel, first, today, loaded.prior).by_day, loaded.website_error


def booked_days(days: list[dict]) -> list[dict]:
    """SMO India's day rows for the RNR card, counting booked (paid) orders as
    its Booked Orders card does; the revenue is its Revenue card's, on the day
    delivered (owner, 31 Dec 2026)."""
    from dataclasses import replace

    return [{**d, "figures": replace(d["figures"], completed=d["figures"].orders)} for d in days]


async def _india_month_days(session, first, today):
    """SMO India this month so far day by day, for the RNR card."""
    rng = periods.resolve("custom", first.isoformat(), today.isoformat(), tz=settings.report_timezone)
    return booked_days(business_orders.combined(await business_orders.load(session, rng), first, today).by_day), None


def funnel_link(rng: periods.Range, by_event: bool):
    """A funnel step's Customers list, as the step counts: by lead date, the
    leads who came in in the dates and reached it; by conversion date, the
    leads who reached it in the dates whenever they came in, and Converted
    the customers who paid in them (its count comes from the paid orders)."""
    def link(row) -> str:
        stage = row["stage"] if isinstance(row, dict) else row
        if not by_event:
            return urlencode({**rng.query(), "date": "came", "at": "reached", "stage": stage})
        if stage == str(LeadStage.CONVERTED):
            return urlencode({**rng.query(), "date": "paid", "stage": stage})
        return urlencode({**rng.query(), "date": "step", "stage": stage})
    return link


def us_words(request: Request, query: str, combined, rows: list) -> dict:
    """SMO US's links and wording for the shared modules (_us_overview.modules)."""
    from app.services import performance

    orders = str(request.url_for("admin_all_orders")) + "?" + query
    t = combined.total
    out_count, out_total = performance.out_for_delivery(rows)
    return {
        "links": {"open": orders + "&bucket=open", "cancelled": orders + "&bucket=cancelled",
                  "new": orders + "&bucket=completed&customer=new",
                  "existing": orders + "&bucket=completed&customer=existing"},
        "words": {"mix": "Delivered orders: first-ever order, or ordered before (any channel, matched on the phone)",
                  "order": "delivered order", "none": "No delivered orders in these dates.",
                  "cuisine": "Delivered orders, every kitchen of a cuisine together",
                  "days": "Orders and revenue on the delivery day (US Eastern)",
                  "day_leads": "; leads include uploaded people, CPL is ad spend ÷ that day's Meta ad leads"},
        "open_note": f"{t.open_paid} paid · {t.open_unpaid} unpaid"
                     + (f"; out for delivery: {out_count} ({locale.money(out_total)})" if out_count else ""),
        "cancelled_note": f"order value {locale.money(t.cancelled_total)}"
                          + (f" · {t.cancelled_unpaid} never paid" if t.cancelled_unpaid else ""),
        "more_notes": [], "today_tz": "America/New_York",
        "channel_names": all_orders.CHANNELS if combined.channel == "all" else None,
    }


async def overview(request: Request, session: AsyncSession, first, last, combined,
                   rows: list, channel: str, s, reorder: list, by_event: bool, *, link=None,
                   reorder_link=None, extra: dict, month_days=None, picked: bool = True,
                   rnr_days=None) -> dict:
    """The performance overview on the Dashboard (services/performance.py): the
    figures above, laid out as the owner's modules, with day-wise leads and
    Meta spend and the monthly targets. `extra` is the business's own links
    and wording (us_words, india_words). `picked`: False on All time."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.services import ad_report, ad_spend, performance, rnr, targets

    bot = channel in ("all", "smo", "india")    # India: the bot is its only channel
    stats = s.stats if s is not None else {}
    ads = s.ads if s is not None else None
    spend = ads.total if bot and ads is not None and not ads.error else None
    # Day-wise leads (the business's own days) and Meta's daily spend: the
    # bot's, so only on its channels.
    leads_by_day = spend_by_day = steps_by_day = cpl_by_day = None
    if bot:
        days_rng = periods.resolve("custom", first.isoformat(), last.isoformat(),
                                   tz=settings.report_timezone)
        leads_by_day = {d["day"]: d["total_leads"] for d in await metrics.daily(session, days_rng)}
        # The funnel steps per day, on the header's Count by (owner, 18 Dec 2026).
        steps_by_day = await metrics.daily_steps(session, days_rng, by_event)
        if spend is not None:
            spend_by_day = await ad_spend.daily(first, last,
                                                fresh=request.query_params.get("refresh") == "1")
            if metrics.counts_uploaded():        # SMO US: CPL over the Meta ad leads alone
                cpl_by_day = await metrics.ad_leads_by_day(session, days_rng, ads)
    day_rows, day_totals = performance.days(combined, leads_by_day, spend_by_day, steps_by_day, cpl_by_day)
    page, days_url = own_pager(request, "perf", 25, len(day_rows), anchor="perf_page")
    today = datetime.now(ZoneInfo(extra["today_tz"])).date()
    # How the WhatsApp orders of these dates were paid (owner, 21 Dec 2026:
    # "how many orders paid via QR Code").
    from app.services import payment_methods
    paid_by = await payment_methods.paid_by(session, first, last, extra["today_tz"]) \
        if bot and first is not None and last is not None else []
    # The RNR card (22 Dec 2026): the dates picked when they are in one month,
    # because its target is a month's; else this month, so there is always a run
    # rate (owner, 21 Dec 2026: "Run Rate in SMO India?"). The month so far is read
    # apart only when the dates do not hold it and a figure needs it.
    start, month_rnr = today.replace(day=1), None
    if month_days is not None:
        since, until, note = rnr.span(*((first, last) if picked else (None, None)), today)
        # rnr_days: how this business counts a day's orders for the card (India: booked).
        by_day = rnr_days(combined.by_day) if rnr_days else combined.by_day
        unread, so_far = extra.get("unread"), None
        if not (first <= start and last >= today):
            if note:
                by_day, unread = await month_days(start, today)
            elif until >= start and targets.parse().get(start.strftime("%Y-%m")):
                so_far, missed = await month_days(start, today)
                unread = unread or missed
        month_rnr = rnr.period(by_day, since, until, today, month_by_day=so_far, error=unread, note=note)
    # Uploaded people (Customers > Upload CSV) by the real stage each reached,
    # apart from the leads' funnel (owner, 21 Dec 2026: "separate funnel to the
    # uploaded leads actual stage"); a step opens them on Customers' Uploaded tab.
    uploaded_rows = []
    if bot and s is not None:
        uploaded_rows = await metrics.funnel_counts(session, metrics.uploaded_in(s.rng))
    came = funnel_link(s.rng, False) if s is not None else None
    if bot and s is not None and s.campaigns is not None and ads is not None:
        await ad_report.add_adsets(s.campaigns, ads.since, s.rng.last,
                                   fresh=request.query_params.get("refresh") == "1")
    status = performance.order_status(combined, rows, stats.get("refunded_orders") or 0,
                                      stats.get("refunded") or 0)
    status.update(open_note=extra["open_note"], cancelled_note=extra["cancelled_note"],
                  more_notes=extra["more_notes"])
    user = getattr(request.state, "admin_user", None)
    cpl_leads = stats.get("leads")
    if stats.get("counts_uploaded"):
        cpl_leads = None if stats["meta_split_unknown"] else stats["meta_leads"]
    rates = await kpi_block(session, combined, channel, stats.get("leads") if bot else None, today)
    return {
        "rates": rates,
        "links": extra["links"], "words": extra["words"], "channel_names": extra["channel_names"],
        # The KPI cards in the team's order; admins may rearrange them.
        "kpi_order": performance.kpi_order(settings.dashboard_kpi_order),
        "arrange_url": str(request.url_for("admin_kpi_order_save"))
        if user is not None and user.is_admin else None,
        "bot": bot,
        # Spend and CPL per campaign, under the KPI cards (admins only, as the spend is).
        "campaigns": s.campaigns if bot and s is not None else None,
        "kpis": performance.kpis(combined, bot, stats.get("total_leads"), spend, cpl_leads),
        "status": status,
        "mix": performance.customer_mix(combined),
        "cuisines": performance.cuisines(combined),
        "paid_by": paid_by,
        "rnr": month_rnr,
        "days": day_rows[page.offset:page.offset + page.size], "day_totals": day_totals,
        "days_page": page, "days_url": days_url,
        "has_spend": spend_by_day is not None, "has_leads": leads_by_day is not None,
        "day_steps": [(str(st), metrics.STEP_LABELS.get(str(st), str(st))) for st in metrics.DAY_STEPS]
        if steps_by_day is not None else [],
        "funnel": performance.funnel(s.funnel if s is not None and bot else [], link),
        # A reorder step opens its people on Customers (?reorder=<step>).
        "reorder": performance.funnel(reorder if bot else [], reorder_link),
        "uploaded_funnel": performance.funnel(
            uploaded_rows, (lambda row: came(row) + "&origin=uploaded") if came else None),
        "by_event": by_event,
    }


async def kpi_block(session: AsyncSession, combined, channel: str, leads: int | None,
                    today) -> dict:
    """New customer conversion and repeat rate (services/kpi_rates.py), each
    against its target, and the same two for each of the last weeks.

    Conversion: the WhatsApp bot's first orders from new customers in these
    dates / its leads in them (SMO US: the bot's delivered first-ever orders,
    any channel's history; India: first paid orders). Repeat rate: the whole
    order history, not these dates."""
    from app.services import kpi_rates

    goal = kpi_rates.targets().get("smo", {})
    if channel == "india":
        new = combined.total.new_customers
    else:
        smo = combined.by_channel.get("smo")
        new = smo.new_customers if smo is not None else 0
    history = await kpi_rates.smo_history(session)
    zone = settings.order_timezone if metrics.on_delivery() else settings.report_timezone
    first, last = kpi_rates.weeks_span(today)
    span = periods.resolve("custom", first.isoformat(), last.isoformat(), tz=settings.report_timezone)
    leads_by_day = {d["day"]: d["leads"] for d in await metrics.daily(session, span)}
    return {
        "conversion": kpi_rates.Rate(new, leads, goal.get("conversion")) if leads is not None else None,
        "repeat": kpi_rates.repeat_rate(history, goal.get("repeat")),
        "weeks": kpi_rates.weekly(history, leads_by_day, zone=zone, today=today,
                                  conversion_target=goal.get("conversion"),
                                  repeat_target=goal.get("repeat")),
        "unit": "delivered" if metrics.on_delivery() else "paid",
    }


async def business_block(request: Request, session: AsyncSession, rng: periods.Range,
                         s: metrics.Summary | None = None, reorder: list | None = None, *,
                         by_event: bool = False) -> dict | None:
    """The KPI row for a business counted on the day paid (SMO India): its
    booked orders, where they are now, and what needs a person. Each card
    opens the Orders page on the same paid days. Below it, the same modules
    as SMO US's (owner, 18 Dec 2026), on this business's rules."""
    if tenants.current().key == tenants.US.key or settings.order_basis != "paid":
        return None
    booked = await business_orders.load(session, rng)
    days = {"date": "paid"}
    if rng.first:
        days["from"] = rng.first.isoformat()
    if rng.last:
        days["to"] = rng.last.isoformat()
    alerts_page = listing.Page.of(request.query_params.get("alerts_page"), 10, len(booked.attention))
    seen = sorted(d for d in (row["day"] for row in [*booked.orders, *booked.delivered]) if d)
    first = rng.first or (seen[0] if seen else None)
    last = rng.last or (seen[-1] if seen else None)
    if first is None:
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _zi
        first = last = _dt.now(_zi(settings.report_timezone)).date()
    combined = business_orders.combined(booked, first, last)
    perf = await overview(request, session, first, last, combined, [], "india", s, reorder or [], by_event,
                          link=funnel_link(rng, by_event),
                          reorder_link=lambda row: urlencode({**rng.query(), "reorder": row["step"]}),
                          extra=india_words(request, urlencode(days), urlencode({**days, "date": "ordered"}),
                                            booked.figures),
                          month_days=lambda f, t: _india_month_days(session, f, t), rnr_days=booked_days,
                          picked=rng.first is not None)
    return {"figures": booked.figures, "orders": booked.orders, "now_at": business_orders.NOW_AT,
            "perf": perf, "combined": combined,
            "orders_query": urlencode(days),
            "revenue_query": urlencode({**days, "date": "delivery", "stage": str(OrderStage.DELIVERED)}),
            "placed_query": urlencode({**days, "date": "ordered"}),
            "leads_query": urlencode({**rng.query(), "date": "came", "origin": "messaged"}),
            "alert_rows": booked.attention[alerts_page.offset:alerts_page.offset + alerts_page.size],
            "alerts_page": alerts_page, "alerts_url": paged_url(request, "alerts_page"),
            "tz": settings.report_timezone}


def india_words(request: Request, orders_query: str, placed_query: str, f) -> dict:
    """SMO India's links and wording for the shared modules: every order here
    is a booked (paid) order, on the day paid, India time."""
    orders = str(request.url_for("admin_orders")) + "?" + orders_query
    notes = [(str(request.url_for("admin_orders")) + "?" + placed_query + "&stage=Pending%20Payment",
              f"Not paid: {f.unpaid} placed, never paid ({locale.money(f.unpaid_total)})")] if f.unpaid else []
    if f.refunded:
        notes.append(("", f"Part refunds on booked orders: {locale.money(f.refunded)}"))
    return {
        "links": {"open": orders + "&stage=Sent%20to%20Kitchen", "cancelled": orders + "&stage=Cancelled",
                  "new": orders, "existing": orders + "&repeat=1"},
        "words": {"mix": "Booked orders: the customer's first paid order, or ordered before (matched on the phone)",
                  "order": "booked order", "none": "No booked orders in these dates.",
                  "cuisine": "Orders delivered in these dates, by the menu tab most of each order's amount went to",
                  "days": "Booked and Delivered: the orders paid that day; Revenue on the day delivered (India time)"},
        "open_note": f"{f.now_at['waiting']} waiting for the kitchen · {f.now_at['kitchen']} at the kitchen"
                     f" · {f.now_at['on_the_way']} out for delivery",
        "cancelled_note": f"{f.now_at['cancelled']} cancelled or refunded after paying",
        "more_notes": notes, "today_tz": settings.report_timezone, "channel_names": None,
    }


@router.post("/kpi-order", name="admin_kpi_order_save")
async def kpi_order_save(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Save the KPI cards' order for this business's whole team (owner, 18 Dec
    2026: "let team arrange the KPI cards order drag and move"). JSON
    {"order": [card keys]} or {"reset": true}. Admins only."""
    from fastapi.responses import JSONResponse

    from app.services import performance
    from app.services.settings_store import save_many

    if not current_user.is_admin:
        return JSONResponse({"ok": False, "error": "Only an admin can arrange the cards."}, status_code=403)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "Not saved: nothing to save."}, status_code=400)
    if body.get("reset"):
        value = ""
    else:
        order = body.get("order")
        # The cards the page shows: known cards only, each once. One it does not
        # send (an order saved before a card was added) keeps going last.
        keys = list(map(str, order)) if isinstance(order, list) else []
        if not keys or len(set(keys)) != len(keys) or not set(keys) <= set(performance.KPI_KEYS):
            return JSONResponse({"ok": False, "error": "Not saved: the cards sent are not this dashboard's."},
                                status_code=400)
        value = ",".join(keys)
    await save_many(session, {"DASHBOARD_KPI_ORDER": value}, updated_by=current_user.email,
                    allow_blank={"DASHBOARD_KPI_ORDER"})
    log.info("kpi_order_saved", order=value or "default", by=current_user.email)
    return JSONResponse({"ok": True, "order": performance.kpi_order(value)})


@router.get("/report.xlsx", name="admin_report")
async def report_download(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """The dashboard's figures for its date range as a spreadsheet, with the
    orders, leads and refunds behind them (services/report.py)."""
    from app.services import report

    rng = dashboard_range(request)
    by = periods.basis(request.query_params.get("by"))
    data = await report.workbook(session, rng, by, with_spend=current_user.is_admin,
                                 channel=channel_of(request))
    first = rng.first.isoformat() if rng.first else "start"
    last = rng.last.isoformat() if rng.last else "today"
    name = f"{tenants.current().name.replace(' ', '-')}-report-{first}-to-{last}.xlsx"
    log.info("report_downloaded", range=rng.key, by=by)
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"',
                 "Cache-Control": "no-store"},
    )


def _channel() -> dict:
    """This business's WhatsApp number and Gallabox channel, for the banner."""
    digits = "".join(ch for ch in settings.whatsapp_business_number if ch.isdigit())
    return {
        "number": locale.phone_display(digits),
        "chat_url": f"https://wa.me/{digits}" if digits else "",
        "channel_id": settings.gallabox_channel_id.strip(),
    }


def dashboard_range(request: Request) -> periods.Range:
    """The dashboard's date range from the URL, in this business's timezone."""
    q = request.query_params
    return periods.resolve(q.get("range"), q.get("from"), q.get("to"),
                           tz=settings.report_timezone, default="all")
