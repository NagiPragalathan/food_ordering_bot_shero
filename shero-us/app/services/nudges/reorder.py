"""Repeat orders (Nudges -> Targeting rules, "Repeat orders").

The client's retention journey (Shero_Home_Food_WhatsApp_Retention_Templates,
19 Dec 2026):

  * 1st order delivered, no new order since: `first_days` after the delivery,
    the first message (encourage the second order);
  * 2nd order delivered, no new order since: `second_days` after it, the
    second message (more of the menu);
  * each later order (3rd, 4th...) delivered, no new order since:
    `later_days` after it, `later_message` - the cycle goes on (owner,
    19 Dec 2026: "after 5 days ... again same cycle, first message").

The first two go once per customer, the last once after each later order. An
order counts when it was really paid (not a test payment, not marked test)
and was not cancelled or refunded before it was delivered. Delivered is the
order's delivered_at (the rider partner's or Uber's Delivered, the team's
Mark delivered, the Ops API). With `assume_delivered` on, an order nobody
marked counts as delivered at the end of its delivery slot. Any order started
after the delivered one, paid or not, means they are ordering again: nothing
goes (the stage rules follow an unpaid one up).

As with the other nudges: only inside the send hours, never while they are
ordering with the bot or the team has the chat, never once they replied STOP,
never within a day of another nudge, and only for deliveries at most 7 days
before the wait ended (runner.LOOKBACK), so turning it on does not write to
every past customer at once.

Any message from the customer after one is their answer (`note_reply`, from
the webhook): "Replied" on the Report and Sent messages.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import Conversation, Customer, NudgeSend, Order, OrderStage
from app.integrations.gallabox.client import normalise_phone
from app.services import payments
from app.services.customers import food_customer
from app.services.nudges import runner
from app.services.nudges.config import REPEAT_STAGES

log = get_logger(__name__)

KINDS = tuple(REPEAT_STAGES)                        # NudgeSend.kind: reorder_1, _2, _3
EVERY_ORDER = "reorder_3"                           # once after each later order, not once a customer
# Another nudge sent this recently: the repeat-order message waits for the next day.
GAP = timedelta(hours=24)
REPLIED = "Replied"
ANSWER_DAYS = 14
NOT_PLACED = (OrderStage.CANCELLED, OrderStage.REFUNDED)
# Paid, not cancelled, not marked Delivered: still on its way, as far as we know.
UNDER_WAY = (OrderStage.PAID_SLOT_BOOKED, OrderStage.SENT_TO_KITCHEN, OrderStage.OUT_FOR_DELIVERY)


@dataclass
class _Step:
    """What Run._send reads and writes on a nudge lead, for a send outside the
    funnel: a repeat-order message belongs to no stage rule or bucket."""
    stage: str
    bucket: str | None = None
    waiting: str | None = None
    failures: int = 0
    last_sent_at: datetime | None = None


async def run(session: AsyncSession, job: runner.Run) -> None:
    """The repeat-order messages that are due, in this run (runner.run, when on)."""
    assume = job.cfg.repeat.assume_delivered
    for count, kind, days, name in job.cfg.repeat.steps():
        if name:
            await _step(session, job, count, kind, timedelta(days=days), name, assume)


def delivered_time(order: Order, assume: bool = False) -> datetime | None:
    """When the order was delivered: marked Delivered, or (`assume`) the end
    of its delivery slot for a paid order nobody marked or cancelled."""
    if order.delivered_at is not None:
        return runner.aware(order.delivered_at)
    if assume and order.stage in UNDER_WAY and order.slot_ends_at is not None:
        return runner.aware(order.slot_ends_at)
    return None


def _real(order: Order) -> bool:
    return not order.marked_test and not payments.is_test_payment(order)


def _placed(order: Order) -> bool:
    """Paid for real, and not cancelled or refunded before it was delivered
    (a refund after delivery keeps the order Delivered)."""
    return (order.paid_at is not None and _real(order)
            and (order.delivered_at is not None or order.stage not in NOT_PLACED))


def due(orders: list[Order], count: int, wait: timedelta, now: datetime, *,
        assume: bool = False, every_order: bool = False) -> datetime | None:
    """When the order this customer's `count`th-order message is for was
    delivered, if that message is due now (None: it isn't). `every_order`:
    `count` orders or more, the last of them."""
    placed = sorted((o for o in orders if _placed(o)), key=lambda o: runner.aware(o.paid_at))
    enough = len(placed) >= count if every_order else len(placed) == count
    if not enough:
        return None
    last = placed[-1]
    delivered = delivered_time(last, assume)
    if delivered is None:
        return None
    start = delivered + wait
    if not start <= now <= start + runner.LOOKBACK:
        return None
    # Started another order since (paid or not): they are ordering again.
    since = runner.aware(last.created_at)
    if any(o is not last and _real(o) and runner.aware(o.created_at) > since for o in orders):
        return None
    return delivered


async def _step(session: AsyncSession, job: runner.Run, count: int, kind: str,
                wait: timedelta, name: str, assume: bool) -> None:
    now = job.now
    every_order = kind == EVERY_ORDER
    start, end = now - wait - runner.LOOKBACK, now - wait
    window = Order.delivered_at.between(start, end)
    if assume:
        window = or_(window, and_(Order.delivered_at.is_(None), Order.stage.in_(UNDER_WAY),
                                  Order.slot_ends_at.between(start, end)))
    delivered = select(Order.customer_id).where(
        Order.paid_at.is_not(None), payments.real_payment(), window)
    found = select(Customer).where(Customer.id.in_(delivered), food_customer(),
                                   Customer.nudges_opted_out_at.is_(None))
    if not every_order:
        sent = select(NudgeSend.customer_id).where(NudgeSend.kind == kind,
                                                   NudgeSend.status == "sent")
        found = found.where(Customer.id.not_in(sent))
    customers = list((await session.execute(found)).scalars())
    if not customers:
        return
    orders: dict = {}
    for order in (await session.execute(select(Order).where(
            Order.customer_id.in_([c.id for c in customers])))).scalars():
        orders.setdefault(order.customer_id, []).append(order)
    ready = []
    for customer in customers:
        when = due(orders.get(customer.id, []), count, wait, now, assume=assume,
                   every_order=every_order)
        if when is not None:
            ready.append((customer, when))
    await _send_each(session, job, ready, name, kind)


async def _send_each(session: AsyncSession, job: runner.Run,
                     customers: list[tuple[Customer, datetime]], name: str, kind: str) -> None:
    if not customers:
        return
    conversations = {c.customer_id: c for c in (await session.execute(select(Conversation).where(
        Conversation.customer_id.in_([c.id for c, _ in customers])))).scalars()}
    for customer, delivered in customers:
        customer_id = customer.id
        await job.pace()
        try:
            async with session.begin_nested():
                # Written first, as in runner.run: another pass that started
                # meanwhile waits here, then finds this send and leaves it.
                await session.execute(update(Customer).where(Customer.id == customer_id)
                                      .values(lead_stage=Customer.lead_stage,
                                              updated_at=Customer.updated_at)
                                      .execution_options(synchronize_session=False))
                await _send_one(session, job, customer, conversations.get(customer_id), name, kind,
                                delivered)
        except Exception as exc:  # noqa: BLE001 - one customer never stops the rest
            log.error("repeat_nudge_failed", customer_id=str(customer_id), error=str(exc),
                      kind=type(exc).__name__)
        await session.commit()


async def _send_one(session: AsyncSession, job: runner.Run, customer: Customer,
                    conversation: Conversation | None, name: str, kind: str,
                    delivered: datetime) -> None:
    sends = list((await session.execute(select(NudgeSend).where(
        NudgeSend.customer_id == customer.id).order_by(NudgeSend.sent_at.desc()))).scalars())
    # This step's earlier sends: any, once a customer; since this delivery,
    # once after each later order.
    mine = [s for s in sends if s.kind == kind and (
        kind != EVERY_ORDER or runner.aware(s.sent_at) >= delivered)]
    if any(s.status == "sent" for s in mine):
        return                                   # sent (by another pass meanwhile)
    failures = sum(1 for s in mine if s.status != "sent")
    if failures >= runner.MAX_FAILURES:
        return                                   # given up on this one
    other = next((s for s in sends if s.status == "sent"), None)
    if other is not None and job.now - runner.aware(other.sent_at) < GAP:
        return                                   # another nudge today: tomorrow
    step = _Step(stage=REPEAT_STAGES[kind], failures=failures)
    attempt = 1 + sum(1 for s in sends if s.kind == kind and s.status == "sent")
    done = await job._send(customer, step, conversation, name, kind=kind, attempt=attempt,
                           follow_zoho=False)
    if done == runner.SENT:
        log.info("repeat_nudge_sent", customer_id=str(customer.id), template=name, kind=kind)


async def note_reply(session: AsyncSession, number: str | None,
                     now: datetime | None = None) -> bool:
    """A message from the customer after a repeat-order message (webhook):
    their answer. True when it answered one."""
    if not number:
        return False
    now = now or datetime.now(timezone.utc)
    send = (await session.execute(
        select(NudgeSend).join(Customer, Customer.id == NudgeSend.customer_id).where(
            Customer.whatsapp_number == normalise_phone(number), NudgeSend.kind.in_(KINDS),
            NudgeSend.status == "sent", NudgeSend.replied_at.is_(None),
            NudgeSend.sent_at >= now - timedelta(days=ANSWER_DAYS))
        .order_by(NudgeSend.sent_at.desc()).limit(1))).scalar_one_or_none()
    if send is None:
        return False
    send.reply, send.replied_at = REPLIED, now
    await session.flush()
    return True
