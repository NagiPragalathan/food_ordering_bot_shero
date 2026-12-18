"""Sweet & Snacks' admin page: /admin/snacks, a dashboard of its own with its
own sidebar (`side_nav`), laid out like Party Orders' pages:

    Dashboard      the cards for the chosen days, the drop-off funnel (flow
                   image, G: how many leads reached each stage and stopped
                   there), who needs the team, the deliveries of the week
    Subscriptions  every lead and plan by view and search; one plan's page:
                   the customer, plan, box, schedule, cycles, deliveries and
                   the timeline, with the team's buttons (take / hand back,
                   pause, resume, cancel, send the shop or pay link, mark
                   paid, close); the CRM fields as a CSV
    Deliveries     each delivery by day: Being prepared, Out for delivery,
                   Delivered (each tells the customer on WhatsApp), Cancel
    Menu           categories and products with their pack sizes, prices and
                   PPP (admins only); a sample menu until one is saved
    Offers         Sweet & Snacks' own coupon codes
    Loyalty        its own points: the rules, who has points, adjustments
    Nudges         the cycle's messages: review reminder, cutoff, the one
                   payment reminder, sending hours, the templates after 24 h
    Kitchens       the shared kitchens and their snack deliveries
    Payouts        what each kitchen is owed for delivered boxes (admins only)
    Customers      everyone by WhatsApp number; name and email; Delete (the
                   bot forgets them: their next message is a new lead)
    Bot replies    everything the bot says, editable
    Settings       off / test / live, keywords, plans, prices, dates, the team
"""

from __future__ import annotations

import hashlib
import io
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.deps import redirect, render, require_admin, whatsapp_channel
from app.core import csv_safe
from app.core.logging import get_logger
from app.db.models import AdminUser, Outlet, SnackCycle, SnackDelivery, SnackSubscription
from app.db.session import get_session
from app.party import wa_templates
from app.party.loyalty import LoyaltyError
from app.party.offers import OfferError
from app.services import media
from app.snacks import config, loyalty, offers, ops, reports, rules, subs
from app.snacks import content as c
from app.snacks import menu as snack_menu
from app.snacks.config import MODES, SnacksConfigError

log = get_logger(__name__)
router = APIRouter(prefix="/snacks", tags=["admin"])

TABS = {"dashboard": "Dashboard", "subscriptions": "Subscriptions", "deliveries": "Deliveries",
        "menu": "Menu", "offers": "Offers", "loyalty": "Loyalty", "nudges": "Nudges",
        "kitchens": "Kitchens", "payouts": "Payouts", "customers": "Customers",
        "messages": "Bot replies", "settings": "Settings"}
ICONS = {
    "dashboard": "M3 12l9-9 9 9M5 10v10h14V10",
    "subscriptions": "M4 4h16v4H4zM4 10h16v10H4zM8 14h8",
    "deliveries": "M3 7h11v9H3zM14 10h4l3 3v3h-7M7 19a2 2 0 100-4 2 2 0 000 4zm10 0a2 2 0 100-4 "
                  "2 2 0 000 4z",
    "menu": "M4 6h16M4 12h16M4 18h10",
    "offers": "M20.6 13.4l-7.2 7.2a2 2 0 01-2.8 0L3 13V3h10l7.6 7.6a2 2 0 010 2.8zM7.5 7.5h.01",
    "loyalty": "M12 3l3 6 6 1-4 5 1 6-6-3-6 3 1-6-4-5 6-1z",
    "nudges": "M15 17h5l-1.4-1.4A2 2 0 0118 14.2V11a6 6 0 00-4-5.7V5a2 2 0 10-4 0v.3A6 6 0 006 "
              "11v3.2a2 2 0 01-.6 1.4L4 17h5m6 0v1a3 3 0 11-6 0v-1m6 0H9",
    "kitchens": "M3 21h18M5 21V10l7-5 7 5v11M9 21v-6h6v6",
    "payouts": "M3 6h18v12H3zM12 15a3 3 0 100-6 3 3 0 000 6zM6.5 9.5h.01M17.5 14.5h.01",
    "customers": "M16 19v-1a4 4 0 00-4-4H7a4 4 0 00-4 4v1M9.5 10a3.5 3.5 0 100-7 3.5 3.5 0 "
                 "000 7zM21 19v-1a4 4 0 00-3-3.9M15.5 3.1a3.5 3.5 0 010 6.8",
    "messages": "M21 12a8 8 0 01-11.6 7.1L3 21l1.9-6.4A8 8 0 1121 12zM9 12l2 2 4-4",
    "settings": "M10.3 4.3a2 2 0 013.4 0l.5.9a2 2 0 002 1l1 .1a2 2 0 011.7 2.9l-.5.9a2 2 0 000 "
                "2l.5.9a2 2 0 01-1.7 2.9l-1 .1a2 2 0 00-2 1l-.5.9a2 2 0 01-3.4 0l-.5-.9a2 2 0 "
                "00-2-1l-1-.1a2 2 0 01-1.7-2.9l.5-.9a2 2 0 000-2l-.5-.9A2 2 0 015.8 6.3l1-.1a2 "
                "2 0 002-1zM12 14a2 2 0 100-4 2 2 0 000 4z",
}
VIEWS = {"": "Signing up", "active": "Active", "paused": "Paused", "one_time": "One-time",
         "team": "Needs the team", "payment": "Waiting for payment", "cancelled": "Cancelled",
         "closed": "Closed", "all": "Everything"}
DELIVERY_VIEWS = {"": "Coming up", "today": "Today", "done": "Delivered", "all": "Everything"}
PAGE_SIZE = 50
MAX_PICTURE_BYTES = 4 * 1024 * 1024


def _url(request: Request, **query) -> str:
    params = urlencode({k: v for k, v in query.items() if v not in (None, "")})
    return f"{request.url_for('admin_snacks')}" + (f"?{params}" if params else "")


def side_nav(request: Request, active: str = "") -> dict:
    links = [(_url(request, tab="" if key == "dashboard" else key), label, ICONS[key],
              "yes" if key == active else "") for key, label in TABS.items()]
    return {"side_nav": links, "side_title": c.title(), "side_home": _url(request),
            "bot_off": False, "bot_restricted": False, "bot_keyword_mode": False}


def _days(first: str | None, last: str | None, today: date, default: int = 30
          ) -> tuple[date, date]:
    def parse(text):
        try:
            return date.fromisoformat((text or "").strip()[:10])
        except ValueError:
            return None
    a, b = parse(first), parse(last)
    b = b or today
    a = a or (b - timedelta(days=default - 1))
    return (a, b) if a <= b else (b, a)


def _filter(view: str) -> list:
    open_ = SnackSubscription.closed_at.is_(None)
    match view:
        case "active":
            return [SnackSubscription.status == "active"]
        case "paused":
            return [SnackSubscription.status == "paused"]
        case "one_time":
            return [SnackSubscription.kind == c.ONE_TIME, SnackSubscription.status != "lead"]
        case "team":
            return [open_, SnackSubscription.needs_team.is_(True)]
        case "payment":
            return [open_, SnackSubscription.stage == c.PAYMENT,
                    SnackSubscription.status == "lead"]
        case "cancelled":
            return [SnackSubscription.status == "cancelled"]
        case "closed":
            return [SnackSubscription.status.in_(("closed", "completed"))]
        case "all":
            return []
    if view in c.STAGES:
        return [SnackSubscription.status == "lead", open_, SnackSubscription.stage == view]
    return [SnackSubscription.status == "lead", open_]


async def _count(session: AsyncSession, *where) -> int:
    return int((await session.execute(
        select(func.count(SnackSubscription.id)).where(*where))).scalar() or 0)


def _local(cfg, when) -> str:
    when = subs.aware(when)
    return when.astimezone(cfg.tz).strftime("%d %b, %I:%M %p") if when else ""


@router.get("", name="admin_snacks")
async def snacks_page(request: Request, tab: str = "", sub: str = "", view: str = "",
                      q: str = "", first: str = Query("", alias="from"),
                      last: str = Query("", alias="to"), edit: str = "", cat: str = "",
                      page: int = 1, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    cfg = await config.load(session, fresh=True)
    tab = tab if tab in TABS else "dashboard"
    today = subs.today(cfg)
    context = {"cfg": cfg, "tab": tab, "tabs": TABS, "modes": MODES, "c": c, "rules": rules,
               "channel": whatsapp_channel(), "current_user": current_user,
               "is_admin": current_user.is_admin, "local": lambda w: _local(cfg, w),
               "url": lambda **k: _url(request, **k), "today": today,
               "snacks_name": c.title(), **side_nav(request, tab)}
    if sub:
        found = await subs.by_number(session, sub)
        if found is None:
            return redirect(_url(request, tab="subscriptions"),
                            flash=("error", f"{sub} was not found."))
        context.update(await _one(session, found, cfg), tab="subscriptions",
                       **side_nav(request, "subscriptions"))
        return render(request, "admin/snacks.html", context)

    if tab == "dashboard":
        a, b = _days(first, last, today)
        context.update(days=(a, b), cards=await reports.cards(session, a, b, cfg.tz),
                       funnel=await reports.funnel(session, a, b, cfg.tz),
                       upcoming=await reports.upcoming(session, cfg.tz),
                       team=(await session.execute(
                           select(SnackSubscription).where(
                               SnackSubscription.needs_team.is_(True),
                               SnackSubscription.closed_at.is_(None))
                           .order_by(SnackSubscription.team_since).limit(20))).scalars().all())
    elif tab == "subscriptions":
        where = _filter(view)
        if q:
            like = f"%{q.strip()}%"
            where.append(or_(SnackSubscription.number.ilike(like.upper()),
                             SnackSubscription.customer_name.ilike(like),
                             SnackSubscription.whatsapp_number.ilike(like),
                             SnackSubscription.postal_code.ilike(like)))
        total = await _count(session, *where)
        page = max(1, page)
        rows = (await session.execute(
            select(SnackSubscription).where(*where)
            .order_by(SnackSubscription.needs_team.desc(),
                      SnackSubscription.last_activity_at.desc().nullslast())
            .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))).scalars().all()
        counts = {}
        for key in VIEWS:
            counts[key] = await _count(session, *_filter(key))
        stage_counts = {key: await _count(session, *_filter(key)) for key in c.STAGES
                        if key != c.ACTIVE}
        context.update(rows=rows, view=view, views=VIEWS, counts=counts, q=q, total=total,
                       page=page, pages=max(1, -(-total // PAGE_SIZE)),
                       stage_counts=stage_counts)
    elif tab == "deliveries":
        context.update(await _deliveries(session, cfg, view, first, last, q, today))
    elif tab == "menu":
        menu = await snack_menu.load(session, fresh=True)
        product = menu.product(edit) if edit and edit != "new" else None
        context.update(menu=menu, cat=cat, editing=product, adding=edit == "new",
                       icons=snack_menu.ICONS)
    elif tab == "offers":
        found = await offers.load(session)
        context.update(offers=found, usage=await offers.usage(session), types=offers.TYPES,
                       offer_status={o.id: offers.status(o, today) for o in found},
                       headlines={o.id: offers.headline(o) for o in found},
                       editing=next((o for o in found if o.id == edit), None),
                       adding=edit == "new")
    elif tab == "loyalty":
        context.update(policy=await loyalty.policy(session),
                       balances=sorted((await loyalty.balances(session)).items(),
                                       key=lambda kv: -kv[1]["points"]),
                       ledger=await loyalty.entries(session, limit=100))
    elif tab == "nudges":
        context.update(update_slots=config.UPDATE_SLOTS,
                       review_choices=wa_templates.choices("details"),
                       payment_choices=wa_templates.choices("payment"),
                       update_choices={k: wa_templates.choices(v)
                                       for k, v in config.UPDATE_SLOTS.items()},
                       sent=await _recent_sends(session),
                       consented=await _count(session, SnackSubscription.consent.is_(True),
                                              SnackSubscription.opted_out.is_(False)))
    elif tab == "kitchens":
        context.update(kitchens=await reports.kitchens(session, cfg.tz))
    elif tab == "payouts":
        if not current_user.is_admin:
            raise HTTPException(status_code=403, detail="Admins only")
        a, b = _days(first, last, today)
        context.update(days=(a, b), payouts=await reports.payouts(session, a, b))
    elif tab == "customers":
        people = await reports.customers(session, q=q)
        balances = await loyalty.balances(session)
        context.update(people=people, q=q, balances=balances)
    elif tab == "messages":
        context.update(texts=[(key, label, default, (cfg.texts or {}).get(key, ""))
                              for key, (label, default) in c.TEXTS.items()])
    return render(request, "admin/snacks.html", context)


async def _one(session: AsyncSession, sub: SnackSubscription, cfg) -> dict:
    cycles_ = await subs.cycles(session, sub)
    made = await subs.deliveries(session, sub)
    return {"one": sub, "one_cycles": list(reversed(cycles_)), "one_deliveries": made,
            "one_timeline": await subs.timeline(session, sub),
            "open_cycle": await subs.open_cycle(session, sub),
            "points": await loyalty.balance(session, sub.whatsapp_number),
            "shop_url": f"/snacks/{sub.token}"}


async def _deliveries(session: AsyncSession, cfg, view: str, first: str, last: str, q: str,
                      today: date) -> dict:
    query = select(SnackDelivery, SnackSubscription).join(
        SnackSubscription, SnackSubscription.id == SnackDelivery.subscription_id)
    if view == "today":
        query = query.where(SnackDelivery.deliver_on == today)
    elif view == "done":
        query = query.where(SnackDelivery.status == "delivered")
    elif view != "all":
        query = query.where(SnackDelivery.status.in_(("confirmed", "preparing", "out")))
    if first or last:
        a, b = _days(first, last, today, default=7)
        query = query.where(SnackDelivery.deliver_on >= a, SnackDelivery.deliver_on <= b)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(SnackDelivery.number.ilike(like.upper()),
                                SnackSubscription.customer_name.ilike(like),
                                SnackSubscription.whatsapp_number.ilike(like)))
    order = (SnackDelivery.deliver_on.desc() if view in ("done", "all")
             else SnackDelivery.deliver_on)
    rows = (await session.execute(query.order_by(order, SnackDelivery.seq).limit(300))).all()
    counts = {
        "": await _dcount(session, SnackDelivery.status.in_(("confirmed", "preparing", "out"))),
        "today": await _dcount(session, SnackDelivery.deliver_on == today),
        "done": await _dcount(session, SnackDelivery.status == "delivered"),
        "all": await _dcount(session)}
    return {"deliveries": rows, "view": view, "views": DELIVERY_VIEWS, "dcounts": counts,
            "q": q, "first": first, "last": last}


async def _dcount(session: AsyncSession, *where) -> int:
    return int((await session.execute(
        select(func.count(SnackDelivery.id)).where(*where))).scalar() or 0)


async def _recent_sends(session: AsyncSession) -> list:
    from app.db.models import SnackEvent

    return list((await session.execute(
        select(SnackEvent, SnackSubscription)
        .join(SnackSubscription, SnackSubscription.id == SnackEvent.subscription_id)
        .where(SnackEvent.kind.in_(("sent", "send_failed", "not_sent")))
        .order_by(SnackEvent.at.desc()).limit(60))).all())


# --- settings, messages, nudges ----------------------------------------------------------
def _flag(form, name: str) -> bool:
    return str(form.get(name) or "") in ("1", "on", "true")


@router.post("/settings", name="admin_snacks_settings")
async def save_settings(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    cfg = await config.load(session, fresh=True)
    data = cfg.model_dump()
    for name in ("mode", "test_numbers", "keywords", "time_slots", "team_numbers", "timezone",
                 "consent_text"):
        if name in form:
            data[name] = str(form.get(name) or "")
    for name in ("fortnightly_deliveries", "delivery_weekday", "min_lead_days", "one_time_days",
                 "review_days_before", "cutoff_days_before", "payment_link_hours",
                 "send_from_hour", "send_until_hour"):
        if str(form.get(name) or "").strip():
            data[name] = str(form.get(name)).strip()
    if "monthly_deliveries" in form:
        data["monthly_deliveries"] = str(form.get("monthly_deliveries") or "")
    for name in ("min_box_value", "delivery_fee", "free_delivery_above",
                 "subscription_discount_percent"):
        if str(form.get(name) or "").strip():
            data[name] = str(form.get(name)).strip()
    if form.get("section") == "main":
        for name in ("test_payments", "payment_reminder", "auto_debit"):
            data[name] = _flag(form, name)
    back = _url(request, tab="settings")
    try:
        saved = await config.save(session, data, current_user.email)
    except SnacksConfigError as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    log.info("snacks_settings_saved", mode=saved.mode, by=current_user.email)
    return redirect(back, flash=("success", f"Saved. Sweet & Snacks is {MODES[saved.mode]}."))


@router.post("/messages", name="admin_snacks_messages")
async def save_messages(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    cfg = await config.load(session, fresh=True)
    texts = {}
    for key, (_, default) in c.TEXTS.items():
        value = str(form.get(f"text_{key}") or "").replace("\r\n", "\n").strip()
        if value and value != default:
            texts[key] = value
    try:
        await config.save(session, {**cfg.model_dump(), "texts": texts}, current_user.email)
    except SnacksConfigError as exc:
        return redirect(_url(request, tab="messages"), flash=("error", f"Not saved: {exc}"))
    return redirect(_url(request, tab="messages"), flash=("success", "Bot replies saved."))


@router.post("/nudges", name="admin_snacks_nudges")
async def save_nudges(request: Request, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    cfg = await config.load(session, fresh=True)
    data = cfg.model_dump()
    for name in ("review_days_before", "cutoff_days_before", "send_from_hour", "send_until_hour",
                 "payment_link_hours"):
        if str(form.get(name) or "").strip():
            data[name] = str(form.get(name)).strip()
    data["payment_reminder"] = _flag(form, "payment_reminder")
    data["review_template"] = str(form.get("review_template") or "")
    data["payment_template"] = str(form.get("payment_template") or "")
    data["update_templates"] = {k: str(form.get(f"update_{k}") or "")
                                for k in config.DEFAULT_UPDATE_TEMPLATES}
    back = _url(request, tab="nudges")
    try:
        await config.save(session, data, current_user.email)
    except SnacksConfigError as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    return redirect(back, flash=("success", "Cycle messages saved."))


# --- one subscription -----------------------------------------------------------------
@router.post("/sub/{number}/action", name="admin_snacks_action")
async def sub_action(number: str, request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    found = await subs.by_number(session, number)
    if found is None:
        return redirect(_url(request, tab="subscriptions"),
                        flash=("error", f"{number} was not found."))
    cfg = await config.load(session, fresh=True)
    back = _url(request, sub=found.number)
    action = str(form.get("action") or "")
    if action == "mark_paid" and not current_user.is_admin:
        return redirect(back, flash=("error", "Only an admin can mark a payment by hand."))
    try:
        said = await ops.act(session, found, cfg, action, by=current_user.email,
                             note=str(form.get("note") or "")[:300])
    except ops.OpsError as exc:
        return redirect(back, flash=("error", str(exc)))
    log.info("snacks_admin_action", number=found.number, action=action, by=current_user.email)
    return redirect(back, flash=("success", said))


@router.post("/delivery/{number}", name="admin_snacks_delivery")
async def delivery_status(number: str, request: Request,
                          session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    back = str(form.get("back") or "") or _url(request, tab="deliveries")
    if not back.startswith("/") or back.startswith("//"):
        back = _url(request, tab="deliveries")
    found = await ops.delivery_by_number(session, number)
    if found is None:
        return redirect(back, flash=("error", f"{number} was not found."))
    cfg = await config.load(session, fresh=True)
    status = str(form.get("status") or "")
    try:
        told = await ops.set_delivery(session, found, status, cfg, by=current_user.email)
    except ops.OpsError as exc:
        return redirect(back, flash=("error", str(exc)))
    label = c.DELIVERY_STATUSES.get(status, status)
    said = f"{found.number}: {label}." + (" The customer was told on WhatsApp." if told else "")
    return redirect(back, flash=("success", said))


# --- the menu -------------------------------------------------------------------------
@router.post("/menu/product", name="admin_snacks_product")
async def save_product(request: Request, session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    menu = await snack_menu.load(session, fresh=True)
    product_id = str(form.get("id") or "")
    old = menu.product(product_id) if product_id else None
    back = _url(request, tab="menu", edit=product_id or "new")
    try:
        packs = snack_menu.packs_from_form(form.getlist("pack_label"), form.getlist("pack_price"),
                                           form.getlist("pack_ppp"))
    except snack_menu.MenuError as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    if not current_user.is_admin and old is not None:
        # The PPP is for admins: an executive's save keeps the old ones.
        for pack in packs:
            kept = old.pack(pack.id)
            pack.ppp = kept.ppp if kept else Decimal(0)
    picture = old.picture if old else ""
    upload = form.get("picture_file")
    if upload is not None and getattr(upload, "filename", ""):
        data = await upload.read()
        if len(data) > MAX_PICTURE_BYTES:
            return redirect(back, flash=("error", "Not saved: the picture is over 4 MB."))
        stored = media.store_bytes(data, key=f"snacks-menu:{hashlib.sha1(data).hexdigest()}") \
            if data else None
        if data and not stored:
            return redirect(back, flash=("error", "Not saved: that file isn't a picture."))
        picture = stored or picture
    if _flag(form, "remove_picture"):
        picture = ""
    data = {"name": form.get("name"), "description": form.get("description") or "",
            "category": form.get("category") or "", "veg": _flag(form, "veg"),
            "on_menu": _flag(form, "on_menu"), "picture": picture,
            "packs": [p.model_dump() for p in packs]}
    if old is not None:
        data["id"] = old.id
    try:
        saved = await snack_menu.put_product(session, data, current_user.email)
    except snack_menu.MenuError as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    return redirect(_url(request, tab="menu", cat=saved.category),
                    flash=("success", f"{saved.name} saved."))


@router.post("/menu/product/{product_id}", name="admin_snacks_product_do")
async def product_do(product_id: str, request: Request,
                     session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    action = str(form.get("action") or "")
    back = _url(request, tab="menu", cat=str(form.get("cat") or ""))
    try:
        if action == "delete":
            gone = await snack_menu.remove_product(session, product_id, current_user.email)
            said = f"{gone.name} taken off the menu for good."
        elif action in ("show", "hide"):
            found = await snack_menu.set_on_menu(session, product_id, action == "show",
                                                 current_user.email)
            said = f"{found.name} is {'on' if found.on_menu else 'off'} the menu."
        else:
            return redirect(back, flash=("error", "Unknown action."))
    except snack_menu.MenuError as exc:
        return redirect(back, flash=("error", str(exc)))
    return redirect(back, flash=("success", said))


@router.post("/menu/categories", name="admin_snacks_categories")
async def save_categories(request: Request, session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    menu = await snack_menu.load(session, fresh=True)
    names = {cat.slug: str(form.get(f"cat_{cat.slug}") or "") for cat in menu.categories}
    try:
        await snack_menu.put_categories(session, names, str(form.get("new") or ""),
                                        current_user.email)
    except snack_menu.MenuError as exc:
        return redirect(_url(request, tab="menu"), flash=("error", str(exc)))
    return redirect(_url(request, tab="menu"), flash=("success", "Categories saved."))


# --- offers and loyalty ---------------------------------------------------------------
@router.post("/offers", name="admin_snacks_offer")
async def save_offer(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    offer_id = str(form.get("id") or "")
    action = str(form.get("action") or "save")
    back = _url(request, tab="offers")
    try:
        if action in ("pause", "resume"):
            found = await offers.set_active(session, offer_id, action == "resume",
                                            current_user.email)
            return redirect(back, flash=("success", f"{found.code} "
                                         f"{'resumed' if found.is_active else 'paused'}."))
        if action == "delete":
            found = await offers.delete(session, offer_id, current_user.email)
            return redirect(back, flash=("success", f"{found.code} deleted."))
        data = {k: (str(form.get(k)).strip() or None) if form.get(k) is not None else None
                for k in ("code", "title", "tag", "description", "discount_type",
                          "discount_value", "max_discount", "min_order", "usage_limit",
                          "per_customer_limit", "starts_on", "ends_on")}
        data = {k: v for k, v in data.items() if v is not None}
        data.update(first_order_only=_flag(form, "first_order_only"),
                    listed=_flag(form, "listed"), is_active=_flag(form, "is_active"))
        saved = await offers.save(session, data, current_user.email, offer_id)
    except OfferError as exc:
        return redirect(_url(request, tab="offers", edit=offer_id or "new"),
                        flash=("error", f"Not saved: {exc}"))
    return redirect(back, flash=("success", f"{saved.code} saved."))


@router.post("/loyalty", name="admin_snacks_loyalty")
async def save_loyalty(request: Request, session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    back = _url(request, tab="loyalty")
    try:
        if form.get("action") == "adjust":
            points = int(str(form.get("points") or "0").strip() or 0)
            now_has = await loyalty.adjust(session, str(form.get("number") or ""), points,
                                           str(form.get("note") or ""), current_user.email)
            return redirect(back, flash=("success", f"Done: they now have {now_has:,} points."))
        data = {k: str(form.get(k)).strip() for k in (
            "name", "points_per_currency", "minimum_earn_subtotal", "first_order_bonus",
            "point_value", "minimum_redeem_points", "maximum_redeem_percent",
            "maximum_redeem_amount") if str(form.get(k) or "").strip()}
        data["enabled"] = _flag(form, "enabled")
        await loyalty.save_policy(session, data, current_user.email)
    except (LoyaltyError, ValueError) as exc:
        return redirect(back, flash=("error", f"Not saved: {exc}"))
    return redirect(back, flash=("success", "Loyalty saved."))


# --- customers ------------------------------------------------------------------------
@router.post("/customers/edit", name="admin_snacks_customer")
async def edit_customer(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    number = subs.digits(str(form.get("number") or ""))
    name = " ".join(str(form.get("name") or "").split())[:120] or None
    email = str(form.get("email") or "").strip()[:255] or None
    changed = 0
    for found in await subs.plans_of(session, number):
        found.customer_name, found.email = name, email
        changed += 1
    back = _url(request, tab="customers", q=str(form.get("q") or ""))
    if not changed:
        return redirect(back, flash=("error", "No Sweet & Snacks customer with that number."))
    return redirect(back, flash=("success", "Saved."))


@router.post("/customers/delete", name="admin_snacks_customer_delete")
async def delete_customer(request: Request, session: AsyncSession = Depends(get_session),
                          current_user: AdminUser = Depends(require_admin)):
    """For testing: everything the bots remember about the number goes, so
    its next message is a brand-new lead. Sweet & Snacks' own data always
    goes (unless really paid for); the rest (party orders, the ordering
    bot's customer and chat) as the shared Delete does, when it may."""
    from app.services import customer_admin

    form = await request.form()
    back = _url(request, tab="customers")
    number = subs.digits(str(form.get("number") or ""))
    if not number:
        return redirect(back, flash=("error", "No number was given."))
    try:
        gone = await customer_admin.delete_snacks(session, number)
    except ValueError as exc:
        return redirect(back, flash=("error", f"Not deleted: {exc}"))
    extra = ""
    try:
        removed = await customer_admin.delete_number(session, number)
        parts = []
        if removed["party_orders"]:
            parts.append(f"{removed['party_orders']} party order"
                         f"{'' if removed['party_orders'] == 1 else 's'}")
        if removed["customer"]:
            parts.append("their chat and food orders")
        extra = (" Also " + ", ".join(parts) + ".") if parts else ""
    except ValueError as exc:
        extra = f" Kept: {exc}"
    log.info("snacks_customer_deleted", number_tail=number[-4:], by=current_user.email)
    return redirect(back, flash=("success",
                                 f"Deleted +{number}: {gone} Sweet & Snacks lead"
                                 f"{'' if gone == 1 else 's'}/plan{'' if gone == 1 else 's'}."
                                 f"{extra} Their next message is a brand-new lead."))


# --- CSVs ------------------------------------------------------------------------------
@router.get("/export.csv", name="admin_snacks_export")
async def export(request: Request, session: AsyncSession = Depends(get_session),
                 current_user: AdminUser = Depends(require_admin)):
    """The CRM fields of the flow image, one row per lead or plan."""
    rows = (await session.execute(
        select(SnackSubscription).order_by(SnackSubscription.created_at.desc()))).scalars().all()
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(["ID", "Created", "Name", "Phone", "Entry Source", "Order Type", "Stage",
                     "Status", "PIN code", "City", "State", "Address", "Plan",
                     "Deliveries per cycle", "Snack box preference", "Billing",
                     "Category interest", "Products viewed", "Cart items", "Cart value",
                     "Delivery weeks", "Time slot", "Total per cycle", "Next delivery",
                     "Next review", "Consent", "Needs team"])
    for s in rows:
        writer.writerow((
            s.number, s.created_at.date().isoformat() if s.created_at else "",
            s.customer_name or s.profile_name or "", s.whatsapp_number, s.entry_source or "",
            c.KINDS.get(s.kind or "", ""), c.stage_name(s.stage), c.STATUSES.get(s.status, s.status),
            s.postal_code or "", s.city or "", s.state or "", s.address or "",
            subs.plan_text(s), s.deliveries_per_cycle or "", c.BOX_MODES.get(s.box_mode or "", ""),
            c.BILLING.get(s.billing, s.billing),
            ", ".join((s.interests or {}).get("categories") or []),
            ", ".join((s.interests or {}).get("viewed") or []),
            "; ".join(f"{i['name']} {i.get('pack_label', '')} x {i['quantity']}"
                      for i in s.items or []),
            s.box_total, ", ".join(c.WEEK_NAMES.get(int(w), "") for w in s.weeks or []),
            s.time_slot or "", s.cycle_total, s.next_delivery_on or "", s.next_review_on or "",
            "yes" if s.consent else "no", "yes" if s.needs_team else "no"))
    return StreamingResponse(iter([out.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition":
                                      'attachment; filename="sweet-snacks.csv"'})


@router.get("/payouts.csv", name="admin_snacks_payouts_csv")
async def payouts_csv(request: Request, first: str = Query("", alias="from"),
                      last: str = Query("", alias="to"),
                      session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admins only")
    cfg = await config.load(session)
    a, b = _days(first, last, subs.today(cfg))
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(["Kitchen", "Order", "Delivered on", "Paid by customer", "Owed to kitchen"])
    for row in await reports.payouts(session, a, b):
        for d in row["deliveries"]:
            writer.writerow((row["name"], d.number, d.deliver_on.isoformat(), d.amount,
                             d.kitchen_amount))
    return StreamingResponse(iter([out.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition":
                                      f'attachment; filename="snacks-payouts-{a}-{b}.csv"'})
