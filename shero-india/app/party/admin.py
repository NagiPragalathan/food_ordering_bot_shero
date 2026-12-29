"""Party Orders' admin page: /admin/party (each business's own), a dashboard
of its own with its own sidebar (`side_nav`), one item per tab below.

    Dashboard    laid out as SMO India's (party/dashboard.py, _party_dashboard.html):
                 the KPI cards with their Details for the chosen dates, the
                 weekly KPIs, order status, customer mix, target vs actuals,
                 cuisines, day-wise figures, the funnels; then the funnel cards
                 (lead to qualified, qualified to order, average order value,
                 repeat orders, executive conversion and response time,
                 retargeting recovery, paid orders by event type) for the
                 orders started in them, who needs an executive now, and the
                 paid events of the next days
    Orders       every party order: who needs an executive, by stage, search;
                 one order's page - the event, the dishes, the bill, the tags,
                 the timeline - with what the team can do: take it, send a
                 quote, send the link or Pay Now again, hand the chat back to
                 the bot, kitchen / packing / delivery updates, a Shiprocket
                 rider (book, check, cancel), mark it paid, close it, open it
                 again; every detail and dish changed by hand (party/editing.py);
                 the kitchen's prep sheet to print (no prices, no phone number);
                 and the CRM fields as a CSV
    Settings     on / test / live, what starts it, the questions on WhatsApp
                 (the email question's switch), the party page, the bulk-order
                 limits, delivery and payment, the team's numbers
    Nudges       the follow-ups by stage, laid out like the other bots' Nudges
                 page: the on / off bar with the send hours, then Targeting
                 Rules (when each reminder goes, its On switch, the approved
                 WhatsApp template that goes instead once the 24-hour window
                 has closed, when an executive takes over), Later & updates,
                 Messages (the templates and their approval), Leads, Sent
                 messages and a Report (party/nudge_views.py)
    Bot replies  everything the bot says, editable (?tab=messages)
    Menu         the party menu (party/menu.py): dishes by the tray or by the
                 piece, each size's price and PPP; replaced by uploading a CSV,
                 or one dish added, changed or taken off here. The PPP is for
                 admins only, as ad spend is
    Offers       Party Orders' own coupon codes (party/offers.py): made, changed,
                 paused here; their uses and what they gave
    Loyalty      Party Orders' own points (party/loyalty.py): the rules (off
                 until switched on), who has points, every change, a hand
                 adjustment
    Kitchens     the kitchens (SMO's, laid out like its Kitchens page) and the party
                 orders each has had (party/kitchen_views.py, party/reports.py)
    Payouts      what each kitchen is owed for its paid party orders (PPP), by
                 dates, and as a CSV - admins only, as the PPP is
    Customers    everyone who started a party order, by WhatsApp number; their
                 name and email changed here
"""

from __future__ import annotations

import hashlib
import io
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import csv_safe
from app.admin import listing, uploads
from app.admin.deps import redirect, render, require_admin, whatsapp_channel
from app.core import locale
from app.core.config import settings
from app.core.exceptions import PaymentError
from app.core.logging import get_logger
from app.db.models import AdminUser, PartyEvent, PartyOrder
from app.db.session import get_session
from app.party import (config, coupons, dashboard, dashboard_report, delivery,
                       editing, flow, imports, kitchen_views, loyalty, nudge_views, nudges,
                       orders, payments, reports, rules, sending)
from app.party import offers as party_offers
from app.party import menu as party_menu
from app.party import sessions as meal_sessions
from app.party import shadowfax as party_shadowfax
from app.party import tracking as party_tracking
from app.party import content as c
from app.party import wa_templates
from app.party import crm as party_crm
from app.party.config import MODES, PartyConfigError
from app.services import (customer_admin, google_ads, media, media_thumbs, promotions,
                          settings_store, targets)
from app.sft import periods

log = get_logger(__name__)
router = APIRouter(prefix="/party", tags=["admin"])

# Party Orders is a dashboard of its own (the owner's ask, 16 Dec 2026): these
# are its sidebar, in this order, and nothing of SMO's - only the pages a
# party order needs. "messages" is everything the bot says (Bot replies).
TABS = {"dashboard": "Dashboard", "menu": "Menu", "orders": "Orders", "offers": "Offers",
        "loyalty": "Loyalty", "nudges": "Nudges", "chats": "Conversations", "kitchens": "Kitchens", "payouts": "Payouts",
        "customers": "Customers", "messages": "Bot replies", "settings": "Settings"}
# The sidebar's icons: the same drawings as SMO's pages of the same name.
ICONS = {
    "dashboard": "M3 12l9-9 9 9M5 10v10h14V10",
    "orders": "M3 3h2l2 12h11l2-8H6M9 20a1 1 0 100-2 1 1 0 000 2zm8 0a1 1 0 100-2 1 1 0 000 2z",
    "menu": "M4 6h16M4 12h16M4 18h10",
    "offers": "M20.6 13.4l-7.2 7.2a2 2 0 01-2.8 0L3 13V3h10l7.6 7.6a2 2 0 010 2.8zM7.5 7.5h.01",
    "loyalty": "M12 3l3 6 6 1-4 5 1 6-6-3-6 3 1-6-4-5 6-1z",
    "kitchens": "M3 21h18M5 21V10l7-5 7 5v11M9 21v-6h6v6",
    "payouts": "M3 6h18v12H3zM12 15a3 3 0 100-6 3 3 0 000 6zM6.5 9.5h.01M17.5 14.5h.01",
    "customers": "M16 19v-1a4 4 0 00-4-4H7a4 4 0 00-4 4v1M9.5 10a3.5 3.5 0 100-7 3.5 3.5 0 "
                 "000 7zM21 19v-1a4 4 0 00-3-3.9M15.5 3.1a3.5 3.5 0 010 6.8",
    "nudges": "M15 17h5l-1.4-1.4A2 2 0 0118 14.2V11a6 6 0 00-4-5.7V5a2 2 0 10-4 0v.3A6 6 0 006 "
              "11v3.2a2 2 0 01-.6 1.4L4 17h5m6 0v1a3 3 0 11-6 0v-1m6 0H9",
    "chats": "M8 10h8M8 14h5M21 12a8 8 0 01-8 8H4l1.6-3.2A8 8 0 1121 12z",
    "messages": "M21 12a8 8 0 01-11.6 7.1L3 21l1.9-6.4A8 8 0 1121 12zM9 12l2 2 4-4",
    "settings": "M10.3 4.3a2 2 0 013.4 0l.5.9a2 2 0 002 1l1 .1a2 2 0 011.7 2.9l-.5.9a2 2 0 000 "
                "2l.5.9a2 2 0 01-1.7 2.9l-1 .1a2 2 0 00-2 1l-.5.9a2 2 0 01-3.4 0l-.5-.9a2 2 0 "
                "00-2-1l-1-.1a2 2 0 01-1.7-2.9l.5-.9a2 2 0 000-2l-.5-.9A2 2 0 015.8 6.3l1-.1a2 "
                "2 0 002-1zM12 14a2 2 0 100-4 2 2 0 000 4z",
}
# Upcoming events on the Dashboard: paid orders whose event is this many days ahead.
UPCOMING_DAYS = 7
# The updates after payment that can have a template (Nudges tab), named.
UPDATE_LABELS = {"paid": "Payment received", **c.FULFILMENT}
VIEWS = {"": "All open", "executive": "Needs an executive", "team": "With the team",
         "later": "Later", "paid": "Confirmed", "closed": "Closed", "all": "Everything"}
PAGE_SIZE = 50
# Why a message to the customer may not have gone, said on the flash.
NOT_TOLD = ("WhatsApp only delivers the bot's own words within 24 hours of their last "
            "message; after that it needs a template chosen on the Nudges tab. "
            "The order's timeline shows what happened.")


def _url(request: Request, **query) -> str:
    params = urlencode({k: v for k, v in query.items() if v})
    return f"{request.url_for('admin_party')}" + (f"?{params}" if params else "")


def side_nav(request: Request, active: str = "") -> dict:
    """Party Orders' own sidebar for admin/base.html: its pages only, under
    its own name, home on its Dashboard. SMO's bot badges (Test mode, Keywords
    only) are the ordering bot's, so they stay off these pages: the party
    journey's own mode is the badge here."""
    links = [(_url(request, tab="" if key == "dashboard" else key), label, ICONS[key],
              "yes" if key == active else "")
             for key, label in TABS.items()]
    return {"side_nav": links, "side_title": c.title(), "side_home": _url(request),
            "bot_off": False, "bot_restricted": False, "bot_keyword_mode": False}


def _local(cfg, when) -> str:
    when = orders.aware(when)
    return when.astimezone(cfg.tz).strftime("%d %b, %I:%M %p") if when else ""


def _filter(view: str):
    open_ = PartyOrder.closed_at.is_(None)
    unpaid = PartyOrder.paid_at.is_(None)
    if view == "executive":
        return [open_, PartyOrder.needs_executive.is_(True)]
    if view == "team":
        return [open_, PartyOrder.with_team.is_(True)]
    if view == "later":
        return [open_, PartyOrder.followup_at.is_not(None)]
    if view == "paid":
        return [PartyOrder.paid_at.is_not(None)]
    if view == "closed":
        return [PartyOrder.closed_at.is_not(None), unpaid]
    if view == "all":
        return []
    if view in c.STAGES:
        return [open_, PartyOrder.stage == view]
    return [open_]


def event_days(first: str | None, last: str | None) -> tuple[date | None, date | None]:
    """The From/To event dates from the URL (both included); a bad date is ignored."""
    def parse(text):
        try:
            return date.fromisoformat((text or "").strip()[:10])
        except ValueError:
            return None
    first, last = parse(first), parse(last)
    if first and last and first > last:
        first, last = last, first
    return first, last


def _shortcuts(today: date) -> dict[str, str]:
    """One-tap event days for the filter: label -> ISO date."""
    return {"Today": today.isoformat(), "Tomorrow": (today + timedelta(days=1)).isoformat()}


# What the From/To dates filter on (?by=): the event (the kitchen's plan, the
# default), the day the order was paid (its conversion), or the day the lead
# came in (so the Dashboard's Total leads card can open its leads).
DATE_BY = {"event": "Event date", "paid": "Paid date", "lead": "Lead came in"}


def date_by(value: str | None) -> str:
    return value if value in DATE_BY else "event"


def _between(first: date | None, last: date | None, by: str = "event", tz=None) -> list:
    """Party orders whose event (or payment, `by="paid"`, on local days in `tz`,
    or first message, `by="lead"`) falls between the two dates, both included;
    an open end is no limit."""
    where = []
    if by == "lead":
        return reports.created_between(first, last, tz)
    if by == "paid":
        def start(day: date) -> datetime:
            return datetime.combine(day, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        if first:
            where.append(PartyOrder.paid_at >= start(first))
        if last:
            where.append(PartyOrder.paid_at < start(last + timedelta(days=1)))
        return where
    if first:
        where.append(PartyOrder.event_date >= first)
    if last:
        where.append(PartyOrder.event_date <= last)
    return where


def _kitchen_filter(kitchen: str | None) -> list:
    """?kitchen= on the Orders tab (the Kitchens tab's "View party orders"):
    one kitchen's party orders; `none`, those with no kitchen yet."""
    kitchen = (kitchen or "").strip()
    if kitchen == "none":
        return [PartyOrder.outlet_id.is_(None)]
    try:
        return [PartyOrder.outlet_id == uuid.UUID(kitchen)] if kitchen else []
    except ValueError:
        return []


async def _kitchen_name(session, kitchen: str) -> str:
    """The kitchen the Orders tab is filtered to, for its chip."""
    from app.db.models import Outlet

    if kitchen == "none":
        return reports.NO_KITCHEN
    outlet = await session.get(Outlet, uuid.UUID(kitchen))
    if outlet is not None:
        return outlet.name
    # A kitchen since removed: the name its orders kept.
    return await session.scalar(select(PartyOrder.outlet_name).where(
        PartyOrder.outlet_id == uuid.UUID(kitchen)).limit(1)) or "A removed kitchen"


def _path(url: str) -> str:
    """A page's path and query only: what a form sends as `back`."""
    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _search(q: str | None) -> list:
    """The search box: order number, name or WhatsApp number (list and CSV)."""
    q = (q or "").strip()
    if not q:
        return []
    term = f"%{q}%"
    return [or_(PartyOrder.number.ilike(term), PartyOrder.customer_name.ilike(term),
                PartyOrder.whatsapp_number.like(f"%{orders.digits(q) or q}%"))]


def ad_spend(cfg, first: date | None, last: date | None) -> dict:
    """The Google Ads spend entered for the months the dates touch (whole
    months: spend is entered per month); every month entered when no dates."""
    low = first.strftime("%Y-%m") if first else ""
    high = last.strftime("%Y-%m") if last else "9999-12"
    months = sorted(m for m in cfg.ad_spend if low <= m <= high)
    return {"total": sum((cfg.ad_spend[m] for m in months), Decimal("0")),
            "months": [date.fromisoformat(f"{m}-01").strftime("%b %Y") for m in months],
            "entered": sorted(cfg.ad_spend.items(), reverse=True)}


async def google_ads_cards(first: date | None, last: date | None,
                           today: date) -> dict | None:
    """Google Ads' live figures for the dates; None when it is not connected.
    What each lead and order cost is worked out in party/dashboard.py."""
    found = await google_ads.report(first, last, today)
    if found is None:
        return None
    # An ad account in another currency: its own code, and nothing divided
    # into rupees.
    same = not found.currency or found.currency == settings.currency

    def money(amount) -> str:
        return rules.show(amount) if same else f"{found.currency} {amount:,.2f}"

    def each(count) -> str:
        return money(found.spend / Decimal(str(count))) if count and found.spend else "—"

    return {
        "report": found, "error": found.error, "same": same, "money": money,
        "other": money(found.other) if found.other else "",
        "per_click": each(found.clicks)}


async def _count(session, *conditions) -> int:
    return await session.scalar(
        select(func.count()).select_from(PartyOrder).where(*conditions)) or 0


def _dash_range(cfg, key: str | None, day_from: str, day_to: str, asked_by: str):
    """The Dashboard's dates and what they count by, for the page and its
    report alike. From-To without a range is a link from before the ranges:
    those meant the event date."""
    first, last = event_days(day_from, day_to)
    rng = periods.resolve(key or (periods.CUSTOM if first or last else None),
                          day_from, day_to, tz=cfg.timezone, default="all")
    if asked_by in DATE_BY:
        return rng, asked_by
    return rng, "event" if (day_from or day_to) and not key else "paid"


async def _dash_figures(session, cfg, current_user, *, first, last, by, real, today, page=None):
    """dashboard.build with what it needs: (figures, funnel, gads, ads)."""
    # The funnel row (the owner's flow image): counted on the orders
    # started between the same dates, whatever the dates count by.
    funnel = await reports.funnel(session, first, last, cfg.tz)
    # Google Ads spend, live when connected, else typed in by hand:
    # admins only, never an executive.
    gads = await google_ads_cards(first, last, today) if current_user.is_admin else None
    ads = ad_spend(cfg, first, last) if current_user.is_admin else None
    dash = await dashboard.build(
        session, cfg, first=first, last=last, by=by, real=real,
        came=reports.created_between(first, last, cfg.tz), today=today, funnel=funnel,
        gads=gads, ads=ads, page=page)
    return dash, funnel, gads, ads


@router.get("", name="admin_party")
async def party_page(request: Request, tab: str = "", order: str = "", view: str = "",
                     q: str = "", page: int = 1,
                     day_from: str = Query("", alias="from"), day_to: str = Query("", alias="to"),
                     by: str = "", edit: str = "", tests: str = "", dish: str = "",
                     part: str = "", status: str = "", lead_flow: str = Query("", alias="flow"),
                     fresh: str = "", cuisine: str = "", find: str = "", kitchen: str = "",
                     session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    cfg = await config.load(session, fresh=True)
    asked_by = by
    by = date_by(by)
    # No tab: the Dashboard. A list's own filters (a view, a search) are the Orders tab's.
    if tab not in TABS:
        tab = "orders" if (view or q or order) else "dashboard"
    context = {"current_user": current_user, "cfg": cfg, "tab": tab, "tabs": TABS,
               **side_nav(request, "orders" if order else tab),
               "modes": MODES, "c": c, "show": rules.show, "url": lambda **kw: _url(request, **kw),
               "local": lambda when: _local(cfg, when), "ready": readiness(cfg),
               # "Party Orders India" and the WhatsApp number it runs on.
               "party_name": c.title(), "channel": whatsapp_channel(),
               # What a dish costs Shero (the party menu's PPP): admins only.
               "see_ppp": current_user.is_admin}

    if order:
        found = await orders.by_number(session, order)
        if found is None:
            return redirect(_url(request), flash=("error", f"No party order {order}."))
        # What the customer's coupon would take off the menu price: where the
        # quote's discount starts.
        promotion = await coupons.find(session, found) if found.promo_code else None
        context.update(
            coupon_saving=rules.totals(found, cfg, promotion).discount,
            tab="orders", order=found, lines=rules.lines(found), ppp_total=rules.ppp_total(found),
            # Several meals: the dishes under each (dishes are chosen per meal).
            meal_groups=rules.groups(found), dish_field=editing.dish_field,
            meal_choices=[(g["key"], g["label"]) for g in rules.groups(found) if g["key"]],
            event_line=orders.event_line(found), tags=orders.tags(found),
            timeline=await orders.timeline(session, found),
            next_nudge=nudges.next_nudge(found, cfg), reasons=rules.bulk_reasons(found, cfg),
            menu_bill=rules.totals(found, cfg), page_url=sending.page_url(found),
            pay_url=sending.pay_url(found), in_window=sending.in_window(found),
            payment_label=payments.STATUSES.get(found.payment_status, found.payment_status),
            can_pay=payments.can_pay(found, cfg), is_test=payments.is_test(found, cfg),
            shiprocket_on=delivery.enabled(), courier=delivery.details(found),
            can_book=delivery.can_book(found), can_cancel_rider=delivery.can_cancel(found),
            max_weight=delivery.MAX_WEIGHT_KG,
            # Ready for Shadowfax, the second partner on the same `courier`
            # (app/party/shadowfax.py).
            sfx_on=party_shadowfax.enabled(), sfx_can_book=party_shadowfax.can_book(found),
            sfx_owns=party_shadowfax.owns(found),
            # DST India's own CRM (app/party/crm.py): is this order there yet.
            crm_line=party_crm.status(found) if party_crm.connected() else None,
            # Changing it by hand (party/editing.py): the kitchens to choose
            # from, the party menu's dishes to add, the event types.
            kitchens=await _kitchen_choices(session, found),
            menu_choices=editing.menu_choices(await party_menu.load(session)),
            event_types=[t for t in cfg.event_types if t != found.event_type],
            pin=editing.pin_text(found), auto_kitchen=editing.AUTO,
            # What the party page's first steps collected: Veg / Non-veg, the
            # meal sessions, the cuisines and the custom menu.
            food_choices=party_menu.FOOD_CHOICES,
            food_shown=party_menu.FOOD_SHORT.get(found.food_preference or "", ""),
            sessions=meal_sessions.of(found) if found.meal_sessions else [],
            session_line=meal_sessions.line, sessions_text=meal_sessions.as_text(found),
            custom=orders.custom_of(found), custom_text=orders.custom_text(found),
            diets=orders.DIETS, sources=orders.SOURCES, meal_short=orders.meal_short)
        return render(request, "admin/party.html", context)

    if tab in ("dashboard", "orders"):
        first, last = event_days(day_from, day_to)
        if tab == "dashboard":
            # The header's range (?range=today, 7, month ...), as SMO India's.
            # From-To without ?range= are links from before it. The day paid
            # is the usual basis; those older links meant the event date.
            rng, by = _dash_range(cfg, request.query_params.get("range"), day_from, day_to,
                                  asked_by)
            first, last = rng.first, rng.last
            context.update(rng=rng, presets=periods.PRESETS)
        between = _between(first, last, by, cfg.tz)
        open_ = PartyOrder.closed_at.is_(None)
        # An unpaid order has no paid date: the Dashboard's open leads and
        # stages then go by the day the lead came in, never a false 0.
        open_by = "lead" if tab == "dashboard" and by == "paid" else by
        open_between = _between(first, last, open_by, cfg.tz)
        # The Orders tab's stage chips count the kitchen it is filtered to.
        one_kitchen = _kitchen_filter(kitchen) if tab == "orders" else []
        stages = {stage: await _count(session, open_, PartyOrder.stage == stage, *open_between,
                                      *one_kitchen)
                  for stage in c.STAGES}
        context.update(
            stages=stages, by=by, open_by=open_by, date_by=DATE_BY,
            # The date filter (event or paid date), kept on the page's
            # links and the CSV link; `by` only when it is not the default.
            days={"from": first.isoformat() if first else "",
                  "to": last.isoformat() if last else "",
                  **({"by": by} if by != "event" else {})},
            shortcuts=_shortcuts(datetime.now(cfg.tz).date()))

    if tab == "orders":
        by_kitchen = _kitchen_filter(kitchen)
        kitchen = kitchen.strip() if by_kitchen else ""
        where = _filter(view) + between + _search(q) + by_kitchen
        total = await _count(session, *where)
        paged = listing.Page.of(page, PAGE_SIZE, total, per=request)
        page = paged.number
        rows = (await session.execute(
            select(PartyOrder).where(*where)
            .order_by(PartyOrder.needs_executive.desc(), PartyOrder.last_activity_at.desc())
            .offset(paged.offset).limit(paged.size))).scalars().all()
        kept = {"from": first.isoformat() if first else "", "to": last.isoformat() if last else "",
                **({"by": by} if by != "event" else {}), **({"kitchen": kitchen} if kitchen else {})}
        # The view links and the CSV keep the kitchen too.
        context["days"] = {**context["days"], **({"kitchen": kitchen} if kitchen else {})}
        context.update(
            rows=rows, total=total, page=page, pages=paged.pages, pager=paged,
            # The pager's links keep the tab, the view, the search and the dates.
            pager_url=lambda **kw: _url(request, tab="orders", view=view, q=q, **{**kept, **kw}),
            view=view, views=VIEWS, query=q, kitchen_filter=kitchen,
            kitchen_filter_name=await _kitchen_name(session, kitchen) if kitchen else "",
            next_nudges={row.number: nudges.next_nudge(row, cfg) for row in rows},
            subtotals={row.number: rules.subtotal(row) for row in rows})
    elif tab == "dashboard":
        # The cards follow the date filter; a test payment is neither a
        # confirmed order nor revenue.
        real = [PartyOrder.paid_at.is_not(None), PartyOrder.test_payment.is_(False), *between]
        revenue = await session.scalar(
            select(func.coalesce(func.sum(PartyOrder.amount_paid), 0)).where(*real)) or 0
        # What those paid orders were given off: coupons and executives' quote
        # discounts, as each order recorded it.
        discount = await session.scalar(
            select(func.coalesce(func.sum(PartyOrder.discount), 0)).where(*real)) or 0
        today = datetime.now(cfg.tz).date()
        # Who is waiting for the team now, newest first.
        waiting = (await session.execute(
            select(PartyOrder).where(open_, PartyOrder.needs_executive.is_(True))
            .order_by(PartyOrder.last_activity_at.desc()).limit(6))).scalars().all()
        # Paid events coming up: what the kitchens cook next.
        upcoming = (await session.execute(
            select(PartyOrder).where(
                PartyOrder.paid_at.is_not(None), PartyOrder.stage != c.DELIVERED,
                PartyOrder.event_date >= today,
                PartyOrder.event_date <= today + timedelta(days=UPCOMING_DAYS))
            .order_by(PartyOrder.event_date, PartyOrder.serving_time).limit(10))).scalars().all()
        context["dash"], funnel, gads, ads = await _dash_figures(
            session, cfg, current_user, first=first, last=last, by=by, real=real, today=today,
            page=request.query_params.get("days_page"))
        context.update(
            # "Arrange cards": admins only, saved for everyone (save_kpi_order).
            arrange_url=(str(request.url_for("admin_party_kpi_order"))
                         if current_user.is_admin else ""),
            span=reports.duration,
            days_url=lambda **kw: listing.url_with(
                request, days_page=kw.get("page")) + "#day-wise",
            waiting=waiting, waiting_total=await _count(
                session, open_, PartyOrder.needs_executive.is_(True)),
            upcoming=upcoming, upcoming_days=UPCOMING_DAYS,
            event_lines={row.number: orders.event_line(row) for row in upcoming},
            kpis={
                "open": await _count(session, open_, PartyOrder.paid_at.is_(None), *open_between),
                "executive": await _count(session, open_, PartyOrder.needs_executive.is_(True),
                                          *open_between),
                "pending": await _count(session, open_, PartyOrder.paid_at.is_(None),
                                        PartyOrder.payment_status == payments.LINK_SENT, *open_between),
                "confirmed": await _count(session, *real),
                "revenue": rules.show(revenue),
                "discount": rules.show(discount),
            },
            funnel=funnel, gads=gads, ads=ads)
    elif tab == "settings":
        context["target_months"] = [
            {"key": key, "label": date.fromisoformat(f"{key}-01").strftime("%b %Y"),
             "now": key == rules.today(cfg).strftime("%Y-%m"), **cfg.targets.get(key, {})}
            for key in targets.form_months(rules.today(cfg))]
    elif tab == "chats":
        from app.party import chats
        ask = chats.Ask.of(request)
        context.update(
            chats=await chats.party(
                session, periods.resolve(ask.range, ask.first, ask.last, tz=cfg.timezone, default="all"), ask,
                stages=c.STAGES, link=lambda number: _url(request, order=number),
                more=_url(request, tab="nudges", part="sent")),
            url_with=lambda **kw: listing.url_with(request, **kw))
    elif tab == "nudges":
        context.update(await _nudges_context(request, session, cfg, part, status=status,
                                             lead_flow=lead_flow, page=page,
                                             fresh=fresh == "1"))
    elif tab == "messages":
        context.update(texts=[(key, label, default, (cfg.texts or {}).get(key, ""))
                              for key, (label, default) in c.TEXTS.items()])
    elif tab == "menu":
        saved_by, saved_at = await party_menu.saved(session)
        party = await party_menu.load(session, fresh=True)
        # ?dish=P01 opens that dish's form, ?dish=new an empty one (admins).
        editing_dish = (next((d for d in party.dishes if d.code == dish), None)
                        if dish and dish != "new" else None)
        # Laid out as the SMO Menu page: a pill per cuisine, a search, a
        # folding section per category; each dish's prices changed on its row.
        form_context = _menu_form_context(party, cuisine, q)
        groups = party_menu.browse(party, cuisine=form_context["menu_back"]["cuisine"],
                                   query=q, keep=editing_dish.code if editing_dish else "")
        whole = dict(party.categories(hidden=True))
        context.update(form_context, menu_pills=form_context["menu_pills"],
                       menu_cuisine=form_context["menu_back"]["cuisine"],
                       menu_query=form_context["menu_back"]["q"], menu_groups=groups,
                       menu_shown=sum(len(dishes) for _, dishes in groups),
                       # Each category as a whole (its footer's Hide all / Show all).
                       menu_whole={name: {"dishes": len(dishes),
                                          "on": any(s.on_menu for d in dishes for s in d.sizes),
                                          "off": any(not s.on_menu for d in dishes
                                                     for s in d.sizes)}
                                   for name, dishes in whole.items()})
        context.update(party_menu=party, menu_counts=party.counts(), menu_by=saved_by,
                       menu_at=_local(cfg, saved_at) if saved_at else "",
                       with_pictures=sum(1 for dish in party.dishes if dish.picture),
                       dish_form=current_user.is_admin and (dish == "new" or editing_dish),
                       editing_dish=editing_dish)
    elif tab == "offers":
        found = await party_offers.load(session)
        today = rules.today(cfg)
        uses = await party_offers.usage(session, [o.code for o in found])
        context.update(
            offers=found, uses=uses, today=today,
            statuses={o.id: party_offers.status(o, today, uses[o.code].used) for o in found},
            status_labels=promotions.STATUS_LABELS, offer_types=party_offers.TYPES,
            headline=promotions.headline, conditions=promotions.conditions,
            editing=next((o for o in found if o.id == edit), None),
            new_code=promotions.generate_code("PARTY"))
    elif tab == "loyalty":
        held = await loyalty.balances(session)
        names = await _names(session, list(held))
        context.update(
            policy=await loyalty.policy(session), balances=sorted(
                held.items(), key=lambda kv: (-kv[1]["balance"], kv[0]))[:200],
            names=names, ledger=await loyalty.entries(session, limit=100),
            worth=lambda points: rules.show(Decimal(points) * context["policy"].point_value))
    elif tab == "customers":
        total = await reports.customer_count(session, q)
        paged = listing.Page.of(page, PAGE_SIZE, total, per=request)
        people = await reports.customers(session, q=q, offset=paged.offset, limit=paged.size)
        points = await loyalty.balances(session)
        # ?edit=<number>: that customer's name and email form.
        wanted = orders.digits(edit)
        editing_customer = next((p for p in people if p["number"] == wanted), None)
        if wanted and editing_customer is None:
            editing_customer = next((p for p in await reports.customers(session, q=wanted)
                                     if p["number"] == wanted), None)
        context.update(people=people, total=total, query=q, pager=paged,
                       editing_customer=editing_customer,
                       zoho_connected=customer_admin.zoho_connected(),
                       pager_url=lambda **kw: _url(request, tab="customers", q=q, **kw),
                       points={n: v["balance"] for n, v in points.items()},
                       loyalty_on=(await loyalty.policy(session)).enabled)
    elif tab == "kitchens":
        # Laid out like SMO's Kitchens page, with each kitchen's party orders
        # (party/kitchen_views.py). Edit, Pause and Add come back here (`back`).
        found = await kitchen_views.context(session, find=find, status=status, q=q)
        context.update(found, kitchens_url=str(request.url_for("admin_kitchens")),
                       kitchens_back=_path(_url(request, tab="kitchens", find=find,
                                                status=found["status"])))
    elif tab == "payouts":
        first, last = event_days(day_from, day_to)
        if not (day_from or day_to):
            # This month so far, on its own: what is owed now.
            last = rules.today(cfg)
            first = last.replace(day=1)
        # Paid date unless the event date is asked for (`by` above defaults to the event).
        asked = request.query_params.get("by", "")
        pay_by = asked if asked in reports.PAYOUT_BY else "paid"
        lines = (await reports.payouts(session, _between(first, last, pay_by, cfg.tz),
                                       with_tests=tests == "1")
                 if current_user.is_admin else [])
        context.update(payout_lines=lines, payout_totals=reports.payout_totals(lines),
                       payout_by=reports.PAYOUT_BY, by=pay_by, with_tests=tests == "1",
                       days={"from": reports.day(first), "to": reports.day(last),
                             "by": pay_by, **({"tests": "1"} if tests == "1" else {})})
    return render(request, "admin/party.html", context)


async def _kitchen_choices(session, order: PartyOrder) -> list:
    """The kitchens an order can be given by hand: the working ones, and its
    own even when it is switched off."""
    from app.db.models import Outlet

    return list((await session.execute(
        select(Outlet).where(or_(Outlet.is_active.is_(True), Outlet.id == order.outlet_id))
        .order_by(Outlet.name))).scalars())


async def _names(session, numbers: list[str]) -> dict[str, str]:
    """The name on each number's latest party order."""
    if not numbers:
        return {}
    found = {}
    for number, name, profile in (await session.execute(
            select(PartyOrder.whatsapp_number, PartyOrder.customer_name, PartyOrder.profile_name)
            .where(PartyOrder.whatsapp_number.in_(numbers))
            .order_by(PartyOrder.created_at))).all():
        found[number] = name or profile or found.get(number, "")
    return found


def readiness(cfg) -> list[str]:
    """What is missing before Party Orders can run for real customers."""
    missing = []
    if not payments.gateway_ready():
        missing.append("Razorpay keys: until they are set, only test payments work and a real "
                       "customer's order goes to an executive instead of Pay Now")
    if "localhost" in settings.public_base_url:
        missing.append("PUBLIC_BASE_URL: the party page's link needs the public address")
    if not cfg.team_numbers:
        missing.append("The team's WhatsApp numbers (Settings), to be told when an order "
                       "needs an executive")
    if not delivery.enabled():
        missing.append("Shiprocket's API user (DST_SHIPROCKET_EMAIL / _PASSWORD in .env), to "
                       "book riders for paid orders; until then the team delivers and presses "
                       "the updates")
    if not settings.enable_scheduler:
        missing.append("The scheduler (ENABLE_SCHEDULER in .env): without it no reminder, "
                       "lapsed payment link or rider update runs by itself")
    return missing


# --- settings -----------------------------------------------------------------------------
def _decimal(raw, default: str = "0") -> Decimal:
    try:
        return Decimal(locale.amount_text(str(raw or "")) or default)
    except (InvalidOperation, ValueError):
        raise PartyConfigError(f"{raw!r} is not an amount") from None


def _int(raw, name: str) -> int:
    try:
        return int(str(raw or "0").strip() or 0)
    except ValueError:
        raise PartyConfigError(f"{name}: {raw!r} is not a whole number") from None


async def _settings_problem(session, data: dict) -> None:
    """Raise for a setting that would quietly break the journey: a cuisine the
    Menu page does not have (an empty party menu), or a keyword so short, or
    so much the ordering bot's own, that food orders would land here."""
    from app.services import menu as menu_service
    from app.services import reply_triggers

    typed = config.PartyConfig.model_validate({"cuisines": data.get("cuisines") or [],
                                        "keywords": data.get("keywords") or ["party order"]})
    on_menu = await menu_service.list_cuisines(session)
    known = {c_.slug.lower() for c_ in on_menu} | {c_.name.lower() for c_ in on_menu}
    unknown = [name for name in typed.cuisines if name.lower() not in known]
    if unknown and on_menu:
        raise ValueError(f"no cuisine called {', '.join(unknown)} on the Menu page. "
                         f"Choose from: {', '.join(c_.name for c_ in on_menu)}")
    for keyword in typed.keywords:
        letters = "".join(ch for ch in keyword if ch.isalnum())
        if len(letters) < 4:
            raise ValueError(f"the keyword {keyword!r} is too short: every message holding "
                             "it would start a party order")
        if reply_triggers.matching(keyword) \
                or reply_triggers.normalise(keyword) in reply_triggers.BUILT_IN:
            raise ValueError(f"the keyword {keyword!r} is one the food-ordering bot answers: "
                             "choose another")


def _keyword_rows(form) -> dict:
    """The Settings page's keyword rows - each keyword with its match (Exact
    message / Contains the word / Starts with), as SMO's trigger keywords.
    The older one-per-line box (keywords) is still read when sent."""
    typed = form.getlist("keyword")
    if not typed:
        return {"keywords": str(form.get("keywords") or "")}
    hows = form.getlist("match")
    words, matches = [], {}
    for i, raw in enumerate(typed):
        word = " ".join(str(raw).split())
        if not word:
            continue
        words.append(word)
        matches[config.keyword_words(word)] = str(hows[i]) if i < len(hows) else config.CONTAINS
    return {"keywords": words, "keyword_match": matches}


@router.post("/settings", name="admin_party_settings")
async def save_settings(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    cfg = await config.load(session, fresh=True)
    back = _url(request, tab="settings")
    try:
        data = {
            **cfg.model_dump(),
            "mode": str(form.get("mode") or cfg.mode),
            "test_numbers": str(form.get("test_numbers") or ""),
            "test_payments": form.get("test_payments") == "1",
            **_keyword_rows(form),
            "ask_email": form.get("ask_email") == "1",
            "ask_proceed": form.get("ask_proceed") == "1",
            "proceed_choices": form.get("proceed_choices") == "1",
            "later_owner": " ".join(str(form.get("later_owner") or "").split())[:120],
            "event_types": str(form.get("event_types") or ""),
            "cuisines": str(form.get("cuisines") or ""),
            "min_lead_days": _int(form.get("min_lead_days"), "Lead days"),
            "max_days_ahead": _int(form.get("max_days_ahead"), "Days ahead"),
            "max_item_quantity": _int(form.get("max_item_quantity"), "Most of one dish"),
            "min_guests": _int(form.get("min_guests") or cfg.min_guests, "Fewest guests"),
            "notice_hours_day": _int(form.get("notice_hours_day", cfg.notice_hours_day),
                                     "Notice for daytime serving"),
            "notice_hours_night": _int(form.get("notice_hours_night", cfg.notice_hours_night),
                                       "Notice for night serving"),
            "night_from": str(form.get("night_from") or cfg.night_from),
            "night_until": str(form.get("night_until") or cfg.night_until),
            "multi_sessions": (form.get("multi_sessions") == "1") if "min_guests" in form
                              else cfg.multi_sessions,
            "min_guests_note": " ".join(str(form.get("min_guests_note")
                                            if "min_guests_note" in form
                                            else cfg.min_guests_note).split()),
            "bulk_item_quantity": _int(form.get("bulk_item_quantity"), "One dish's quantity"),
            "bulk_total_quantity": _int(form.get("bulk_total_quantity"), "Total quantity"),
            "bulk_guest_count": _int(form.get("bulk_guest_count"), "Guest count"),
            "bulk_cart_value": _decimal(form.get("bulk_cart_value")),
            "bulk_on_customisation": form.get("bulk_on_customisation") == "1",
            "delivery_charge": _decimal(form.get("delivery_charge")),
            "free_delivery_above": _decimal(form.get("free_delivery_above")),
            "payment_link_hours": _int(form.get("payment_link_hours"), "Payment link hours"),
            "team_numbers": str(form.get("team_numbers") or ""),
            "delivery_weight_kg": str(form.get("delivery_weight_kg")
                                      or cfg.delivery_weight_kg).strip(),
        }
        await _settings_problem(session, data)
        saved = await config.save(session, data, current_user.email)
    except (PartyConfigError, ValueError) as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    log.info("party_settings_saved", mode=saved.mode, ask_email=saved.ask_email,
             by=current_user.email)
    asks = "asks for the email" if saved.ask_email else "does not ask for the email"
    return redirect(back, flash=("success", f"Saved. Party Orders is {saved.mode}, and "
                                            f"{asks}."))


@router.post("/ad-spend", name="admin_party_ad_spend")
async def save_ad_spend(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    """One month's Google Ads spend, typed in by an admin (0 or empty removes
    it). An executive may neither see nor change it."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    cfg = await config.load(session, fresh=True)
    back = _url(request)
    try:
        month = config.month_key(form.get("month"))
        amount = _decimal(form.get("amount"))
        spend = {**cfg.ad_spend, month: amount}
        await config.save(session, {**cfg.model_dump(), "ad_spend": spend}, current_user.email)
    except (PartyConfigError, ValueError) as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    log.info("party_ad_spend_saved", month=month, by=current_user.email)
    shown = date.fromisoformat(f"{month}-01").strftime("%b %Y")
    return redirect(back, flash=("success", f"Saved the Google Ads spend for {shown}."
                                 if amount > 0 else f"Removed the Google Ads spend for {shown}."))


@router.post("/kpi-order", name="admin_party_kpi_order")
async def save_kpi_order(request: Request, session: AsyncSession = Depends(get_session),
                         current_user: AdminUser = Depends(require_admin)):
    """The KPI cards as an admin arranged them, for everyone on this
    dashboard. JSON {"order": [card keys]} or {"reset": true}."""
    if not current_user.is_admin:
        return JSONResponse({"ok": False, "error": "Only an admin can arrange the cards."},
                            status_code=403)
    try:
        body = await request.json()
    except ValueError:
        body = None
    keys = [] if isinstance(body, dict) and body.get("reset") else (
        body.get("order") if isinstance(body, dict) else None)
    known = (isinstance(keys, list) and all(isinstance(key, str) for key in keys)
             and len(set(keys)) == len(keys) and set(keys) <= set(dashboard.KPI_KEYS))
    if not known or (not keys and not body.get("reset")):
        return JSONResponse({"ok": False, "error": "Not saved: the cards sent are not this "
                                                   "dashboard's."}, status_code=400)
    await dashboard.save_kpi_order(session, keys, current_user.email)
    log.info("party_kpi_order_saved", order=",".join(keys) or "default", by=current_user.email)
    return JSONResponse({"ok": True, "order": dashboard.kpi_order(keys)})


@router.get("/report.xlsx", name="admin_party_report")
async def download_report(range_key: str = Query("", alias="range"),
                          day_from: str = Query("", alias="from"),
                          day_to: str = Query("", alias="to"), by: str = "",
                          session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    """The Dashboard's figures for its dates and the orders and leads behind
    them, as a spreadsheet (party/dashboard_report.py)."""
    cfg = await config.load(session)
    rng, by = _dash_range(cfg, range_key, day_from, day_to, by)
    first, last = rng.first, rng.last
    real = [PartyOrder.paid_at.is_not(None), PartyOrder.test_payment.is_(False),
            *_between(first, last, by, cfg.tz)]
    dash, *_ = await _dash_figures(session, cfg, current_user, first=first, last=last, by=by,
                                   real=real, today=datetime.now(cfg.tz).date())

    async def rows(where, *order_by):
        return (await session.execute(
            select(PartyOrder).where(*where).order_by(*order_by))).scalars().all()
    dates = (f"{first:%d %b %Y}" if first else "The first order") + " to " + (
        f"{last:%d %b %Y}" if last else "today")
    made = dashboard_report.workbook(
        dash, title=c.title(), cfg=cfg, admin=current_user.is_admin,
        dates=f"{rng.label} · {dates}" if first or last else rng.label,
        basis={"paid": "On the day paid", "event": "On the event date",
               "lead": "On the day the lead came in"}[by],
        confirmed=await rows(real, PartyOrder.paid_at, PartyOrder.number),
        leads=await rows(reports.created_between(first, last, cfg.tz), PartyOrder.created_at))
    name = "party-report" + (f"-{first}" if first else "") + (f"-to-{last}" if last else "")
    return Response(made, media_type="application/vnd.openxmlformats-officedocument."
                                     "spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}.xlsx"'})


@router.post("/targets", name="admin_party_targets")
async def save_targets(request: Request, session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    """Party Orders' own targets: paid orders and revenue for each month, and
    the standing % for new customer conversion and repeat rate. An empty box
    is no target; months the form does not show keep theirs. Admins only."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    cfg = await config.load(session, fresh=True)
    back = _url(request, tab="settings") + "#targets"

    def number(raw, name: str) -> Decimal | None:
        if not str(raw or "").strip():
            return None
        try:
            return _decimal(str(raw).replace("%", ""))
        except (ValueError, InvalidOperation):
            raise ValueError(f"{name}: {raw!r} is not a number") from None
    try:
        months = dict(cfg.targets)
        for month, count, amount in zip(form.getlist("month"), form.getlist("orders"),
                                        form.getlist("revenue")):
            month = config.month_key(month)
            months[month] = {"orders": number(count, f"{month} orders"),
                             "revenue": number(amount, f"{month} revenue")}
        await config.save(session, {
            **cfg.model_dump(), "targets": months,
            "target_conversion": number(form.get("target_conversion"), "Conversion"),
            "target_repeat": number(form.get("target_repeat"), "Repeat rate")},
            current_user.email)
    except (PartyConfigError, ValueError) as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    log.info("party_targets_saved", by=current_user.email)
    return redirect(back, flash=("success", "Targets saved. The Dashboard compares with them now."))


@router.post("/google-ads", name="admin_party_google_ads")
async def save_google_ads(request: Request, session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    """Connect Google Ads: save the account and credentials, then read the
    last 30 days once to say whether it works. "Disconnect" clears them."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admins only")
    form = await request.form()
    back = _url(request, tab="settings")
    # The credentials first: with no encryption key they are refused, and then
    # nothing else is saved either.
    keys = ("GOOGLE_ADS_CREDENTIALS_JSON", "GOOGLE_ADS_CUSTOMER_ID",
            "GOOGLE_ADS_LOGIN_CUSTOMER_ID", "GOOGLE_ADS_CAMPAIGN_MATCH")
    if form.get("disconnect") == "1":
        await settings_store.save_many(session, dict.fromkeys(keys, ""), allow_blank=set(keys),
                                       updated_by=current_user.email)
        google_ads.clear_cache()
        return redirect(back, flash=("success", "Google Ads is disconnected."))

    account = google_ads.customer_id(str(form.get("customer_id") or ""))
    typed_manager = str(form.get("login_customer_id") or "").strip()
    manager = google_ads.customer_id(typed_manager)
    pasted = str(form.get("credentials") or "").strip()
    try:
        if not account or (typed_manager and not manager):
            raise ValueError("a Google Ads customer ID has 10 digits, like 123-456-7890.")
        if pasted:
            google_ads.credentials(pasted)
        elif not settings.google_ads_credentials_json:
            raise ValueError("paste the credentials JSON.")
        await settings_store.save_many(session, dict(zip(keys, (
            pasted, account, manager,
            " ".join(str(form.get("campaign_match") or "").split())))), updated_by=current_user.email)
    except (ValueError, google_ads.GoogleAdsError, settings_store.SecretsUnavailable) as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    # Before Google is asked: SQLite has one writer, and until this is
    # committed every other write (messages, orders) waits for Google's answer.
    await session.commit()
    google_ads.clear_cache()
    log.info("party_google_ads_saved", account=account, by=current_user.email)
    today = rules.today(await config.load(session))
    found = await google_ads.report(today - timedelta(days=29), today, today)
    if found is None or found.error:
        return redirect(back, flash=("error", "Saved, but Google Ads cannot be read yet. "
                                              f"{found.error if found else ''}"))
    count = len(found.campaigns)
    return redirect(back, flash=("success", f"Google Ads is connected: {count} "
                                            f"campaign{'' if count == 1 else 's'} ran in the "
                                            "last 30 days."))


def _nudge_range(request: Request, cfg) -> periods.Range:
    """The Sent messages and Report dates: a preset (?range=30) or From/To,
    in Party Orders' own timezone; the last 30 days when nothing is chosen."""
    q = request.query_params
    custom = q.get("from") or q.get("to")
    return periods.resolve(q.get("range") or (periods.CUSTOM if custom else None),
                           q.get("from"), q.get("to"), tz=cfg.timezone, default="30")


async def _nudges_context(request: Request, session: AsyncSession, cfg, part: str, *,
                          status: str, lead_flow: str, page: int, fresh: bool) -> dict:
    """The Nudges tab, laid out like the other bots' Nudges page: the on / off
    bar, a warning for templates WhatsApp would not take, then its sections."""
    part = part if part in nudge_views.SECTIONS else "rules"
    # Approval is read again on Messages and on "Check approval now";
    # elsewhere the last five minutes' answer does.
    live = await wa_templates.live(fresh=fresh or part == "messages")
    out: dict = {
        "part": part, "sections": nudge_views.SECTIONS, "hours": range(0, 25), "live": live,
        "blocked": nudge_views.blocked(cfg, live), "waiting": nudge_views.waiting(live),
        "nudge_url": lambda **kw: _url(request, tab="nudges", **kw),
        "nudge_text": {key: ", ".join(format(h, "g") for h in cfg.nudge_hours.get(key, []))
                       for key in c.NUDGE_RULES},
        "escalate_text": {key: format(cfg.escalate_hours.get(key, 0), "g")
                          for key in c.NUDGE_RULES},
        # Reminder 1 and 2's template per stage (the last one repeats).
        "stage_templates": {key: [cfg.template_for(key, 1), cfg.template_for(key, 2)]
                            for key in c.NUDGE_RULES},
        # The party stages each rule watches ("Link sent, Event details pending").
        "rule_stages": {key: [c.STAGES[stage] for stage, (rule, _) in c.NUDGE_STAGES.items()
                              if rule == key] for key in c.NUDGE_RULES},
        "choices": wa_templates.choices, "update_labels": UPDATE_LABELS,
        "fields": wa_templates.FIELDS, "catalogue": wa_templates.CATALOGUE}
    if part == "messages":
        out["templates"] = nudge_views.catalogue_rows(cfg, live)
    if part == "leads":
        rows = await nudge_views.leads(session)
        counts = {key: 0 for key in nudge_views.FLOWS}
        for _, key in rows:
            counts[key] = counts.get(key, 0) + 1
        chosen = lead_flow if lead_flow in nudge_views.FLOWS else ""
        if chosen:
            rows = [row for row in rows if row[1] == chosen]
        paged = listing.Page.of(page, PAGE_SIZE, len(rows))
        shown = rows[paged.offset:paged.offset + paged.size]
        out.update(flows=nudge_views.FLOWS, flow=chosen, flow_counts=counts, lead_rows=shown,
                   next_of={o.id: nudges.next_nudge(o, cfg) for o, _ in shown},
                   pager=paged,
                   pager_url=lambda **kw: _url(request, tab="nudges", part="leads",
                                               flow=chosen, **kw))
    if part in ("sent", "report"):
        rng = _nudge_range(request, cfg)
        where = rng.where(PartyEvent.at)
        out.update(rng=rng, presets=periods.PRESETS,
                   csv_query=urlencode(rng.query()))
        if part == "sent":
            rows = await nudge_views.sent(session, where)
            chosen = status if status in nudge_views.STATUSES else ""
            out["sent_summary"] = nudge_views.summary(rows)
            if chosen:
                rows = [row for row in rows if row.status == chosen]
            paged = listing.Page.of(page, 100, len(rows))
            kept = {**rng.query(), "status": chosen}
            out.update(sent_rows=rows[paged.offset:paged.offset + paged.size], status=chosen,
                       statuses=nudge_views.STATUSES, pager=paged,
                       pager_url=lambda **kw: _url(request, tab="nudges", part="sent",
                                                   **{**kept, **kw}),
                       status_url=lambda key: _url(request, tab="nudges", part="sent",
                                                   **{**rng.query(), "status": key}),
                       rule_name=nudge_views.rule_name)
        else:
            out["report"] = await nudge_views.report(session, where)
    return out


def _stage_templates(form, key: str) -> list[str]:
    first = str(form.get(f"template_{key}_1") or "").strip()
    second = str(form.get(f"template_{key}_2") or "").strip()
    if not first:
        return []
    return [first, second] if second and second != first else [first]


@router.post("/nudges", name="admin_party_nudges")
async def save_nudges(request: Request, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """The Nudges tab, one part at a time as on the other bots' Nudges page
    (`part`): "settings" the on / off bar and the send hours, "rules" the
    Targeting Rules (reminders, their On switches and templates, the hand-over
    to an executive), "sequence" the Later check-in and the updates after
    payment. Without `part`, all of them at once."""
    form = await request.form()
    cfg = await config.load(session, fresh=True)
    part = str(form.get("part") or "")
    shown = str(form.get("shown") or part)
    back = _url(request, tab="nudges",
                part=shown if shown in nudge_views.SECTIONS and shown != "rules" else "")
    data = cfg.model_dump()
    try:
        if part in ("", "settings"):
            data.update({
                "nudges_on": form.get("nudges_on") == "1",
                "timezone": str(form.get("timezone") or cfg.timezone).strip(),
                "send_from_hour": _int(form.get("send_from_hour"), "Send from"),
                "send_until_hour": _int(form.get("send_until_hour"), "Send until")})
        if part in ("", "rules"):
            data.update({
                "nudge_hours": {key: str(form.get(f"nudge_{key}") or "")
                                for key in c.NUDGE_RULES if f"nudge_{key}" in form},
                "escalate_hours": {key: str(form.get(f"escalate_{key}") or "0")
                                   for key in c.NUDGE_RULES if f"escalate_{key}" in form},
                # Reminder 1's and 2's template; an empty second one repeats the
                # first, an empty first one means none goes after the 24 hours.
                "nudge_templates": {**cfg.nudge_templates,
                                    **{key: _stage_templates(form, key)
                                       for key in c.NUDGE_RULES if f"template_{key}_1" in form}}})
            if part == "rules":
                # Each stage's On switch (an unticked box is not sent at all).
                data["nudges_off"] = [key for key in c.NUDGE_RULES if f"on_{key}" not in form]
        if part in ("", "sequence"):
            data.update({
                "later_template": str(form.get("later_template", cfg.later_template) or "").strip(),
                "update_templates": {**cfg.update_templates,
                                     **{key: str(form.get(f"update_{key}") or "").strip()
                                        for key in UPDATE_LABELS if f"update_{key}" in form}}})
        saved = await config.save(session, data, current_user.email)
    except (PartyConfigError, ValueError) as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    log.info("party_nudges_saved", part=part or "all", on=saved.nudges_on, by=current_user.email)
    state = "on" if saved.nudges_on else "off"
    done = {"rules": "Saved the targeting rules.",
            "sequence": "Saved the Later check-in and the updates."}.get(part, "Saved.")
    return redirect(back, flash=("success", f"{done} The follow-ups are {state}."))


@router.get("/nudges/sent.csv", name="admin_party_nudges_sent_csv")
async def nudges_sent_csv(request: Request, session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    """The Nudges tab's Sent messages, for the same dates."""
    cfg = await config.load(session)
    rng = _nudge_range(request, cfg)
    rows = await nudge_views.sent(session, rng.where(PartyEvent.at))
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(("When", "Party Order ID", "Customer name", "WhatsApp number", "For",
                     "Template", "Status", "Detail"))
    for row in rows:
        o = row.order
        writer.writerow([_local(cfg, row.event.at), o.number,
                         o.customer_name or o.profile_name or "", o.whatsapp_number, row.what,
                         row.template, nudge_views.STATUSES[row.status], row.event.detail])
    return _csv(out, f"party-nudges-sent-{rng.key}.csv")


@router.get("/nudges/report.csv", name="admin_party_nudges_report_csv")
async def nudges_report_csv(request: Request, session: AsyncSession = Depends(get_session),
                            current_user: AdminUser = Depends(require_admin)):
    """The Nudges tab's Report, for the same dates."""
    cfg = await config.load(session)
    rng = _nudge_range(request, cfg)
    found = await nudge_views.report(session, rng.where(PartyEvent.at))
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(("Stage", *nudge_views.COLUMNS))
    writer.writerows(row.cells() for row in found.rows if row.any)
    writer.writerow(found.total.cells())
    return _csv(out, f"party-nudges-report-{rng.key}.csv")


def _csv(out: io.StringIO, name: str) -> StreamingResponse:
    return StreamingResponse(iter([out.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/import", name="admin_party_import")
async def import_leads(request: Request, session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    """Party leads from an uploaded CSV: the first template, then the nudges."""
    form = await request.form()
    back = _url(request, tab="orders")
    upload = form.get("file")
    try:
        rows = await uploads.read(upload, imports.COLUMNS, required="whatsapp")
    except uploads.UploadError as exc:
        return redirect(back, flash=("error", str(exc)))
    cfg = await config.load(session, fresh=True)
    report = await imports.import_leads(
        session, cfg, rows, country_code=str(form.get("country_code") or ""),
        filename=(getattr(upload, "filename", "") or "")[:80],
        by=current_user.name or current_user.email)
    note = ""
    if report.added:
        if cfg.mode == "off":
            note = " Party Orders is off: nothing is sent until it is on (Settings)."
        elif not cfg.nudges_on:
            note = " The follow-ups are off (Nudges tab): nothing is sent until they are on."
        elif not imports.first_template(cfg):
            note = (" No template is chosen for event-details reminder 1 (Nudges tab), so "
                    "WhatsApp cannot reach them yet.")
        else:
            note = (" Each gets the event-details template within a few minutes (inside the "
                    "sending hours), then the reminders.")
            if cfg.mode == "test":
                note += " Test mode: only the test numbers are messaged."
    return redirect(back, flash=("success" if report.added or not report.skipped else "warning",
                                 report.message("party lead") + note))


@router.post("/messages", name="admin_party_messages")
async def save_messages(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    """The bot's wording: a message left empty (or as the default) says the default."""
    form = await request.form()
    cfg = await config.load(session, fresh=True)
    texts = {}
    for key, (_, default) in c.TEXTS.items():
        said = str(form.get(f"text_{key}") or "").replace("\r\n", "\n").strip()
        if said and said != default:
            texts[key] = said[:1500]
    await config.save(session, {**cfg.model_dump(), "texts": texts}, current_user.email)
    return redirect(_url(request, tab="messages"),
                    flash=("success", f"Saved. {len(texts)} of {len(c.TEXTS)} messages use "
                                      "your own wording."))


def _offer_form(form) -> dict:
    """An offer's fields from the Offers form (blank numbers are no limit)."""
    def number(name):
        raw = str(form.get(name) or "").strip()
        return raw or None

    def day(name):
        raw = str(form.get(name) or "").strip()
        return raw or None
    return {"code": str(form.get("code") or ""), "title": str(form.get("title") or ""),
            "tag": str(form.get("tag") or ""), "description": str(form.get("description") or ""),
            "discount_type": str(form.get("discount_type") or "percent"),
            "discount_value": number("discount_value") or "0",
            "max_discount": number("max_discount"), "min_order": number("min_order") or "0",
            "usage_limit": number("usage_limit"),
            "per_customer_limit": number("per_customer_limit"),
            "first_order_only": form.get("first_order_only") == "1",
            "starts_on": day("starts_on"), "ends_on": day("ends_on"),
            "listed": form.get("listed") == "1", "is_active": form.get("is_active") == "1"}


@router.post("/offers", name="admin_party_offers")
async def save_offer(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """Add a party offer, or change one (`offer_id`)."""
    _admins_only(current_user)
    form = await request.form()
    offer_id = str(form.get("offer_id") or "")
    try:
        offer = await party_offers.save(session, _offer_form(form), current_user.email,
                                        offer_id=offer_id)
    except party_offers.OfferError as exc:
        return redirect(_url(request, tab="offers", edit=offer_id),
                        flash=("error", f"Not saved: {exc}"))
    return redirect(_url(request, tab="offers"),
                    flash=("success", f"{offer.code} {'saved' if offer_id else 'added'}."))


@router.post("/offers/{offer_id}/{action}", name="admin_party_offer_action")
async def offer_action(offer_id: str, action: str, request: Request,
                       session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    """Pause, start again, or delete a party offer."""
    _admins_only(current_user)
    back = _url(request, tab="offers")
    try:
        if action in ("pause", "resume"):
            offer = await party_offers.set_active(session, offer_id, action == "resume",
                                                  current_user.email)
            said = f"{offer.code} {'is live again' if offer.is_active else 'is paused'}."
        elif action == "delete":
            if (await request.form()).get("sure") != "1":
                return redirect(back, flash=("error", "Tick the box to confirm the delete."))
            offer = await party_offers.delete(session, offer_id, current_user.email)
            said = (f"{offer.code} deleted. Orders that used it keep their discount.")
        else:
            raise HTTPException(404)
    except party_offers.OfferError as exc:
        return redirect(back, flash=("error", str(exc)))
    return redirect(back, flash=("success", said))


@router.post("/loyalty", name="admin_party_loyalty")
async def save_loyalty(request: Request, session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    """The party points' rules, and their on/off switch."""
    _admins_only(current_user)
    form = await request.form()
    fields = ("name", "points_per_currency", "minimum_earn_subtotal", "first_order_bonus",
              "point_value", "minimum_redeem_points", "maximum_redeem_percent",
              "maximum_redeem_amount")
    data = {key: str(form.get(key) or "").strip() for key in fields}
    data = {k: v for k, v in data.items() if v != ""}
    data["enabled"] = form.get("enabled") == "1"
    try:
        saved = await loyalty.save_policy(session, data, current_user.email)
    except loyalty.LoyaltyError as exc:
        return redirect(_url(request, tab="loyalty"), flash=("error", f"Not saved: {exc}"))
    return redirect(_url(request, tab="loyalty"), flash=(
        "success", f"Saved. {saved.name} is {'ON' if saved.enabled else 'OFF'}."))


@router.post("/loyalty/adjust", name="admin_party_loyalty_adjust")
async def adjust_points(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    """Add or take points by hand, with the reason on the customer's timeline."""
    _admins_only(current_user)
    form = await request.form()
    try:
        points = int(str(form.get("points") or "0").replace(",", "").strip() or 0)
    except ValueError:
        return redirect(_url(request, tab="loyalty"),
                        flash=("error", "Points are a whole number, such as 100 or -50."))
    try:
        now_has = await loyalty.adjust(session, str(form.get("number") or ""), points,
                                       str(form.get("note") or ""), current_user.email)
    except loyalty.LoyaltyError as exc:
        return redirect(_url(request, tab="loyalty"), flash=("error", str(exc)))
    return redirect(_url(request, tab="loyalty"),
                    flash=("success", f"Done: they now have {now_has:,} points."))


@router.get("/payouts.csv", name="admin_party_payouts_csv")
async def payouts_csv(day_from: str = Query("", alias="from"), day_to: str = Query("", alias="to"),
                      by: str = "paid", tests: str = "",
                      session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """Every paid party order in the dates with its kitchen and the PPP it is
    owed: admins only, as the PPP is."""
    _admins_only(current_user)
    cfg = await config.load(session)
    first, last = event_days(day_from, day_to)
    pay_by = by if by in reports.PAYOUT_BY else "paid"
    lines = await reports.payouts(session, _between(first, last, pay_by, cfg.tz),
                                  with_tests=tests == "1")
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(("Kitchen", "Kitchen code", "Party Order ID", "Customer name", "Event date",
                     "Paid on", "Dishes (menu price)", "Discount", "Paid", "PPP owed",
                     "Every dish has a PPP", "Test payment"))
    for line in lines:
        for row in line.rows:
            o = row["order"]
            writer.writerow([line.name, line.code, o.number, o.customer_name or "",
                             o.event_date.isoformat() if o.event_date else "",
                             _local(cfg, o.paid_at), o.dish_total, o.discount or 0,
                             o.amount_paid if o.amount_paid is not None else o.total,
                             row["ppp"] if row["ppp"] is not None else "",
                             "yes" if row["complete"] else "no",
                             "yes" if o.test_payment else "no"])
    name = f"party-payouts-{reports.day(first) or 'start'}-to-{reports.day(last) or 'now'}.csv"
    return StreamingResponse(iter([out.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _admins_only(current_user: AdminUser) -> None:
    """The party menu's file carries each size's PPP: admins only, as ad spend is."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admins only")


@router.post("/menu", name="admin_party_menu")
async def upload_menu(request: Request, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """The party menu from an uploaded CSV: it replaces the whole menu, or
    nothing changes."""
    _admins_only(current_user)
    back = _url(request, tab="menu")
    upload = (await request.form()).get("file")
    if upload is None or not hasattr(upload, "read"):
        return redirect(back, flash=("error", "Choose the menu's CSV file first."))
    try:
        menu = party_menu.from_csv(await upload.read(party_menu.MAX_BYTES + 1))
    except party_menu.MenuError as exc:
        return redirect(back, flash=("error", str(exc)))
    await party_menu.save(session, menu, current_user.email)
    counts = menu.counts()
    log.info("party_menu_saved", dishes=counts["dishes"], sizes=counts["sizes"],
             by=current_user.email)
    note = ("" if menu.active else " None of it is on the menu, so the party page shows the "
            "everyday menu.")
    return redirect(back, flash=("success", f"Saved the party menu: {counts['dishes']} dishes, "
                                            f"{counts['sizes']} sizes.{note}"))


@router.get("/menu.csv", name="admin_party_menu_csv")
async def download_menu(session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    """The party menu as the upload reads it, PPP included."""
    _admins_only(current_user)
    menu = await party_menu.load(session, fresh=True)
    return StreamingResponse(
        iter([party_menu.to_csv(menu)]), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="party-menu.csv"'})


MAX_PICTURE_BYTES = 8 * 2**20
MAX_PICTURES = 200


@router.post("/menu/pictures", name="admin_party_menu_pictures")
async def upload_pictures(request: Request, session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    """Dish photos, each named by its dish's code (P01.jpg, P02.png ...): kept
    with the business's other menu photos and shown on the party page."""
    _admins_only(current_user)
    back = _url(request, tab="menu")
    form = await request.form()
    files = [f for f in form.getlist("files")
             if hasattr(f, "read") and (getattr(f, "filename", "") or "").strip()]
    menu = (await party_menu.load(session, fresh=True)).model_copy(deep=True)
    if not menu.dishes:
        return redirect(back, flash=("error", "Upload the menu's CSV first, then its pictures."))
    if not files:
        return redirect(back, flash=("error", "Choose the pictures first."))
    dishes = {dish.code: dish for dish in menu.dishes}
    done, unknown, failed = [], [], []
    for upload in files[:MAX_PICTURES]:
        name = upload.filename.replace("\\", "/").rsplit("/", 1)[-1]
        code = re.split(r"[^A-Za-z0-9]", name, maxsplit=1)[0].upper()
        dish = dishes.get(code)
        if dish is None:
            unknown.append(name)
            continue
        data = await upload.read(MAX_PICTURE_BYTES + 1)
        # The photo's own digest is in its name: /media is cached for good, so
        # a new photo for a dish must be a new address.
        url = (None if not data or len(data) > MAX_PICTURE_BYTES else
               media.store_bytes(data, key=f"party-menu:{code}:{hashlib.sha1(data).hexdigest()}"))
        if not url:
            failed.append(name)
            continue
        dish.picture = url
        done.append(code)
    if done:
        await party_menu.save(session, menu, current_user.email)
    log.info("party_menu_pictures", saved=len(done), unknown=len(unknown), failed=len(failed),
             by=current_user.email)
    parts = [f"{len(done)} picture{'' if len(done) == 1 else 's'} saved"]
    if unknown:
        parts.append(f"{len(unknown)} not named by a dish code on the menu "
                     f"({', '.join(unknown[:5])}{' …' if len(unknown) > 5 else ''})")
    if failed:
        parts.append(f"{len(failed)} could not be read as a picture (8 MB at most): "
                     f"{', '.join(failed[:5])}")
    return redirect(back, flash=("success" if done and not (unknown or failed) else
                                 "warning" if done else "error", "; ".join(parts) + "."))


@router.post("/menu/clear", name="admin_party_menu_clear")
async def clear_menu(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """No party menu: the party page shows the everyday menu again."""
    _admins_only(current_user)
    await party_menu.save(session, party_menu.PartyMenu(), current_user.email)
    log.info("party_menu_cleared", by=current_user.email)
    return redirect(_url(request, tab="menu"),
                    flash=("success", "The party menu is removed. The party page shows the "
                                      "everyday menu (Settings: Cuisines)."))


def _menu_form_context(party: party_menu.PartyMenu, cuisine: str, q: str) -> dict:
    """What the Menu tab's dish form needs (admin/_party_dish_form.html): on
    the tab itself, and alone for a dish's Edit full details when it opens."""
    pills = party_menu.cuisine_tabs(party)
    pill = next((p for p in pills if p["slug"] == cuisine), None)
    return {"menu_pills": pills, "menu_pill": pill,
            "menu_back": {"cuisine": pill["slug"] if pill else "", "q": (q or "").strip()},
            "thumb": media_thumbs.thumb_url, "max_sizes": party_menu.MAX_SIZES,
            "next_code": party_menu.next_code(party), "food_labels": party_menu.FOOD_LABELS,
            "menu_categories": [name for name, _ in party.categories(hidden=True)],
            "menu_cuisines": sorted({*party.cuisines(),
                                     *(c_ for c_, _ in party_menu.CUISINE_WORDS)})}


@router.get("/menu/dish/form", name="admin_party_menu_dish_form")
async def dish_form(request: Request, code: str = "", cuisine: str = "", q: str = "",
                    session: AsyncSession = Depends(get_session),
                    current_user: AdminUser = Depends(require_admin)):
    """One dish's Edit full details on the Menu tab, fetched when it is opened
    (61 dishes' whole forms at once would make the page heavy)."""
    _admins_only(current_user)
    party = await party_menu.load(session, fresh=True)
    found = next((d for d in party.dishes if d.code == code.strip().upper()), None)
    if found is None:
        raise HTTPException(status_code=404, detail="No such dish on the party menu")
    return render(request, "admin/_party_dish_form_one.html",
                  {"current_user": current_user, "d": found,
                   **_menu_form_context(party, cuisine, q)})


def _menu_url(request: Request, form, **query) -> str:
    """Back to the Menu tab as it was: the cuisine pill and search the form
    was sent from (its back_cuisine / back_q fields)."""
    return _url(request, tab="menu", cuisine=str(form.get("back_cuisine") or ""),
                q=str(form.get("back_q") or ""), **query)


@router.post("/menu/dish", name="admin_party_menu_dish")
async def save_dish(request: Request, session: AsyncSession = Depends(get_session),
                    current_user: AdminUser = Depends(require_admin)):
    """One dish of the party menu added or changed on the Menu tab: its name,
    category, description, picture and sizes (each with its price, PPP and
    whether it is on the menu). Admins only, as the PPP is."""
    _admins_only(current_user)
    form = await request.form()
    original = str(form.get("original") or "").strip().upper()
    back = _menu_url(request, form, dish=original or "new")
    sizes = [{"label": label, "price": price, "ppp": ppp,
              "on_menu": str(index) in form.getlist("size_on")}
             for index, (label, price, ppp) in enumerate(zip(
                 form.getlist("size_label"), form.getlist("size_price"),
                 form.getlist("size_ppp")))
             if str(index) not in form.getlist("size_remove")]
    picture = "" if form.get("picture_remove") == "1" else None
    upload = form.get("picture")
    menu = await party_menu.load(session, fresh=True)
    try:
        if upload is not None and hasattr(upload, "read") \
                and (getattr(upload, "filename", "") or "").strip():
            data = await upload.read(MAX_PICTURE_BYTES + 1)
            key = original or str(form.get("code") or "new").strip().upper() or "new"
            picture = (None if not data or len(data) > MAX_PICTURE_BYTES else media.store_bytes(
                data, key=f"party-menu:{key}:{hashlib.sha1(data).hexdigest()}"))
            if not picture:
                raise party_menu.MenuError("Not saved: the picture could not be read (a JPG, "
                                           "PNG or WebP of 8 MB at most).")
        menu = party_menu.with_dish(
            menu, original=original, code=str(form.get("code") or ""),
            name=str(form.get("name") or ""), category=str(form.get("category") or ""),
            description=str(form.get("description") or ""), sizes=sizes, picture=picture,
            food=str(form.get("food") or "") if "food" in form else None,
            cuisine=str(form.get("cuisine") or "") if "cuisine" in form else None)
    except party_menu.MenuError as exc:
        return redirect(back, flash=("error", str(exc)))
    await party_menu.save(session, menu, current_user.email)
    saved = next(d for d in menu.dishes if d.code == (original or menu.dishes[-1].code))
    log.info("party_menu_dish_saved", code=saved.code, new=not original, by=current_user.email)
    said = f"{saved.name} ({saved.code}) {'saved' if original else 'added to the party menu'}."
    if not menu.active:
        said += " Nothing on the menu is on sale, so the party page shows the everyday menu."
    return redirect(_menu_url(request, form) + f"#dish-{saved.code}", flash=("success", said))


@router.post("/menu/dish/delete", name="admin_party_menu_dish_delete")
async def delete_dish(request: Request, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """One dish taken off the party menu. Orders that have it keep their lines."""
    _admins_only(current_user)
    form = await request.form()
    code = str(form.get("code") or "").strip().upper()
    try:
        menu, gone = party_menu.without_dish(await party_menu.load(session, fresh=True), code)
    except party_menu.MenuError as exc:
        return redirect(_menu_url(request, form), flash=("error", str(exc)))
    await party_menu.save(session, menu, current_user.email)
    log.info("party_menu_dish_deleted", code=code, by=current_user.email)
    said = f"{gone.name} ({gone.code}) is off the party menu. Orders that have it keep it."
    if not menu.active:
        said += " Nothing is left on sale, so the party page shows the everyday menu."
    return redirect(_menu_url(request, form), flash=("success", said))


@router.post("/menu/dish/prices", name="admin_party_menu_dish_prices")
async def dish_prices(request: Request, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """One dish's prices, PPP and On menu saved from its row on the Menu tab,
    as the SMO Menu page's quick edit: it sends nothing else, so it cannot
    blank a description. Admins only, as the PPP is."""
    _admins_only(current_user)
    form = await request.form()
    code = str(form.get("code") or "").strip().upper()
    on = set(form.getlist("size_on"))
    rows = [{"key": key, "price": price, "ppp": ppp, "on_menu": str(index) in on}
            for index, (key, price, ppp) in enumerate(zip(
                form.getlist("size_key"), form.getlist("size_price"), form.getlist("size_ppp")))]
    try:
        menu, saved = party_menu.with_prices(await party_menu.load(session, fresh=True),
                                             code, rows)
    except party_menu.MenuError as exc:
        # No #dish-: the message is at the top of the page.
        return redirect(_menu_url(request, form), flash=("error", str(exc)))
    await party_menu.save(session, menu, current_user.email)
    log.info("party_menu_prices_saved", code=code, by=current_user.email)
    said = f"{saved.name} ({saved.code}) saved."
    if not saved.on_sale():
        said += " None of its sizes is on the menu now, so the party page does not show it."
    if not menu.active:
        said += " Nothing on the menu is on sale, so the party page shows the everyday menu."
    return redirect(_menu_url(request, form) + f"#dish-{code}", flash=("success", said))


@router.post("/menu/category", name="admin_party_menu_category")
async def menu_category(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    """A whole category of the party menu renamed, or every size of its dishes
    put on the menu or taken off it (its section's footer on the Menu tab)."""
    _admins_only(current_user)
    form = await request.form()
    name, action = str(form.get("category") or ""), str(form.get("action") or "")
    back = _menu_url(request, form)
    if action not in ("rename", "show", "hide"):
        return redirect(back, flash=("error", "Choose Rename, Show all or Hide all."))
    try:
        menu, count = party_menu.with_category(
            await party_menu.load(session, fresh=True), name,
            rename=str(form.get("new_name") or "") if action == "rename" else None,
            on_menu=None if action == "rename" else action == "show")
    except party_menu.MenuError as exc:
        return redirect(back, flash=("error", str(exc)))
    await party_menu.save(session, menu, current_user.email)
    log.info("party_menu_category", category=name, action=action, dishes=count,
             by=current_user.email)
    dishes = f"{count} dish{'es' if count != 1 else ''}"
    said = {"rename": f"{name} is now {str(form.get('new_name') or '').strip()} ({dishes}).",
            "show": f"Every size of {name} is on the menu ({dishes}).",
            "hide": f"{name} is off the menu ({dishes}); the party page does not show it."}[action]
    if not menu.active:
        said += " Nothing on the menu is on sale, so the party page shows the everyday menu."
    return redirect(back, flash=("success", said))


@router.post("/customers/edit", name="admin_party_customer")
async def edit_customer(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    """A customer's name and email, on every party order of their number."""
    form = await request.form()
    q = str(form.get("q") or "")
    back = _url(request, tab="customers", q=q)
    try:
        changed = await editing.customer(session, str(form.get("number") or ""), form,
                                         current_user.name or current_user.email)
    except ValueError as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    return redirect(back, flash=("success", f"Saved on {changed} party order"
                                            f"{'' if changed == 1 else 's'}." if changed
                                 else "Nothing changed."))



@router.post("/customers/delete", name="admin_party_customer_delete")
async def delete_customer(request: Request, session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    """Delete a number, so the bot treats its next message as a brand-new lead
    (customer_admin.delete_number). With forget=1, its Zoho Lead/Contact too,
    as Forget on the Customers page: otherwise the bot finds that record by
    phone and greets them by name again."""
    from app.services import crm_sync
    from app.services import customers as customer_service

    form = await request.form()
    q = str(form.get("q") or "")
    back = _url(request, tab="customers", q=q)
    number = orders.digits(str(form.get("number") or ""))
    if not number:
        return redirect(back, flash=("error", "No number was given."))
    forget = str(form.get("forget") or "") == "1"
    found = next((p for p in await reports.customers(session, q=number)
                  if p["number"] == number), None)
    who = f"{found['name']} (+{number})" if found and found["name"] else f"+{number}"
    try:
        await customer_admin.can_delete(session, number)
    except ValueError as exc:
        return redirect(back, flash=("error", f"Not deleted: {exc}"))
    zoho_records = 0
    if forget:
        if not customer_admin.zoho_connected():
            return redirect(back, flash=("error", "Connect Zoho in Settings first, or use Delete."))
        customer = await customer_service.get_customer(session, number)
        if customer is not None:
            try:
                zoho_records = await customer_admin.forget_in_zoho(customer)
            except crm_sync.ZOHO_ERRORS as exc:
                log.error("admin_party_forget_failed", number_tail=number[-4:], error=str(exc))
                return redirect(back, flash=(
                    "error", f"Zoho could not be updated, so nothing was deleted for {who}. "
                             "Try again in a minute."))
    removed = await customer_admin.delete_number(session, number)
    log.info("admin_party_customer_deleted", number_tail=number[-4:], forget=forget,
             by=current_user.email)
    parts = [f"{removed['party_orders']} party order{'' if removed['party_orders'] == 1 else 's'}"]
    if removed["customer"]:
        parts.append(f"{removed['orders']} food order{'' if removed['orders'] == 1 else 's'}")
        parts.append("their chat")
    said = f"Deleted {who}: {', '.join(parts)}."
    if forget:
        said += (f" Also {zoho_records} Lead/Contact record{'' if zoho_records == 1 else 's'}"
                 " in Zoho (in Zoho's Recycle Bin for 60 days).")
    else:
        said += " Zoho was not changed."
    said += " Their next message is treated as a brand-new lead."
    return redirect(_url(request, tab="customers"), flash=("success", said))

# --- Track rider ------------------------------------------------------------------------------
async def _tracking_context(request: Request, session: AsyncSession, order: PartyOrder, cfg,
                            *, force: bool = False) -> dict:
    """The rider live (app/party/tracking.py): the partner is asked now (unless
    it was a moment ago), then by the page every 30 seconds."""
    from app.db.models import Outlet

    note = await party_tracking.refresh(session, order, cfg, force=force)
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    action = "sfx_cancel" if party_tracking.partner(order) == "shadowfax" else "rider_cancel"
    return {"order": order, "note": note, "t": party_tracking.view(order, outlet, cfg),
            "cancel_url": request.url_for("admin_party_action", number=order.number, action=action),
            "rebook_hint": "Book a rider again from the party order's page."}


@router.get("/order/{number}/tracking", name="admin_party_tracking")
async def track_rider(number: str, request: Request, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    order = await orders.by_number(session, number)
    if order is None:
        return redirect(_url(request), flash=("error", f"No party order {number}."))
    cfg = await config.load(session, fresh=True)
    context = await _tracking_context(request, session, order, cfg)
    return render(request, "admin/party_tracking.html", {
        **context, **side_nav(request, "orders"),
        "current_user": current_user, "back": _url(request, order=order.number)})


@router.get("/order/{number}/tracking/live", name="admin_party_tracking_live")
async def track_rider_live(number: str, request: Request, now: int = 0,
                           session: AsyncSession = Depends(get_session),
                           current_user: AdminUser = Depends(require_admin)):
    """The live part of Track rider, for the page to swap in (?now=1: Refresh now)."""
    order = await orders.by_number(session, number)
    if order is None:
        raise HTTPException(status_code=404, detail="No such party order")
    cfg = await config.load(session)
    return render(request, "admin/_rider_live.html",
                  await _tracking_context(request, session, order, cfg, force=bool(now)))


@router.get("/order/{number}/prep", name="admin_party_prep")
async def prep_sheet(number: str, request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """One order's kitchen prep sheet, a page of its own to print: the event,
    the kitchen, where it goes, the dishes by meal with size and quantity,
    and what they asked for besides. No prices, no PPP, no phone number."""
    order = await orders.by_number(session, number)
    if order is None:
        return redirect(_url(request), flash=("error", f"No party order {number}."))
    cfg = await config.load(session)
    return render(request, "admin/party_prep.html", {
        "current_user": current_user, "sheet": reports.prep_sheet(order),
        "printed": datetime.now(cfg.tz).strftime("%d %b %Y, %I:%M %p"),
        "back": _url(request, order=order.number)})


# --- one order's actions --------------------------------------------------------------------
@router.post("/order/{number}/{action}", name="admin_party_action")
async def order_action(number: str, action: str, request: Request,
                       session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    # Locked: a double click, or two people on the same order, must not book
    # two riders or send the same update twice.
    order = await orders.by_number(session, number, lock=True)
    if order is None:
        return redirect(_url(request), flash=("error", f"No party order {number}."))
    cfg = await config.load(session, fresh=True)
    form = await request.form()
    who = current_user.name or current_user.email
    back = _url(request, order=order.number)
    try:
        message = await _act(session, order, cfg, action, form, who)
    except (PartyConfigError, PaymentError, ValueError) as exc:
        return redirect(back, flash=("error", str(exc)))
    log.info("party_admin_action", number=order.number, action=action, by=current_user.email)
    return redirect(back, flash=("success", message))


async def _act(session, order: PartyOrder, cfg, action: str, form, who: str) -> str:
    if action == "note":
        note = str(form.get("note") or "").strip()
        if not note:
            raise ValueError("Write the note first.")
        await orders.event(session, order, "note", f"{who}: {note}")
        return "Note added."

    if action == "assign":
        order.executive_name = str(form.get("name") or "").strip()[:120] or who
        order.with_team = True
        # The journey stage changes only on the bulk path: someone who asked
        # for help early keeps planning on the page afterwards.
        if order.stage == c.BULK_REVIEW:
            await orders.move(session, order, c.EXECUTIVE, f"taken by {order.executive_name}")
        await orders.event(session, order, "team", f"Assigned to {order.executive_name}")
        return f"Assigned to {order.executive_name}. The bot stays silent in this chat."

    if action == "handback":
        order.with_team = False
        await orders.resolve(session, order, "handed back to the bot", by=who)
        await orders.event(session, order, "team", f"Handed back to the bot by {who}")
        return "Handed back: the bot answers this chat again."

    if action == "resolve":
        await orders.resolve(session, order, str(form.get("outcome") or "done").strip()[:120],
                             by=who)
        return "Task closed."

    if action == "details":
        return await editing.details(session, order, cfg, form, who)

    if action == "reopen":
        return await editing.reopen(session, order, who)

    if action == "dishes":
        return await editing.dishes(session, order, cfg, form, who)

    if order.closed_at is not None and action not in ("paid",):
        raise ValueError("This party order is closed.")

    if action == "link":
        # A quoted or reviewed order stays at its step: the customer's next
        # message still gets Pay Now (or "with our team"), not the page again.
        done = "The party page's link was sent again."
        if sending.in_window(order):
            sent = await sending.page_link(session, order, cfg, "link_again")
        else:
            # WhatsApp's 24 hours are over: only the stage's reminder template
            # reaches them, as the follow-ups themselves do.
            rule = (c.NUDGE_STAGES.get(order.stage) or ("details",))[0]
            name = cfg.template_for(rule, 1)
            if not name:
                raise ValueError("WhatsApp's 24 hours are over for this customer and no "
                                 "reminder template is chosen for this stage (Nudges tab), "
                                 "so the link was NOT sent. " + NOT_TOLD)
            sent = await sending.template(
                session, order, name,
                sending.template_values(order, pay=rule in ("quote", "payment")),
                what="link_again")
            done = (f"WhatsApp's 24 hours are over, so the reminder template {name} was sent "
                    "instead of the bot's own message. They get the link when they reply.")
        if order.step not in (c.PAY, c.REVIEW):
            order.step = c.ON_PAGE
        await orders.move(session, order, c.LINK_SENT, forward_only=True)
        return (done if sent else
                "WhatsApp did not accept the message, so the link was NOT sent. " + NOT_TOLD)

    if action == "quote":
        if order.is_paid:
            raise ValueError("This order is already paid.")
        food = _decimal(form.get("food"))
        if food <= 0:
            raise ValueError("Enter the food amount of the quote.")
        bill = rules.quoted(food, _decimal(form.get("delivery")), _decimal(form.get("discount")))
        # Checked before anything is saved: a refused quote changes nothing.
        if not payments.can_pay(order, cfg):
            raise ValueError("Razorpay is not set up, so Pay Now cannot be sent. Add the "
                             "Razorpay keys, or take the payment yourself and mark it paid.")
        rules.apply(order, bill)
        # A discount kept on a customer's coupon is a use of that code.
        promotion = (await coupons.find(session, order)
                     if order.promo_code and bill.discount > 0 else None)
        order.promotion_id = None
        order.promo_title = promotion.title if promotion else None
        if promotion is None:
            order.promo_code = None
        order.order_type = order.order_type or rules.BULK
        order.submitted_at = order.submitted_at or orders.now()
        order.quoted_at, order.quoted_by = orders.now(), who
        order.quote_note = str(form.get("note") or "").strip()[:600] or None
        order.executive_name = order.executive_name or who
        # The customer has the quote: the bot answers them again (Pay Now, help).
        order.with_team = False
        await orders.resolve(session, order, f"quote sent: {order.currency} {bill.total}", by=who)
        sent = await payments.request(session, order, cfg, quote=True)
        return (f"Quote of {rules.show(bill.total)} sent with Pay Now." if sent else
                f"Quote of {rules.show(bill.total)} saved, but WhatsApp did not accept the "
                "message. Share the pay link below with the customer.")

    if action == "pay_link":
        if order.is_paid:
            raise ValueError("This order is already paid.")
        if order.total <= 0:
            raise ValueError("There is no total yet: send a quote first.")
        if not payments.can_pay(order, cfg):
            raise ValueError("Razorpay is not set up, so Pay Now cannot be sent.")
        # An order under review, approved at this total: the bot answers again.
        order.with_team = False
        order.submitted_at = order.submitted_at or orders.now()
        await orders.resolve(session, order, "Pay Now sent", by=who)
        if order.promo_code and order.discount > 0 and not order.promo_title:
            # Approved at the customer's own total: their coupon's discount is
            # in it, so it is a use of that code (as it is on a quote).
            promotion = await coupons.find(session, order)
            if promotion is not None:
                order.promo_title = promotion.title
        sent = await payments.request(session, order, cfg, quote=order.quoted_at is not None)
        return (f"Pay Now for {rules.show(order.total)} was sent." if sent else
                "WhatsApp did not accept the message. Share the pay link below with the customer.")

    if action == "paid":
        if form.get("sure") != "1":
            raise ValueError("Tick the box to confirm the payment was received.")
        if order.total <= 0:
            raise ValueError("There is no total yet: send a quote first.")
        report: dict = {}
        if not await payments.mark_paid(session, order, cfg, by=who, report=report):
            raise ValueError("This order is already paid.")
        if report.get("told"):
            return "Marked as paid. The customer has the confirmation."
        return "Marked as paid, but the customer was NOT sent the confirmation. " + NOT_TOLD

    if action == "sfx_ready":
        return await party_shadowfax.book(session, order, by=who)
    if action == "sfx_check":
        return await party_shadowfax.check(session, order)
    if action == "sfx_cancel":
        return await party_shadowfax.cancel(session, order, by=who)

    if action == "fulfil":
        status = str(form.get("status") or "")
        if status not in c.FULFILMENT:
            raise ValueError("Choose the update to send.")
        if not order.is_paid:
            raise ValueError("Only a confirmed (paid) order has kitchen and delivery updates.")
        steps = list(c.FULFILMENT)
        if order.fulfilment == status:
            raise ValueError(f"{c.FULFILMENT[status]} was already sent for this order.")
        if order.fulfilment in ("dispatched", "delivered") \
                and steps.index(status) < steps.index(order.fulfilment):
            # A mis-click must not tell the customer "being prepared" after delivery.
            raise ValueError(f"This order is already {c.FULFILMENT[order.fulfilment].lower()}: "
                             f"{c.FULFILMENT[status]} cannot be sent now.")
        if await flow.fulfilment(session, order, cfg, status, by=who):
            return f"{c.FULFILMENT[status]}: the customer was told."
        return (f"{c.FULFILMENT[status]}: saved, but the customer was NOT told. " + NOT_TOLD)

    if action == "rider_book":
        # Real: Shiprocket sends a rider and charges its wallet. The page asks first.
        if form.get("sure") != "1":
            raise ValueError("Tick the box to confirm: this books a real Shiprocket rider.")
        try:
            weight = float(str(form.get("weight") or cfg.delivery_weight_kg).strip())
        except ValueError:
            raise ValueError("Enter the packed weight in kg, such as 8.5.") from None
        result = await delivery.book(session, order, cfg, weight=weight, by=who)
        if not result.ok:
            raise ValueError(result.message)
        return result.message

    if action == "rider_check":
        result = await delivery.check(session, order, cfg)
        if not result.ok:
            raise ValueError(result.message)
        return result.message

    if action == "rider_cancel":
        result = await delivery.cancel(session, order, by=who)
        if not result.ok:
            raise ValueError(result.message)
        return result.message

    if action == "close":
        if order.is_paid:
            raise ValueError("A paid order cannot be closed here.")
        reason = str(form.get("reason") or "").strip()[:100] or "closed by the team"
        await payments._cancel_link(order)
        if form.get("tell") == "1":
            await sending.text(session, order, c.say(cfg, "closed", number=order.number),
                               what="closed")
        await orders.close(session, order, reason, by=who)
        return "Closed."

    raise ValueError("Unknown action.")


# --- the CRM fields ---------------------------------------------------------------------------
CSV_COLUMNS = ("Party Order ID", "Customer name", "WhatsApp number", "Email", "Event type",
               "Event date", "Guest count", "Serving time", "Meal sessions", "Veg / Non-veg",
               "Cuisines", "Delivery address", "PIN code",
               "Serviceable", "Items (quantity x name @ unit price)", "Cart value",
               "Order type", "Customisation", "Custom menu", "Special instructions",
               "Journey stage tag",
               "Response tag", "Retargeting tag", "Executive", "Intervention reason",
               "Next follow-up", "Follow-ups sent", "Payment status", "Coupon", "Discount",
               "Total", "Amount paid",
               "Fulfilment", "Feedback", "Review", "Saved for reorder", "Marketing opt-out", "Created",
               "Last activity")


@router.get("/export.csv", name="admin_party_export")
async def export(view: str = "all",
                 day_from: str = Query("", alias="from"), day_to: str = Query("", alias="to"),
                 by: str = "", q: str = "", kitchen: str = "",
                 session: AsyncSession = Depends(get_session),
                 current_user: AdminUser = Depends(require_admin)):
    """The rows the list shows: its view, dates, search and kitchen. With no
    `view` at all (a bare link) it is everything."""
    cfg = await config.load(session)
    rows = (await session.execute(
        select(PartyOrder).where(*_filter(view), *_search(q), *_kitchen_filter(kitchen),
                                 *_between(*event_days(day_from, day_to), date_by(by), cfg.tz))
        .order_by(PartyOrder.created_at.desc())
        .limit(5000))).scalars().all()
    out = io.StringIO()
    writer = csv_safe.writer(out)
    # The PPP of the cart (what the dishes cost Shero) for admins only, last.
    see_ppp = current_user.is_admin
    writer.writerow(CSV_COLUMNS + (("PPP total",) if see_ppp else ()))
    for o in rows:
        ppp = rules.ppp_total(o) if see_ppp else None
        writer.writerow([
            o.number, o.customer_name or "", f"+{o.whatsapp_number}", o.email or "",
            o.event_type or "", o.event_date.isoformat() if o.event_date else "",
            o.guest_count or "", o.serving_time or "",
            "; ".join(meal_sessions.line(x) for x in (o.meal_sessions or [])
                      if isinstance(x, dict)),
            party_menu.FOOD_SHORT.get(o.food_preference or "", ""),
            ", ".join(o.cuisines or []), o.address or "", o.postal_code or "",
            {True: "yes", False: "no"}.get(o.serviceable, ""),
            "; ".join(f"{l['quantity']} x {l['name']} @ {l['unit_price']}"
                      for l in rules.lines(o)),
            rules.subtotal(o), o.order_type or "", "yes" if o.customisation else "no",
            orders.custom_line(o), o.special_instructions or "", o.stage, o.response_tag or "", o.retarget_tag or "",
            o.executive_name or "", o.executive_reason or "", reports.next_follow_up(o, cfg),
            reports.reminders_sent(o),
            o.payment_status, o.promo_code or "", o.discount if o.discount else "",
            o.total, o.amount_paid if o.amount_paid is not None else "",
            o.fulfilment or "", o.feedback_rating or "", o.feedback_text or "",
            {True: "yes", False: "no"}.get(o.save_consent, ""), "yes" if o.opted_out else "no",
            _local(cfg, o.created_at), _local(cfg, o.last_activity_at)]
            + ([ppp if ppp is not None else ""] if see_ppp else []))
    return StreamingResponse(
        iter([out.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="party-orders.csv"'})
