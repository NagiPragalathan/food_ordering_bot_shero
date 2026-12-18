"""The snack shop page and its pay page (flow image, steps 6-12, and the
subscriber's own page).

    GET  /snacks/<token>               the page: browse, snack box, delivery,
                                       review plan; a subscriber's plan
    GET  /snacks/<token>/menu          categories and products with their packs
    POST /snacks/<token>/viewed        a category or product looked at (CRM)
    POST /snacks/<token>/box           the snack box, whole
    POST /snacks/<token>/schedule      plan, deliveries, weeks / day, slot, address
    POST /snacks/<token>/review        coupon, points, consent: the bill
    POST /snacks/<token>/confirm       Confirm Plan (or this cycle): Pay Now

    GET  /snacks/pay/<token>           the pay page Pay Now opens
    POST /snacks/pay/<token>/go        on to Razorpay's checkout
    POST /snacks/pay/<token>/test-paid a test payment (Test mode): nobody is charged
    GET  /snacks/pay/<token>/done      back from Razorpay

The token is the subscription's own random one. Every price is worked out
here from the menu; the browser only sends product ids, packs and quantities.
"""

from __future__ import annotations

import asyncio
import weakref
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import PaymentError
from app.core.logging import get_logger
from app.db.models import SnackCycle, SnackSubscription
from app.db.session import get_session
from app.snacks import config, cycles, loyalty, offers, payments, rules, sending, subs
from app.snacks import content as c
from app.snacks import menu as snack_menu
from app.snacks.config import SnacksConfig
from app.templating import templates

log = get_logger(__name__)
router = APIRouter(prefix="/snacks", tags=["snacks"], include_in_schema=False)

GONE = {"ok": False, "gone": True,
        "error": "This link is no longer valid. Send Sweet & Snacks on WhatsApp for a new one."}
ADDRESS_MIN, ADDRESS_MAX = 10, 400


def _root(request: Request) -> str:
    return request.scope.get("root_path", "")


def _contact() -> str:
    number = subs.digits(str(settings.whatsapp_business_number or ""))
    return f"https://wa.me/{number}" if len(number) >= 8 else ""


async def _load(session: AsyncSession, token: str) -> tuple[SnackSubscription | None,
                                                               SnacksConfig]:
    return await subs.by_token(session, token), await config.load(session)


_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _lock(token: str) -> asyncio.Lock:
    found = _locks.get(token)
    if found is None:
        found = asyncio.Lock()
        _locks[token] = found
    return found


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def signing_up(sub: SnackSubscription) -> bool:
    return sub.status == "lead"


def view_of(sub: SnackSubscription) -> str:
    if signing_up(sub):
        return "browse"
    return "plan"


def _dates(days) -> list[dict]:
    return [{"iso": d.isoformat(), "label": rules.day(d)} for d in days]


async def state(session: AsyncSession, sub: SnackSubscription, cfg: SnacksConfig) -> dict:
    """Everything the page draws, as it stands."""
    menu = await snack_menu.load(session)
    today = subs.today(cfg)
    cycle = await subs.open_cycle(session, sub)
    items, _ = rules.price_items(menu, (cycle.items if cycle and cycle.paid_at is None
                                        and sub.status != "lead" else sub.items) or [])
    deliveries = (sub.deliveries_per_cycle or cfg.deliveries_for(sub.plan)) \
        if sub.kind == c.SUBSCRIPTION else 1
    preview = cycles.cycle_days(sub, cfg, rules.first_day(cfg, today)) \
        if sub.kind == c.SUBSCRIPTION and sub.weeks else []
    if cycle is not None and sub.status != "lead":
        b = payments.bill_of(cycle)
        deliveries = max(1, len(cycle.dates or []))
    else:
        b = await _bill(session, sub, cfg, items, deliveries)
    points_on = (await loyalty.policy(session)).enabled
    listed = [o for o in await offers.load(session) if o.is_active and o.listed]
    shown_cycle = None
    if cycle is not None:
        shown_cycle = {
            "seq": cycle.seq, "status": cycle.status,
            "status_label": c.CYCLE_STATUSES.get(cycle.status, cycle.status),
            "starts": rules.long_day(cycle.starts_on), "ends": rules.long_day(cycle.ends_on),
            "cutoff": rules.long_day(cycle.cutoff_on), "editable": cycles.editable(cycle, today),
            "dates": [rules.day(d) for d in cycle.dates or []], "total": rules.show(cycle.total),
            "payable": cycle.status == "confirmed" and payments.link_open(cycle),
            "needs_confirm": cycle.status in ("draft", "review")}
    made = await subs.deliveries(session, sub)
    upcoming = [{"number": d.number, "date": rules.long_day(d.deliver_on),
                 "slot": d.time_slot or "", "status": d.status,
                 "status_label": c.DELIVERY_STATUSES.get(d.status, d.status),
                 "steps": [k for k in ("confirmed", "preparing", "out", "delivered")]}
                for d in made if d.deliver_on >= today or d.status != "delivered"][-8:]
    return {
        "number": sub.number, "first": subs.first(sub), "name": sub.customer_name or "",
        "kind": sub.kind or "", "plan": sub.plan or "", "plan_label": subs.plan_text(sub),
        "box_mode": c.BOX_MODES.get(sub.box_mode or "", ""), "status": sub.status,
        "status_label": c.STATUSES.get(sub.status, sub.status), "view": view_of(sub),
        "signing_up": signing_up(sub), "sample_menu": menu.sample,
        "categories": [{"slug": cat.slug, "name": cat.name,
                        "icon": snack_menu.ICONS.get(cat.slug, "🍬"),
                        "count": len(menu.on_menu(cat.slug))}
                       for cat in menu.categories if menu.on_menu(cat.slug)],
        # The kitchen's price (ppp) stays on the server.
        "items": [{**{k: v for k, v in i.items() if k != "ppp"},
                   "price": rules.show(rules.money(i["unit_price"]) * i["quantity"]),
                   "unit": rules.show(i["unit_price"])} for i in items],
        "bill": b.as_dict(),
        "schedule": {
            "plan": sub.plan or ("one" if sub.kind == c.ONE_TIME else ""),
            "plans": [{"id": "fortnightly", "label": c.PLANS["fortnightly"],
                       "note": f"{cfg.fortnightly_deliveries} deliveries a month"},
                      {"id": "monthly", "label": c.PLANS["monthly"],
                       "note": _monthly_note(cfg)},
                      {"id": "one", "label": "One-Time Order", "note": "A single delivery"}],
            "deliveries": deliveries, "fortnightly": cfg.fortnightly_deliveries,
            "monthly_options": cfg.monthly_deliveries, "weeks": sub.weeks or [],
            "weekday": c.WEEKDAYS[(cfg.delivery_weekday if sub.weekday is None
                                   else sub.weekday) % 7],
            "slots": cfg.time_slots, "time_slot": sub.time_slot or "",
            "address": sub.address or "", "pin": sub.postal_code or "",
            "place": subs.place(sub), "one_time_dates": _dates(rules.one_time_days(cfg, today)),
            "deliver_on": sub.deliver_on.isoformat() if sub.deliver_on else "",
            "preview": [rules.day(d) for d in preview],
            "review_days": cfg.review_days_before, "cutoff_days": cfg.cutoff_days_before},
        "cycle": shown_cycle, "deliveries": upcoming,
        "next_delivery": rules.long_day(sub.next_delivery_on),
        "next_review": rules.long_day(sub.next_review_on),
        "offers": [{"code": o.code, "title": o.title, "headline": offers.headline(o)}
                   for o in listed][:6],
        "promo_code": sub.promo_code or "",
        "points": {"enabled": points_on, "use": sub.use_points,
                   "balance": await loyalty.balance(session, sub.whatsapp_number)
                   if points_on else 0},
        "consent": {"text": cfg.consent_text, "given": sub.consent},
        "min_box": rules.show(cfg.min_box_value), "min_box_raw": str(cfg.min_box_value),
        "free_above": rules.show(cfg.free_delivery_above),
        "has_free_above": cfg.free_delivery_above > 0,
        "plan_percent": str(cfg.subscription_discount_percent.normalize()),
        "test": payments.is_test(sub, cfg),
    }


def _monthly_note(cfg: SnacksConfig) -> str:
    low, high = cfg.monthly_deliveries[0], cfg.monthly_deliveries[-1]
    return f"{low} deliveries a month" if low == high else f"{low}-{high} deliveries a month"


async def _bill(session: AsyncSession, sub: SnackSubscription, cfg: SnacksConfig,
                items: list[dict], deliveries: int) -> rules.Bill:
    """The bill a lead would pay now: a cycle priced but not kept."""
    probe = SnackCycle(subscription_id=sub.id, seq=0, items=items,
                       dates=["x"] * max(1, deliveries), currency=sub.currency)
    b = await cycles.price(session, sub, probe, cfg)
    return b


# --- the pay page (before /{token}: "pay" must not read as a token) ---------------------
def _pay_view(sub: SnackSubscription, cycle: SnackCycle | None, cfg: SnacksConfig) -> str:
    if cycle is None:
        return "not_ready"
    if cycle.paid_at is not None:
        return "paid"
    if cycle.status in ("skipped", "cancelled"):
        return "closed"
    if cycle.status != "confirmed" or cycle.payment_status != payments.LINK_SENT:
        return "not_ready"
    if not payments.link_open(cycle):
        return "expired"
    return "pay" if payments.can_pay(sub, cfg) else "unavailable"


async def _pay_cycle(session: AsyncSession, sub: SnackSubscription) -> SnackCycle | None:
    """The cycle the pay page is for: the open one, else the last one."""
    return await subs.open_cycle(session, sub) or await subs.last_cycle(session, sub)


def _pay_page(request: Request, sub, cycle, cfg, view: str, *, status: int = 200,
              message: str = "", orders: list[str] | None = None):
    context = {"view": view, "message": message, "contact": _contact(), "sub": sub,
               "cycle": cycle, "show": rules.show, "orders": orders or []}
    if sub is not None and cycle is not None:
        context.update(
            first=subs.first(sub), plan=subs.plan_text(sub), test=payments.is_test(sub, cfg),
            lines=[{**i, "total": rules.show(rules.money(i["unit_price"]) * i["quantity"])}
                   for i in cycle.items or []],
            bill=payments.bill_of(cycle).as_dict(), dates=[rules.day(d) for d in cycle.dates or []],
            total=rules.show(cycle.total),
            paid=rules.show(cycle.amount_paid if cycle.amount_paid is not None else cycle.total),
            page_url=f"{_root(request)}/snacks/{sub.token}",
            go_url=f"{_root(request)}/snacks/pay/{sub.token}/go",
            test_url=f"{_root(request)}/snacks/pay/{sub.token}/test-paid")
    return templates.TemplateResponse(request=request, name="order/snacks_pay.html",
                                      status_code=status, context=context)


@router.get("/pay/{token}", response_class=HTMLResponse, name="snacks_pay")
async def pay_page(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    sub, cfg = await _load(session, token)
    if sub is None:
        return _pay_page(request, None, None, None, "missing", status=404)
    cycle = await _pay_cycle(session, sub)
    view = _pay_view(sub, cycle, cfg)
    if view == "pay":
        await subs.event(session, sub, "page", "Opened the pay page")
    return _pay_page(request, sub, cycle, cfg, view,
                     orders=await _order_numbers(session, sub, cycle, view))


async def _order_numbers(session: AsyncSession, sub: SnackSubscription,
                         cycle: SnackCycle | None, view: str) -> list[str]:
    """A paid cycle's delivery numbers (SNS-O-...), as WhatsApp's Order Confirmed gives them."""
    if view != "paid" or cycle is None:
        return []
    return [d.number for d in await subs.deliveries(session, sub, cycle=cycle)]


@router.post("/pay/{token}/go")
async def pay_go(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    sub, cfg = await _load(session, token)
    if sub is None:
        return _pay_page(request, None, None, None, "missing", status=404)
    cycle = await _pay_cycle(session, sub)
    if _pay_view(sub, cycle, cfg) != "pay" or payments.is_test(sub, cfg):
        return RedirectResponse(f"{_root(request)}/snacks/pay/{token}", status_code=303)
    try:
        url = await payments.checkout_url(session, sub, cycle, cfg)
    except PaymentError as exc:
        log.error("snacks_pay_page_failed", number=sub.number, error=str(exc))
        return _pay_page(request, sub, cycle, cfg, "pay", status=502,
                         message="We couldn't open the secure checkout just now. Please try "
                                 "again in a minute, or message us on WhatsApp.")
    return RedirectResponse(url, status_code=303)


@router.post("/pay/{token}/test-paid", response_class=HTMLResponse)
async def pay_test(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    sub, cfg = await _load(session, token)
    if sub is None or not payments.is_test(sub, cfg):
        return _pay_page(request, sub, None, cfg, "missing", status=404)
    cycle = await _pay_cycle(session, sub)
    if _pay_view(sub, cycle, cfg) == "pay":
        await payments.mark_paid(session, sub, cycle, cfg, test=True)
    return RedirectResponse(f"{_root(request)}/snacks/pay/{token}", status_code=303)


@router.get("/pay/{token}/done", response_class=HTMLResponse)
async def pay_done(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    sub, cfg = await _load(session, token)
    if sub is None:
        return _pay_page(request, None, None, None, "missing", status=404)
    cycle = await _pay_cycle(session, sub)
    if cycle is not None and await payments.confirm_from_return(session, sub, cycle, cfg,
                                                                request.query_params):
        return _pay_page(request, sub, cycle, cfg, "paid",
                         orders=await _order_numbers(session, sub, cycle, "paid"))
    return _pay_page(request, sub, cycle, cfg, "pending")


# --- the snack shop page ---------------------------------------------------------------
@router.get("/{token}", response_class=HTMLResponse, name="snacks_page")
async def page(token: str, request: Request, go: str = "",
               session: AsyncSession = Depends(get_session)):
    sub, cfg = await _load(session, token)
    if sub is None:
        return templates.TemplateResponse(request=request, name="order/snacks.html",
                                          status_code=404,
                                          context={"state": None, "base": "",
                                                   "contact": _contact()})
    if signing_up(sub):
        await subs.move(session, sub, c.BROWSE, "opened the snack shop")
        subs.touch(sub)
    await subs.event(session, sub, "page", f"Opened the snack shop{f' ({go})' if go else ''}")
    found = await state(session, sub, cfg)
    found["go"] = go[:30]
    return templates.TemplateResponse(
        request=request, name="order/snacks.html",
        context={"state": found, "base": f"{_root(request)}/snacks/{token}",
                 "pay_url": f"{_root(request)}/snacks/pay/{token}", "contact": _contact()})


@router.get("/{token}/menu")
async def menu_json(token: str, session: AsyncSession = Depends(get_session)) -> dict:
    sub, _ = await _load(session, token)
    if sub is None:
        return GONE
    menu = await snack_menu.load(session)
    return {"ok": True,
            "categories": [{"slug": cat.slug, "name": cat.name,
                            "icon": snack_menu.ICONS.get(cat.slug, "🍬")}
                           for cat in menu.categories],
            "products": [{"id": p.id, "name": p.name, "description": p.description,
                          "category": p.category, "picture": p.picture, "veg": p.veg,
                          "packs": [{"id": k.id, "label": k.label, "price": rules.show(k.price),
                                     "price_raw": str(k.price)} for k in p.packs]}
                         for p in menu.on_menu()]}


@router.post("/{token}/viewed")
async def viewed(token: str, request: Request,
                 session: AsyncSession = Depends(get_session)) -> dict:
    sub, _ = await _load(session, token)
    if sub is None:
        return GONE
    body = await _body(request)
    menu = await snack_menu.load(session)
    category = str(body.get("category") or "")[:30]
    product = menu.product(str(body.get("product") or ""))
    await subs.note_interest(session, sub,
                             category=category if any(x.slug == category
                                                       for x in menu.categories) else None,
                             product=product.name if product else None)
    if signing_up(sub):
        await subs.move(session, sub, c.BROWSE, "browsing")
    return {"ok": True}


@router.post("/{token}/box")
async def save_box(token: str, request: Request,
                   session: AsyncSession = Depends(get_session)) -> dict:
    async with _lock(token):
        sub, cfg = await _load(session, token)
        if sub is None:
            return GONE
        if sub.status in ("cancelled", "closed", "completed"):
            return {"ok": False, "error": "This order is closed. Send Sweet & Snacks on "
                                          "WhatsApp to start a new one."}
        body = await _body(request)
        menu = await snack_menu.load(session)
        items, gone = rules.price_items(menu, body.get("items") or [])
        today = subs.today(cfg)
        cycle = await subs.open_cycle(session, sub)
        if sub.status in ("active", "paused"):
            if cycle is not None and not cycles.editable(cycle, today):
                return {"ok": False, "error": f"Changes for the deliveries from "
                                              f"{rules.day(cycle.starts_on)} closed on "
                                              f"{rules.day(cycle.cutoff_on)}."}
            sub.items = items
            if cycle is not None:
                await cycles.reopen(session, sub, cycle, "snack box")
                cycle.items = items
                await cycles.price(session, sub, cycle, cfg, menu=menu)
            await subs.event(session, sub, "change",
                             "Snack box changed: " + (", ".join(
                                 f"{i['name']} {i['pack_label']} × {i['quantity']}"
                                 for i in items) or "empty"))
        else:
            sub.items = items
            sub.box_total = rules.box_total(items)
            await cycles.reopen(session, sub, cycle, "snack box")
            if items:
                await subs.move(session, sub, c.CART, f"box {rules.show(sub.box_total)}")
        subs.touch(sub)
        found = await state(session, sub, cfg)
        if gone:
            found["notice"] = "No longer on the menu: " + ", ".join(gone)
        return {"ok": True, "state": found}


@router.post("/{token}/schedule")
async def save_schedule(token: str, request: Request,
                        session: AsyncSession = Depends(get_session)) -> dict:
    async with _lock(token):
        sub, cfg = await _load(session, token)
        if sub is None:
            return GONE
        body = await _body(request)
        problem = _apply_schedule(sub, cfg, body, subs.today(cfg))
        if problem:
            return {"ok": False, "error": problem}
        cycle = await subs.open_cycle(session, sub)
        today = subs.today(cfg)
        if cycle is not None and sub.status != "lead":
            if cycles.editable(cycle, today):
                await cycles.reopen(session, sub, cycle, "delivery schedule")
                cycles.redate(sub, cycle, cfg, today)
                await cycles.price(session, sub, cycle, cfg)
        else:
            await cycles.reopen(session, sub, cycle, "delivery schedule")
        await subs.event(session, sub, "change", "Delivery: " + _schedule_line(sub),
                         data={"weeks": sub.weeks, "slot": sub.time_slot,
                               "deliver_on": sub.deliver_on.isoformat() if sub.deliver_on
                               else None})
        if signing_up(sub):
            await subs.move(session, sub, c.DELIVERY, _schedule_line(sub))
        subs.touch(sub)
        return {"ok": True, "state": await state(session, sub, cfg)}


def _schedule_line(sub: SnackSubscription) -> str:
    if sub.kind == c.ONE_TIME:
        return f"{rules.day(sub.deliver_on)} · {sub.time_slot or ''}"
    return rules.schedule_text(sub.weeks, sub.weekday, sub.time_slot)


def _apply_schedule(sub: SnackSubscription, cfg: SnacksConfig, body: dict, today: date) -> str:
    """The delivery step's answers onto the subscription, or what is wrong."""
    plan = str(body.get("plan") or sub.plan or ("one" if sub.kind == c.ONE_TIME else ""))
    if signing_up(sub):
        if plan not in ("fortnightly", "monthly", "one"):
            return "Choose how often you'd like your snacks."
        if plan == "one":
            sub.kind, sub.plan, sub.deliveries_per_cycle = c.ONE_TIME, None, 1
        else:
            sub.kind, sub.plan = c.SUBSCRIPTION, plan
    slot = str(body.get("time_slot") or "")
    if slot not in cfg.time_slots:
        return "Choose a time slot."
    address = " ".join(str(body.get("address") or "").split())[:ADDRESS_MAX]
    if len(address) < ADDRESS_MIN:
        return "Type your full delivery address (house, street, area)."
    if sub.kind == c.ONE_TIME:
        try:
            day = date.fromisoformat(str(body.get("deliver_on") or "")[:10])
        except ValueError:
            return "Choose a delivery date."
        if day not in rules.one_time_days(cfg, today):
            return "Choose one of the delivery dates shown."
        sub.deliver_on = day
    else:
        if sub.plan == "fortnightly":
            count = cfg.fortnightly_deliveries
        else:
            try:
                count = int(body.get("deliveries") or sub.deliveries_per_cycle or 0)
            except (TypeError, ValueError):
                count = 0
            if count not in cfg.monthly_deliveries:
                return "Choose how many deliveries a month."
        try:
            weeks = sorted({int(w) for w in body.get("weeks") or []})
        except (TypeError, ValueError):
            weeks = []
        if len(weeks) != count or any(w < 1 or w > 4 for w in weeks):
            return f"Choose {count} week{'s' if count != 1 else ''} of the month."
        sub.deliveries_per_cycle, sub.weeks = count, weeks
        sub.weekday = cfg.delivery_weekday if sub.weekday is None else sub.weekday
    sub.time_slot = slot
    sub.address = address
    return ""


@router.post("/{token}/review")
async def review(token: str, request: Request,
                 session: AsyncSession = Depends(get_session)) -> dict:
    async with _lock(token):
        sub, cfg = await _load(session, token)
        if sub is None:
            return GONE
        body = await _body(request)
        notice = ""
        if "promo_code" in body:
            code = str(body.get("promo_code") or "").strip()
            if not code:
                sub.promo_code = None
            else:
                found = await offers.find(session, code)
                if found is None:
                    return {"ok": False, "error": "That code isn't valid."}
                b = await _bill(session, sub, cfg, sub.items or [],
                                sub.deliveries_per_cycle or 1)
                problem = await offers.check(session, found, sub, b.subtotal - b.plan_discount)
                if problem:
                    return {"ok": False, "error": problem}
                sub.promo_code = found.code
                notice = f"{found.code} applied: {offers.headline(found)}"
        if "use_points" in body:
            sub.use_points = bool(body.get("use_points"))
        if "consent" in body and bool(body.get("consent")) != sub.consent:
            sub.consent = bool(body.get("consent"))
            sub.consent_at = subs.now() if sub.consent else None
            await subs.event(session, sub, "change",
                             "Consent to offers: " + ("yes" if sub.consent else "no"))
        cycle = await subs.open_cycle(session, sub)
        if ("promo_code" in body or "use_points" in body) and cycle is not None \
                and cycles.editable(cycle, subs.today(cfg)):
            await cycles.reopen(session, sub, cycle, "coupon or points")
        if cycle is not None and cycle.paid_at is None and cycle.status in ("draft", "review"):
            await cycles.price(session, sub, cycle, cfg)
        found_state = await state(session, sub, cfg)
        if notice:
            found_state["notice"] = notice
        return {"ok": True, "state": found_state}


@router.post("/{token}/confirm")
async def confirm(token: str, request: Request,
                  session: AsyncSession = Depends(get_session)) -> dict:
    """Confirm Plan (signing up), or confirm this cycle (a subscriber): the
    cycle is priced, Pay Now goes to WhatsApp, and the page shows Pay."""
    async with _lock(token):
        sub, cfg = await _load(session, token)
        if sub is None:
            return GONE
        today = subs.today(cfg)
        if signing_up(sub):
            problem = _ready_problem(sub, cfg)
            if problem:
                return {"ok": False, "error": problem}
            cycle = await subs.open_cycle(session, sub)
            if cycle is None:
                cycle = await cycles.plan_cycle(session, sub, cfg,
                                                after=rules.first_day(cfg, today))
            else:
                cycle.items = list(sub.items)
                cycles.redate(sub, cycle, cfg, today)
                await cycles.price(session, sub, cycle, cfg)
        else:
            cycle = await subs.open_cycle(session, sub)
            if cycle is None or not cycles.editable(cycle, today):
                return {"ok": False, "error": "There is nothing to confirm right now."}
            await cycles.price(session, sub, cycle, cfg)
        problems = rules.bill(cfg, sub.kind, cycle.items, max(1, len(cycle.dates or []))).problems
        if problems:
            return {"ok": False, "error": problems[0]}
        if not payments.can_pay(sub, cfg):
            await subs.need_team(session, sub, "Online payment is not set up: take payment")
            await sending.alert_team(session, sub, cfg, "confirmed, but online payment is off")
            return {"ok": False, "error": "Online payment isn't available just now. Our team "
                                          "will message you on WhatsApp to complete it."}
        await subs.event(session, sub, "page",
                         f"Confirmed {'the plan' if signing_up(sub) else f'cycle {cycle.seq}'}: "
                         f"{rules.show(cycle.total)}")
        await payments.request(session, sub, cycle, cfg, key=payments.message_key(sub))
        return {"ok": True, "pay_url": f"{_root(request)}/snacks/pay/{token}",
                "state": await state(session, sub, cfg)}


def _ready_problem(sub: SnackSubscription, cfg: SnacksConfig) -> str:
    if not sub.items:
        return "Add at least one snack to your box."
    if not sub.kind:
        return "Choose how often you'd like your snacks."
    if not sub.time_slot or not sub.address:
        return "Choose your delivery days, time slot and address."
    if sub.kind == c.SUBSCRIPTION and len(sub.weeks or []) != (sub.deliveries_per_cycle or 0):
        return "Choose your delivery weeks."
    if sub.kind == c.ONE_TIME and not sub.deliver_on:
        return "Choose a delivery date."
    if sub.serviceable is False:
        return "We don't deliver to your PIN code yet. Message us on WhatsApp to change it."
    return ""
