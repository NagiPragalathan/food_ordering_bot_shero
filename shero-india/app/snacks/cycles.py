"""Sweet & Snacks' cycles: planning one, pricing it, and the job that runs
the recurring cycle (flow image, C).

For each active subscription, on its review day (review_days_before its
next cycle's first delivery):

  14  the cycle is made from the saved box, and the reminder goes:
      Keep Snack Box / Edit Snacks / Change Dates
  15  Keep shows the box for review: Confirm & Continue / Edit Items /
      Change Dates; the page's edits apply to this cycle before its cutoff
  16  confirmed: Pay Now (and Use Saved Payment where automatic payment is
      set up). On the cutoff day a cycle still waiting for review is
      locked with the box as it stands, and Pay Now goes
  17  paid: Order Confirmed, and the deliveries are made (payments.py)

Once, the day before the first delivery, an unpaid cycle gets one payment
reminder; on the first delivery day it is skipped, the customer is told and
the plan carries on. Nothing else goes: no abandoned-order nudging (H).
Messages go only within the business's sending hours.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import SnackCycle, SnackSubscription
from app.snacks import config as snacks_config
from app.snacks import content as c
from app.snacks import menu as snack_menu
from app.snacks import payments, rules, sending, subs
from app.snacks.config import SnacksConfig
from app.snacks.subs import now

log = get_logger(__name__)


# --- planning -----------------------------------------------------------------------
def cycle_days(sub: SnackSubscription, cfg: SnacksConfig, after: date) -> list[date]:
    if sub.kind == c.ONE_TIME:
        return [sub.deliver_on] if sub.deliver_on else []
    count = sub.deliveries_per_cycle or cfg.deliveries_for(sub.plan)
    weekday = cfg.delivery_weekday if sub.weekday is None else sub.weekday
    return rules.delivery_days(sub.weeks or rules.default_weeks(count), weekday, after, count)


def next_review(sub: SnackSubscription, cfg: SnacksConfig, *, after: date | None) -> date | None:
    """The review day of the cycle after one that ends on `after`."""
    if sub.kind != c.SUBSCRIPTION or after is None:
        return None
    days = cycle_days(sub, cfg, after + timedelta(days=1))
    return rules.review_on(cfg, days[0]) if days else None


async def price(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle,
                cfg: SnacksConfig, *, menu: snack_menu.SnackMenu | None = None) -> rules.Bill:
    """Price the cycle's box from today's menu, with the plan's discount,
    the coupon the subscription carries and its points."""
    from app.snacks import loyalty, offers

    menu = menu or await snack_menu.load(session)
    items, _ = rules.price_items(menu, cycle.items)
    cycle.items = items
    deliveries = max(1, len(cycle.dates or []))
    plain = rules.bill(cfg, sub.kind, items, deliveries)
    coupon, free, title, code = Decimal(0), False, None, None
    if sub.promo_code:
        found = await offers.find(session, sub.promo_code)
        if found is not None:
            problem = await offers.check(session, found, sub, plain.subtotal - plain.plan_discount,
                                         cycle=cycle)
            if not problem:
                coupon, free = offers.discount(found, plain.subtotal - plain.plan_discount)
                title, code = found.title, found.code
    points, worth = 0, Decimal(0)
    if sub.use_points:
        points, worth = await loyalty.points_offer(session, sub,
                                                   plain.subtotal - plain.plan_discount - coupon)
    b = rules.bill(cfg, sub.kind, items, deliveries, coupon=coupon, free_delivery=free,
                   promo_code=code, promo_title=title, points_used=points, points_value=worth)
    cycle.box_total, cycle.subtotal = b.box_total, b.subtotal
    cycle.plan_discount, cycle.discount = b.plan_discount, b.discount
    cycle.promo_code, cycle.promo_title = b.promo_code, b.promo_title
    cycle.points_used, cycle.points_value = b.points_used, b.points_value
    cycle.delivery_fee, cycle.total = b.delivery_fee, b.total
    sub.box_total, sub.cycle_total = b.box_total, b.total
    return b


async def plan_cycle(session: AsyncSession, sub: SnackSubscription, cfg: SnacksConfig, *,
                     after: date, status: str = "draft") -> SnackCycle:
    """The next cycle: its days from `after` on, the saved box, its bill."""
    last = await subs.last_cycle(session, sub)
    days = cycle_days(sub, cfg, after)
    starts = days[0] if days else None
    cycle = SnackCycle(
        subscription_id=sub.id, seq=(last.seq + 1) if last else 1, status=status,
        starts_on=starts, ends_on=days[-1] if days else None,
        review_on=rules.review_on(cfg, starts) if starts and sub.kind == c.SUBSCRIPTION else None,
        cutoff_on=rules.cutoff_on(cfg, starts) if starts and sub.kind == c.SUBSCRIPTION else None,
        dates=[d.isoformat() for d in days], time_slot=sub.time_slot, items=list(sub.items or []),
        currency=sub.currency)
    session.add(cycle)
    await price(session, sub, cycle, cfg)
    await session.flush()
    return cycle


def redate(sub: SnackSubscription, cycle: SnackCycle, cfg: SnacksConfig, today: date) -> None:
    """New weeks or a new slot for a cycle not yet paid: its days again."""
    after = rules.first_day(cfg, today)
    if cycle.starts_on and cycle.status in ("review",) and cycle.review_on:
        after = max(after, cycle.review_on + timedelta(days=1))
    days = cycle_days(sub, cfg, after)
    if not days:
        return
    cycle.starts_on, cycle.ends_on = days[0], days[-1]
    cycle.dates = [d.isoformat() for d in days]
    cycle.time_slot = sub.time_slot
    if sub.kind == c.SUBSCRIPTION:
        cycle.review_on = rules.review_on(cfg, days[0])
        cycle.cutoff_on = rules.cutoff_on(cfg, days[0])


async def reopen(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle | None,
                 why: str) -> bool:
    """A cycle confirmed but not paid has changed (its box, dates, coupon or
    points): its payment link no longer matches, so the link is closed and
    the cycle goes back for confirming (review; draft at signup). Pay Now
    comes again when they confirm. Returns whether it was reopened."""
    if cycle is None or cycle.status != "confirmed" or cycle.paid_at is not None:
        return False
    try:
        await payments._cancel_link(cycle)
    except Exception as exc:  # noqa: BLE001 - the old link still can't be paid: its amount is checked
        log.warning("snacks_link_not_closed", number=sub.number, error=str(exc))
    cycle.status = "draft" if sub.status == "lead" else "review"
    cycle.payment_status = payments.NOT_STARTED
    cycle.payment_link_expires_at = None
    cycle.confirmed_at = None
    await subs.event(session, sub, "cycle",
                     f"Cycle {cycle.seq} changed after confirming ({why}): confirm it again")
    return True


def editable(cycle: SnackCycle | None, today: date) -> bool:
    """Can the customer still change this cycle (before its cutoff, unpaid)?"""
    if cycle is None or cycle.paid_at is not None or cycle.status not in ("draft", "review",
                                                                           "confirmed"):
        return False
    return cycle.cutoff_on is None or today <= cycle.cutoff_on


# --- the job ------------------------------------------------------------------------
def sending_hours(cfg: SnacksConfig) -> bool:
    hour = now().astimezone(cfg.tz).hour
    return cfg.send_from_hour <= hour < cfg.send_until_hour


async def run(session: AsyncSession) -> int:
    """One pass of the recurring cycle. Returns how many things it did."""
    cfg = await snacks_config.load(session, fresh=True)
    if not cfg.is_on:
        return 0
    today = subs.today(cfg)
    done = 0
    done += await _skip_unpaid(session, cfg, today)
    if not sending_hours(cfg):
        return done
    done += await _start_reviews(session, cfg, today)
    done += await _lock_at_cutoff(session, cfg, today)
    done += await _pay_reminders(session, cfg, today)
    return done


async def _start_reviews(session: AsyncSession, cfg: SnacksConfig, today: date) -> int:
    """14: the next cycle on its review day, with its reminder."""
    due = (await session.execute(
        select(SnackSubscription).where(SnackSubscription.status == "active",
                                        SnackSubscription.kind == c.SUBSCRIPTION,
                                        SnackSubscription.next_review_on.is_not(None),
                                        SnackSubscription.next_review_on <= today)
        .limit(200))).scalars().all()
    done = 0
    for sub in due:
        if not cfg.answers(sub.whatsapp_number):
            continue
        if await subs.open_cycle(session, sub) is not None:
            sub.next_review_on = None
            continue
        last = await subs.last_cycle(session, sub)
        # The day this review was for (its cycle's first delivery), unless
        # that is too close now or inside the last cycle.
        meant = sub.next_review_on + timedelta(days=cfg.review_days_before)
        after = max(rules.first_day(cfg, today), meant,
                    (last.ends_on + timedelta(days=1)) if last and last.ends_on else today)
        cycle = await plan_cycle(session, sub, cfg, after=after, status="review")
        cycle.reminded_at = now()
        sub.next_review_on = None
        sub.step = c.REVIEW
        await subs.event(session, sub, "cycle",
                         f"Cycle {cycle.seq} for {rules.day(cycle.starts_on)} - "
                         f"{rules.day(cycle.ends_on)}: review until {rules.day(cycle.cutoff_on)}")
        await remind(session, sub, cycle, cfg)
        done += 1
    return done


async def remind(session: AsyncSession, sub: SnackSubscription, cycle: SnackCycle,
                 cfg: SnacksConfig) -> bool:
    key = "cycle_choose" if sub.box_mode == "choose" else "cycle_reminder"
    body = c.say(cfg, key, first=subs.first(sub), date=rules.long_day(cycle.starts_on),
                 cutoff=rules.long_day(cycle.cutoff_on), box=rules.box_text(cycle.items))
    if sending.in_window(sub):
        choices = [c.B_CHOOSE, c.B_SAME, c.B_DATES] if sub.box_mode == "choose" \
            else [c.B_KEEP, c.B_EDIT, c.B_DATES]
        return await sending.buttons(session, sub, body, choices, what="cycle_reminder")
    return await sending.template(session, sub, cfg.review_template,
                                  sending.template_values(sub), what="cycle_reminder")


async def _lock_at_cutoff(session: AsyncSession, cfg: SnacksConfig, today: date) -> int:
    """16: a cycle still waiting for review on its cutoff day is locked with
    its box as it stands, and Pay Now goes."""
    rows = (await session.execute(
        select(SnackCycle).where(SnackCycle.status == "review",
                                 SnackCycle.cutoff_on.is_not(None),
                                 SnackCycle.cutoff_on <= today).limit(200))).scalars().all()
    done = 0
    for cycle in rows:
        sub = await session.get(SnackSubscription, cycle.subscription_id)
        if sub is None or sub.status != "active" or not cfg.answers(sub.whatsapp_number):
            continue
        await price(session, sub, cycle, cfg)
        if not cycle.items or cycle.total <= 0:
            cycle.status = "skipped"
            await subs.event(session, sub, "cycle", f"Cycle {cycle.seq} skipped: the box is empty")
            sub.next_review_on = next_review(sub, cfg, after=cycle.ends_on)
            continue
        await payments.request(session, sub, cycle, cfg, key="cycle_locked")
        done += 1
    return done


async def _pay_reminders(session: AsyncSession, cfg: SnacksConfig, today: date) -> int:
    """Once, the day before the first delivery, if the cycle is unpaid."""
    if not cfg.payment_reminder:
        return 0
    rows = (await session.execute(
        select(SnackCycle).where(SnackCycle.status == "confirmed",
                                 SnackCycle.paid_at.is_(None),
                                 SnackCycle.pay_reminded_at.is_(None),
                                 SnackCycle.starts_on.is_not(None),
                                 SnackCycle.starts_on <= today + timedelta(days=1),
                                 SnackCycle.starts_on > today).limit(200))).scalars().all()
    done = 0
    for cycle in rows:
        sub = await session.get(SnackSubscription, cycle.subscription_id)
        if sub is None or sub.status not in ("active", "lead") or \
                not cfg.answers(sub.whatsapp_number):
            continue
        if await payments.confirm_from_gateway(session, sub, cycle, cfg):
            continue
        cycle.pay_reminded_at = now()
        if not payments.link_open(cycle):
            cycle.payment_status = payments.LINK_SENT
            cycle.payment_link_expires_at = now() + timedelta(hours=24)
        body = c.say(cfg, "pay_reminder", first=subs.first(sub),
                     date=rules.long_day(cycle.starts_on), total=rules.show(cycle.total))
        await sending.pay_link(session, sub, cfg, body, what="pay_reminder",
                               total=rules.show(cycle.total))
        done += 1
    return done


async def _skip_unpaid(session: AsyncSession, cfg: SnacksConfig, today: date) -> int:
    """On its first delivery day an unpaid cycle is skipped (an order is
    confirmed only after payment); the plan carries on."""
    rows = (await session.execute(
        select(SnackCycle).where(SnackCycle.status.in_(("draft", "review", "confirmed")),
                                 SnackCycle.paid_at.is_(None),
                                 SnackCycle.starts_on.is_not(None),
                                 SnackCycle.starts_on <= today).limit(200))).scalars().all()
    done = 0
    for cycle in rows:
        sub = await session.get(SnackSubscription, cycle.subscription_id)
        if sub is None:
            continue
        if await payments.confirm_from_gateway(session, sub, cycle, cfg):
            continue
        if cycle.status == "draft" and sub.status == "lead":
            # Never confirmed at signup: the plan's days move on, nothing to tell.
            redate(sub, cycle, cfg, today)
            await price(session, sub, cycle, cfg)
            continue
        try:
            await payments._cancel_link(cycle)
        except Exception as exc:  # noqa: BLE001 - the cycle is still skipped
            log.warning("snacks_link_not_closed", number=sub.number, error=str(exc))
        cycle.status = "skipped"
        cycle.payment_status = payments.EXPIRED
        await subs.event(session, sub, "cycle",
                         f"Cycle {cycle.seq} skipped: not paid by {rules.day(cycle.starts_on)}")
        if sub.status == "active" and sub.kind == c.SUBSCRIPTION:
            sub.next_review_on = next_review(sub, cfg, after=cycle.ends_on)
            if cfg.answers(sub.whatsapp_number) and sending_hours(cfg):
                body = c.say(cfg, "cycle_skipped", first=subs.first(sub),
                             date=rules.long_day(cycle.starts_on))
                if sending.in_window(sub):
                    await sending.text(session, sub, body, what="cycle_skipped")
            await sending.alert_team(session, sub, cfg,
                                     f"cycle {cycle.seq} skipped: not paid")
        done += 1
    return done
