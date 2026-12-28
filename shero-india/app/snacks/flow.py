"""The Sweet & Snacks conversation on WhatsApp: one message in, the answer
out. The steps are the client's flow image's:

  A. Signup
    1  Welcome          Start Subscription / One-Time Order / Talk to Support
    2  Name, PIN code   their name (asked when unknown), then the PIN code
    3  Location         "We deliver to Chennai, Tamil Nadu 600001. Is this your
                        correct location?"  Yes, Continue / Change PIN Code
    4  Duration         Every 15 Days / Monthly Plan / One-Time Order
    5  Snack box        Save a Snack Box / Choose Every Cycle / Saved Box
    6  Browse           the categories; a tap opens the snack shop there
    7-10                product, snack box, delivery schedule and the plan's
                        review are on the snack shop page (web.py)
    12 Payment          Pay securely (payments.py)
  B. 13 Subscription Confirmed: View My Subscription / Contact Support
  C. 14-18 the recurring cycle (cycles.py) and the delivery updates (admin)
  D. 19 Manage: Change Snack Box / Change Delivery Schedule / Pause /
        Cancel / View Details
  E. 20 One-time order: Browse Snacks / Festival Specials / Gift Boxes /
        Gifts & Bulk Orders / Back to Subscription
  F. 21 Gifts & bulk: Festival Gift Box / Bulk Order / Corporate Gifting /
        Talk to Support

"help" (or Talk to Support) hands the chat to the team at any point: the
bot then says nothing until handed back on the admin page.
"""

from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import SnackSubscription
from app.integrations.geo.geocoder import geocode_postal_code
from app.schemas.inbound import InboundEvent
from app.services import kitchen as kitchen_service
from app.services.conversation.validators import clean_name
from app.services.reply_triggers import normalise
from app.snacks import content as c
from app.snacks import cycles, payments, rules, sending, subs
from app.snacks import menu as snack_menu
from app.snacks.config import SnacksConfig
from app.snacks.subs import event, move, now, touch

log = get_logger(__name__)

PIN = re.compile(r"^\s*(\d{3})\s?(\d{3})\s*$")
ENTRIES = {c.B_SUBSCRIBE.id: "subscription", c.B_ONE_TIME.id: "one_time",
           c.B_SUPPORT.id: "support", "sns:gifts": "gift"}


async def handle(session: AsyncSession, ev: InboundEvent, cfg: SnacksConfig,
                 sub: SnackSubscription | None = None) -> str:
    """Answer one message. Returns what happened, for the log."""
    tap = ev.reply_id or ""
    said = normalise(ev.text or ev.reply_title or "")
    keyword = cfg.has_keyword(ev.reply_title or ev.text) and not tap.startswith(c.PREFIX)
    if sub is not None and sub.status in ("active", "paused"):
        # A subscriber who mentions snacks in a sentence is not starting over:
        # only the keyword by itself opens their menu.
        keyword = keyword and cfg.is_keyword(ev.reply_title or ev.text)

    if sub is None:
        sub = await subs.create(session, ev.whatsapp_number, profile_name=ev.contact_name,
                                entry=ENTRIES.get(tap, "keyword"))
    elif ev.contact_name and not sub.profile_name:
        sub.profile_name = " ".join(ev.contact_name.split())[:120]
    sub.last_inbound_at = now()
    touch(sub)
    clid = getattr(ev, "ctwa_clid", None)
    if clid and not sub.ctwa_clid:
        sub.ctwa_clid = str(clid)[:500]
    await event(session, sub, "said", ev.reply_title or ev.text or f"[{ev.kind}]",
                data={"tap": tap} if tap else None)

    if said in c.STOP_WORDS:
        sub.opted_out, sub.consent = True, False
        await event(session, sub, "change", "Said STOP: no offers or campaigns")
        await sending.text(session, sub, c.say(cfg, "stopped"), what="stopped")
        return "stopped"
    if tap == c.B_SUPPORT.id or said in c.SUPPORT_WORDS:
        return await to_team(session, sub, cfg, "Asked for support")
    if sub.with_team and not (keyword or tap):
        return "with_team"                      # a person has the chat
    if sub.with_team:
        sub.with_team = False                   # they started again themselves

    if keyword:
        if sub.status in ("active", "paused"):
            return await manage(session, sub, cfg)
        return await welcome(session, sub, cfg)
    if tap:
        return await _tap(session, sub, cfg, tap)
    return await _typed(session, sub, cfg, ev, said)


# --- A. signup ----------------------------------------------------------------------
async def welcome(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    sub.step = c.WELCOME
    await sending.buttons(session, sub, c.say(cfg, "welcome"),
                          [c.B_SUBSCRIBE, c.B_ONE_TIME, c.B_SUPPORT], what="welcome")
    return "welcome"


async def start(session, sub: SnackSubscription, cfg: SnacksConfig, kind: str) -> str:
    if sub.status in ("active", "paused") and kind == c.SUBSCRIPTION:
        return await manage(session, sub, cfg)
    if sub.status in ("active", "paused") and kind == c.ONE_TIME:
        # A subscriber's one-time order is an order of its own.
        sub = await subs.create(session, sub.whatsapp_number, profile_name=sub.profile_name,
                                entry="one_time")
    sub.kind = kind
    if not sub.entry_source or sub.entry_source == "keyword":
        sub.entry_source = kind
    await event(session, sub, "change", f"Order type: {c.KINDS[kind]}")
    if not sub.customer_name:
        sub.step = c.ASK_NAME
        await sending.text(session, sub, c.say(cfg, "ask_name"), what="ask_name")
        return "ask_name"
    if sub.postal_code and sub.serviceable:
        return await after_location(session, sub, cfg)
    return await ask_pin(session, sub, cfg)


async def ask_pin(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    sub.step = c.ASK_PIN
    await sending.text(session, sub, c.say(cfg, "ask_pin", first=subs.first(sub)), what="ask_pin")
    return "ask_pin"


async def got_pin(session, sub: SnackSubscription, cfg: SnacksConfig, pin: str) -> str:
    """3: where that PIN is, and whether a kitchen delivers there."""
    point = None
    try:
        point = await geocode_postal_code(pin)
    except Exception as exc:  # noqa: BLE001 - the kitchen's PIN list still answers
        log.warning("snacks_pin_lookup_failed", error=str(exc))
    check = await kitchen_service.check_service(session, point, postal_code=pin)
    sub.postal_code = pin
    sub.city = (point.city if point else None) or None
    sub.state = (point.state if point else None) or None
    if point and not sub.latitude:
        sub.latitude, sub.longitude = point.latitude, point.longitude
    sub.serviceable = bool(check.is_serviceable)
    kitchen = check.kitchen if check.is_serviceable else None
    sub.outlet_id = kitchen.id if kitchen else None
    sub.outlet_name = kitchen.name if kitchen else None
    if kitchen and not sub.city:
        sub.city, sub.state = kitchen.city, kitchen.state
    await event(session, sub, "change",
                f"PIN code {pin}: " + (f"{kitchen.name} delivers" if kitchen
                                       else "no kitchen delivers there"),
                data={"pin": pin, "city": sub.city, "state": sub.state})
    sub.step = c.LOCATION
    if not kitchen:
        await sending.buttons(session, sub, c.say(cfg, "not_served", first=subs.first(sub),
                                                  pin=pin), [c.B_LOC_CHANGE, c.B_SUPPORT],
                              what="not_served")
        return "not_served"
    await sending.buttons(session, sub, c.say(cfg, "location", place=subs.place(sub) or pin),
                          [c.B_LOC_YES, c.B_LOC_CHANGE], what="location")
    return "location"


async def after_location(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    await move(session, sub, c.DETAILS, "name and PIN code")
    if sub.kind == c.ONE_TIME:
        await move(session, sub, c.PLAN, "one-time order")
        return await one_time_menu(session, sub, cfg)
    return await duration(session, sub, cfg)


async def duration(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    sub.step = c.DURATION
    await sending.choose(session, sub, c.say(cfg, "duration", first=subs.first(sub)),
                         c.PLAN_ROWS, button="Choose Plan", section="Plans", what="duration")
    return "duration"


async def chose_plan(session, sub: SnackSubscription, cfg: SnacksConfig, plan: str) -> str:
    if plan == "one":
        sub.kind = c.ONE_TIME
        sub.plan, sub.deliveries_per_cycle = None, 1
        await event(session, sub, "change", "Plan: One-Time Order")
        await move(session, sub, c.PLAN, "one-time order")
        return await one_time_menu(session, sub, cfg)
    sub.kind = c.SUBSCRIPTION
    sub.plan = plan
    sub.deliveries_per_cycle = cfg.deliveries_for(plan)
    sub.weeks = rules.default_weeks(sub.deliveries_per_cycle)
    sub.weekday = cfg.delivery_weekday
    await event(session, sub, "change", f"Plan: {subs.plan_text(sub)}",
                data={"plan": plan, "deliveries": sub.deliveries_per_cycle})
    await move(session, sub, c.PLAN, c.PLANS[plan])
    sub.step = c.BOX_PREF
    await sending.choose(session, sub, c.say(cfg, "box_pref"), c.BOX_ROWS,
                         button="Choose", section="Snack box", what="box_pref")
    return "box_pref"


async def chose_box(session, sub: SnackSubscription, cfg: SnacksConfig, mode: str) -> str:
    sub.box_mode = mode
    await event(session, sub, "change", f"Snack box: {c.BOX_MODES[mode]}")
    return await browse(session, sub, cfg)


async def browse(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    """6: the categories as a list; a tap opens the shop there."""
    menu = await snack_menu.load(session)
    rows = [c.Button(f"{c.CATEGORY}{cat.slug}", cat.name[:24],
                     f"{len(menu.on_menu(cat.slug))} to choose from")
            for cat in menu.categories if menu.on_menu(cat.slug)][:9] + [c.B_ALL]
    sub.step = c.BROWSING
    await sending.choose(session, sub, c.say(cfg, "browse"), rows, button="Browse",
                         section="Categories", what="browse")
    return "browse"


async def open_shop(session, sub: SnackSubscription, cfg: SnacksConfig, view: str = "", *,
                    key: str = "shop_link") -> str:
    sub.step = c.ON_PAGE
    if view and view not in ("box", "schedule", "review", "all"):
        await subs.note_interest(session, sub, category=view)
    await move(session, sub, c.BROWSE, f"opened {view or 'the shop'}")
    if key == "shop_link" and sub.kind == "one_time":
        key = "shop_link_one"
    await sending.shop_link(session, sub, cfg, c.say(cfg, key, first=subs.first(sub)),
                            view=view, what=key)
    return "shop_link"


# --- E, F. one-time, gifts and bulk ------------------------------------------------------
async def one_time_menu(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    sub.step = c.ONE_TIME_MENU
    await sending.choose(session, sub, c.say(cfg, "one_time_menu", first=subs.first(sub)),
                         c.ONE_TIME_ROWS, button="Choose", section="One-time order",
                         what="one_time_menu")
    return "one_time_menu"


async def gifts(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    sub.step = c.GIFTS
    await sending.choose(session, sub, c.say(cfg, "gifts"), c.GIFT_ROWS, button="Choose",
                         section="Gifts & bulk", what="gifts")
    return "gifts"


async def bulk(session, sub: SnackSubscription, cfg: SnacksConfig, what: str) -> str:
    sub.step = c.BULK
    sub.interests = {**(sub.interests or {}), "request": what}
    await event(session, sub, "change", f"Asked for: {what}")
    await sending.text(session, sub, c.say(cfg, "bulk_ask"), what="bulk_ask")
    return "bulk_ask"


async def bulk_details(session, sub: SnackSubscription, cfg: SnacksConfig, text: str) -> str:
    what = (sub.interests or {}).get("request") or "Bulk order"
    sub.notes = ((sub.notes + "\n") if sub.notes else "") + f"{what}: {text}"[:1000]
    sub.step = c.IDLE
    await subs.need_team(session, sub, f"{what}: {text}"[:300])
    await sending.text(session, sub, c.say(cfg, "bulk_thanks", first=subs.first(sub)),
                       what="bulk_thanks")
    await sending.alert_team(session, sub, cfg, f"{what.upper()} request")
    return "bulk"


async def to_team(session, sub: SnackSubscription, cfg: SnacksConfig, why: str) -> str:
    sub.with_team = True
    await subs.need_team(session, sub, why)
    await sending.text(session, sub, c.say(cfg, "team", first=subs.first(sub)), what="team")
    await sending.handover(sub, f"Sweet & Snacks {sub.number}: {why}")
    await sending.alert_team(session, sub, cfg, why)
    return "team"


# --- D. manage --------------------------------------------------------------------------
async def manage(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    if sub.status not in ("active", "paused"):
        await sending.buttons(session, sub, c.say(cfg, "no_plan"),
                              [c.B_SUBSCRIBE, c.B_ONE_TIME, c.B_SUPPORT], what="no_plan")
        sub.step = c.WELCOME
        return "no_plan"
    rows = [r if r.id != "sns:m:pause" or sub.status == "active" else c.B_RESUME
            for r in c.MANAGE_ROWS]
    sub.step = c.MANAGE
    await sending.choose(session, sub, c.say(cfg, "manage", number=sub.number,
                                             status=c.STATUSES[sub.status]),
                         rows, button="Manage", section="Your subscription", what="manage")
    return "manage"


async def details(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    body = c.say(cfg, "details", number=sub.number, plan=subs.plan_text(sub),
                 status=c.STATUSES.get(sub.status, sub.status), box=rules.box_text(sub.items),
                 schedule=rules.schedule_text(sub.weeks, sub.weekday, sub.time_slot) or "-",
                 address=sub.address or subs.place(sub) or "-",
                 next_delivery=rules.long_day(sub.next_delivery_on) or "-",
                 next_review=rules.long_day(sub.next_review_on) or "-",
                 total=rules.show(sub.cycle_total))
    await sending.link(session, sub, body, url=sending.page_url(sub), label=c.VIEW_PLAN,
                       what="details")
    return "details"


async def change_link(session, sub: SnackSubscription, cfg: SnacksConfig, view: str) -> str:
    cycle = await subs.open_cycle(session, sub)
    today = subs.today(cfg)
    cutoff = cycle.cutoff_on if cycles.editable(cycle, today) else None
    what = "snack box" if view == "box" else "delivery schedule"
    body = c.say(cfg, "change_link", first=subs.first(sub), what=what,
                 cutoff=rules.long_day(cutoff) if cutoff else "before each review")
    sub.step = c.ON_PAGE
    await event(session, sub, "change", f"Change request: {what}")
    await sending.shop_link(session, sub, cfg, body, view=view, what="change_link",
                            label="Open My Subscription")
    return "change_link"


async def pause(session, sub: SnackSubscription, cfg: SnacksConfig, *, by: str) -> str:
    if sub.status != "active":
        return await manage(session, sub, cfg)
    sub.status = "paused"
    sub.paused_at = now()
    sub.next_review_on = None
    cancelled = await _drop_unpaid(session, sub, cfg)
    await event(session, sub, "change",
                f"Paused by {by}, effective from the next cycle"
                + (f"; unpaid cycle {cancelled} cancelled" if cancelled else ""),
                data={"status": "paused", "effective": subs.today(cfg).isoformat()})
    sub.step = c.ACTIVE_STEP
    return "paused"


async def resume(session, sub: SnackSubscription, cfg: SnacksConfig, *, by: str) -> str:
    """The plan is on again: its next cycle's review is due at once (or on
    its own day), with time to review before the first delivery."""
    if sub.status != "paused":
        return "not_paused"
    sub.status = "active"
    sub.paused_at = None
    today = subs.today(cfg)
    after = today + timedelta(days=cfg.review_days_before)
    last = await subs.last_cycle(session, sub)
    if last and last.paid_at and last.ends_on:
        after = max(after, last.ends_on + timedelta(days=1))
    days = cycles.cycle_days(sub, cfg, after)
    sub.next_review_on = max(today, rules.review_on(cfg, days[0])) if days else today
    await event(session, sub, "change", f"Resumed by {by}",
                data={"status": "active", "effective": today.isoformat()})
    return "resumed"


async def cancel(session, sub: SnackSubscription, cfg: SnacksConfig, *, by: str,
                 reason: str = "") -> str:
    if sub.status not in ("active", "paused", "lead"):
        return "not_active"
    was = sub.status
    sub.status = "cancelled"
    sub.cancelled_at = now()
    sub.cancel_reason = (reason or f"by {by}")[:200]
    sub.next_review_on = None
    cancelled = await _drop_unpaid(session, sub, cfg)
    sub.closed_at = now()
    sub.closed_reason = "Cancelled"
    sub.step = c.DONE
    await event(session, sub, "change",
                f"Cancelled by {by} (was {was})" + (f": {reason}" if reason else "")
                + (f"; unpaid cycle {cancelled} cancelled" if cancelled else ""),
                data={"status": "cancelled", "effective": subs.today(cfg).isoformat()})
    return "cancelled"


async def _drop_unpaid(session, sub: SnackSubscription, cfg: SnacksConfig) -> int | None:
    """An unpaid cycle is cancelled (its link closed); paid ones still come."""
    cycle = await subs.open_cycle(session, sub)
    if cycle is None:
        return None
    try:
        await payments._cancel_link(cycle)
    except Exception as exc:  # noqa: BLE001
        log.warning("snacks_link_not_closed", number=sub.number, error=str(exc))
    cycle.status = "cancelled"
    cycle.payment_status = payments.EXPIRED if cycle.payment_status == payments.LINK_SENT \
        else cycle.payment_status
    return cycle.seq


# --- C. this cycle -----------------------------------------------------------------------
async def review_cycle(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    """15: this cycle's box for review."""
    cycle = await subs.open_cycle(session, sub)
    if cycle is None or cycle.paid_at is not None:
        return await manage(session, sub, cfg)
    await cycles.price(session, sub, cycle, cfg)
    sub.step = c.REVIEW
    body = c.say(cfg, "cycle_review", summary=rules.summary(cycle.items, payments.bill_of(cycle),
                                                            kind=sub.kind),
                 total=rules.show(cycle.total))
    await sending.buttons(session, sub, body, [c.B_CONFIRM, c.B_EDIT_ITEMS, c.B_DATES],
                          what="cycle_review")
    return "cycle_review"


async def confirm_cycle(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    """16: the box is confirmed; how to pay."""
    cycle = await subs.open_cycle(session, sub)
    if cycle is None:
        return await manage(session, sub, cfg)
    if not cycle.items:
        return await change_link(session, sub, cfg, "box")
    await cycles.price(session, sub, cycle, cfg)
    await event(session, sub, "cycle", f"Cycle {cycle.seq} confirmed by the customer")
    if cfg.auto_debit:
        await payments.request(session, sub, cycle, cfg, send=False)
        await sending.buttons(session, sub, c.say(cfg, "cycle_payment",
                                                  total=rules.show(cycle.total)),
                              [c.B_PAY_NOW, c.B_AUTO], what="cycle_payment")
        return "cycle_payment"
    await payments.request(session, sub, cycle, cfg, key=payments.message_key(sub))
    return "payment"


async def pay_now(session, sub: SnackSubscription, cfg: SnacksConfig, *, auto: bool = False) -> str:
    cycle = await subs.open_cycle(session, sub)
    if cycle is None or cycle.status != "confirmed":
        return await manage(session, sub, cfg)
    if auto:
        sub.billing = "auto"
        await event(session, sub, "change", "Billing: asked for automatic payment")
        await sending.text(session, sub, c.say(cfg, "auto_not_ready"), what="auto_not_ready")
    body = c.say(cfg, "pay_again", number=sub.number, total=rules.show(cycle.total))
    await sending.pay_link(session, sub, cfg, body, what="pay_again",
                           total=rules.show(cycle.total))
    return "pay_again"


# --- taps and typing ---------------------------------------------------------------------
async def _tap(session, sub: SnackSubscription, cfg: SnacksConfig, tap: str) -> str:
    if tap == c.B_SUBSCRIBE.id:
        return await start(session, sub, cfg, c.SUBSCRIPTION)
    if tap == c.B_ONE_TIME.id:
        return await start(session, sub, cfg, c.ONE_TIME)
    if tap == c.B_LOC_YES.id and sub.postal_code and sub.serviceable:
        return await after_location(session, sub, cfg)
    if tap in (c.B_LOC_YES.id, c.B_LOC_CHANGE.id):
        return await ask_pin(session, sub, cfg)
    if tap.startswith("sns:plan:"):
        plan = tap.removeprefix("sns:plan:")
        if plan in (c.FORTNIGHTLY, c.MONTHLY, "one"):
            return await chose_plan(session, sub, cfg, plan)
    if tap.startswith("sns:box:"):
        mode = tap.removeprefix("sns:box:")
        if mode in c.BOX_MODES:
            return await chose_box(session, sub, cfg, mode)
    if tap.startswith(c.CATEGORY):
        if not sub.kind:
            sub.kind = c.ONE_TIME if sub.status not in ("active", "paused") else sub.kind
        return await open_shop(session, sub, cfg, tap.removeprefix(c.CATEGORY))
    if tap == c.B_VIEW.id:
        return await manage(session, sub, cfg)
    if tap == "sns:m:box":
        return await change_link(session, sub, cfg, "box")
    if tap == "sns:m:schedule":
        return await change_link(session, sub, cfg, "schedule")
    if tap == "sns:m:details":
        return await details(session, sub, cfg)
    if tap == "sns:m:pause" and sub.status == "active":
        sub.step = c.CONFIRM_PAUSE
        await sending.buttons(session, sub, c.say(cfg, "pause_ask"),
                              [c.B_PAUSE_YES, c.B_KEEP_PLAN], what="pause_ask")
        return "pause_ask"
    if tap == "sns:m:cancel" and sub.status in ("active", "paused"):
        sub.step = c.CONFIRM_CANCEL
        await sending.buttons(session, sub, c.say(cfg, "cancel_ask"),
                              [c.B_CANCEL_YES, c.B_KEEP_PLAN], what="cancel_ask")
        return "cancel_ask"
    if tap == "sns:m:resume":
        outcome = await resume(session, sub, cfg, by="the customer")
        if outcome == "resumed":
            days = cycles.cycle_days(sub, cfg, (sub.next_review_on or subs.today(cfg))
                                     + timedelta(days=cfg.review_days_before))
            await sending.text(session, sub, c.say(
                cfg, "resumed", first=subs.first(sub), number=sub.number,
                date=rules.long_day(days[0]) if days else "-"), what="resumed")
        return outcome
    if tap == c.B_PAUSE_YES.id:
        outcome = await pause(session, sub, cfg, by="the customer")
        if outcome == "paused":
            await sending.text(session, sub, c.say(cfg, "paused", number=sub.number),
                               what="paused")
        return outcome
    if tap == c.B_CANCEL_YES.id:
        outcome = await cancel(session, sub, cfg, by="the customer")
        if outcome == "cancelled":
            await sending.text(session, sub, c.say(cfg, "cancelled", first=subs.first(sub),
                                                   number=sub.number), what="cancelled")
            await sending.alert_team(session, sub, cfg, "CANCELLED by the customer")
        return outcome
    if tap == c.B_KEEP_PLAN.id:
        sub.step = c.ACTIVE_STEP
        await sending.text(session, sub, c.say(cfg, "kept"), what="kept")
        return "kept"
    if tap == c.B_KEEP.id:
        return await review_cycle(session, sub, cfg)
    if tap == c.B_CONFIRM.id:
        return await confirm_cycle(session, sub, cfg)
    if tap == c.B_EDIT.id:
        return await change_link(session, sub, cfg, "box")
    if tap == c.B_DATES.id:
        return await change_link(session, sub, cfg, "schedule")
    if tap == c.B_PAY_NOW.id:
        return await pay_now(session, sub, cfg)
    if tap == c.B_AUTO.id:
        return await pay_now(session, sub, cfg, auto=True)
    if tap == "sns:gifts":
        return await gifts(session, sub, cfg)
    if tap == "sns:bulk":
        return await bulk(session, sub, cfg, "Bulk order")
    if tap == "sns:corporate":
        return await bulk(session, sub, cfg, "Corporate gifting")
    return await _again(session, sub, cfg)


async def _typed(session, sub: SnackSubscription, cfg: SnacksConfig, ev: InboundEvent,
                 said: str) -> str:
    text = " ".join((ev.text or "").split())
    if sub.step == c.ASK_NAME:
        name = clean_name(text)
        if name and (said in c.NOT_NAMES or cfg.has_keyword(text) or "?" in text
                     or len(name.split()) > 5):
            name = None
        if name and (name.islower() or name.isupper()):
            name = name.title()
        if not name:
            await sending.text(session, sub, c.say(cfg, "name_reask"), what="name_reask")
            return "name_reask"
        sub.customer_name = name
        await event(session, sub, "change", f"Name: {name}")
        if sub.postal_code and sub.serviceable:
            return await after_location(session, sub, cfg)
        return await ask_pin(session, sub, cfg)
    if sub.step in (c.ASK_PIN, c.LOCATION):
        found = PIN.match(text)
        if found:
            return await got_pin(session, sub, cfg, found.group(1) + found.group(2))
        if sub.step == c.LOCATION and said in c.YES_WORDS and sub.serviceable:
            return await after_location(session, sub, cfg)
        if sub.step == c.LOCATION and said in c.NO_WORDS:
            return await ask_pin(session, sub, cfg)
        await sending.text(session, sub, c.say(cfg, "pin_reask"), what="pin_reask")
        return "pin_reask"
    if sub.step == c.BULK and text:
        return await bulk_details(session, sub, cfg, text)
    if said in c.MANAGE_WORDS:
        return await manage(session, sub, cfg)
    if said in c.GIFT_WORDS:
        return await gifts(session, sub, cfg)
    if sub.step in (c.CONFIRM_PAUSE, c.CONFIRM_CANCEL) and said in c.YES_WORDS:
        return await _tap(session, sub, cfg, c.B_PAUSE_YES.id if sub.step == c.CONFIRM_PAUSE
                          else c.B_CANCEL_YES.id)
    return await _again(session, sub, cfg)


async def _again(session, sub: SnackSubscription, cfg: SnacksConfig) -> str:
    """Anything else: where they are, again."""
    if sub.status in ("active", "paused"):
        if sub.step == c.REVIEW:
            return await review_cycle(session, sub, cfg)
        return await manage(session, sub, cfg)
    cycle = await subs.open_cycle(session, sub)
    if cycle is not None and cycle.status == "confirmed" and payments.link_open(cycle):
        await sending.pay_link(session, sub, cfg, c.say(cfg, "pay_again", number=sub.number,
                                                        total=rules.show(cycle.total)),
                               what="pay_again", total=rules.show(cycle.total))
        return "pay_again"
    if sub.step in (c.ON_PAGE, c.BROWSING) or sub.items:
        await sending.shop_link(session, sub, cfg, c.say(cfg, "shop_again",
                                                         first=subs.first(sub)),
                                what="shop_again")
        return "shop_again"
    if sub.step == c.DURATION:
        return await duration(session, sub, cfg)
    if sub.step == c.BOX_PREF and sub.plan:
        return await chose_plan(session, sub, cfg, sub.plan)
    if sub.step == c.ONE_TIME_MENU:
        return await one_time_menu(session, sub, cfg)
    if sub.step == c.GIFTS:
        return await gifts(session, sub, cfg)
    return await welcome(session, sub, cfg)
