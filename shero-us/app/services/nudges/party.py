"""The party-order invitation (Nudges -> Targeting rules, "Party order").

To every customer at any stage - those who have ordered too - once:
`wait_hours` after they reached their current stage, the party message.
Then, if they have not written back, the reminder `reminder_hours` after it.

As with the stage messages: only inside the send hours, never while they are
chatting with the bot or the team, never once they replied STOP, and only for
customers who reached their stage at most 7 days before the wait ended
(runner.LOOKBACK), so turning it on does not write to the whole list at once.
Besides: never to a customer who already has a party order, and never within
a day of another nudge, so nobody gets two marketing messages in one day.

Any message from the customer after the party message is their answer
(`note_reply`, from the webhook, whatever the bot then does with it): no
reminder follows it. The sends are recorded like the others (NudgeSend, kind
"party" and "party_reminder", stage "Party order" on the Report).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import Conversation, Customer, NudgeSend, PartyOrder
from app.integrations.gallabox.client import normalise_phone
from app.services.customers import food_customer
from app.services.nudges import runner
from app.services.nudges.config import PARTY_STAGE, PartyNudge

log = get_logger(__name__)

INVITE, REMINDER = "party", "party_reminder"        # NudgeSend.kind
KINDS = (INVITE, REMINDER)
# Another nudge sent this recently: the party message waits for the next day.
GAP = timedelta(hours=24)
REPLIED = "Replied"                                 # NudgeSend.reply once they wrote back
ANSWER_DAYS = 14                                    # an older party message is not what they answer


@dataclass
class _Step:
    """What Run._send reads and writes on a nudge lead, for a send outside the
    funnel: the party message belongs to no stage rule or bucket."""
    stage: str = PARTY_STAGE
    bucket: str | None = None
    waiting: str | None = None
    failures: int = 0
    last_sent_at: datetime | None = None


async def run(session: AsyncSession, job: runner.Run) -> None:
    """The party messages that are due, in this run (runner.run, when on)."""
    party = job.cfg.party
    await _invitations(session, job, party)
    if party.reminder:
        await _reminders(session, job, party)


def _has_party_order():
    return Customer.whatsapp_number.in_(select(PartyOrder.whatsapp_number))


async def _invitations(session: AsyncSession, job: runner.Run, party: PartyNudge) -> None:
    now = job.now
    # Anyone whose stage can be recent enough changed (or wrote) since then.
    since = now - timedelta(hours=party.wait_hours) - runner.LOOKBACK
    invited = select(NudgeSend.customer_id).where(NudgeSend.kind == INVITE,
                                                  NudgeSend.status == "sent")
    found = await session.execute(select(Customer).where(
        food_customer(), Customer.nudges_opted_out_at.is_(None),
        or_(Customer.updated_at >= since, Customer.last_seen_at >= since),
        Customer.id.not_in(invited), ~_has_party_order()))
    due = []
    for customer in found.scalars():
        entered = runner.stage_entered(customer)
        if entered is None:
            continue
        start = entered + timedelta(hours=party.wait_hours)
        if start <= now <= start + runner.LOOKBACK:
            due.append(customer)
    await _send_each(session, job, due, party.message, INVITE)


async def _reminders(session: AsyncSession, job: runner.Run, party: PartyNudge) -> None:
    now = job.now
    wait = timedelta(hours=party.reminder_hours)
    invitations = {s.customer_id: runner.aware(s.sent_at) for s in (await session.execute(
        select(NudgeSend).where(NudgeSend.kind == INVITE, NudgeSend.status == "sent",
                                NudgeSend.replied_at.is_(None),
                                NudgeSend.sent_at <= now - wait,
                                NudgeSend.sent_at >= now - wait - runner.LOOKBACK))).scalars()}
    if not invitations:
        return
    reminded = select(NudgeSend.customer_id).where(NudgeSend.kind == REMINDER,
                                                   NudgeSend.status == "sent")
    found = await session.execute(select(Customer).where(
        Customer.id.in_(list(invitations)), Customer.id.not_in(reminded), food_customer(),
        Customer.nudges_opted_out_at.is_(None), ~_has_party_order()))
    # Wrote to us after the party message (even when the bot left it to the
    # team): that was their answer.
    due = [c for c in found.scalars()
           if not (c.last_seen_at and runner.aware(c.last_seen_at) > invitations[c.id])]
    await _send_each(session, job, due, party.reminder, REMINDER)


async def _send_each(session: AsyncSession, job: runner.Run, customers: list[Customer],
                     name: str | None, kind: str) -> None:
    if not customers:
        return
    conversations = {c.customer_id: c for c in (await session.execute(select(Conversation).where(
        Conversation.customer_id.in_([c.id for c in customers])))).scalars()}
    for customer in customers:
        customer_id = customer.id
        try:
            async with session.begin_nested():
                # Written first, as in runner.run: another pass that started
                # meanwhile waits here, then finds this send and leaves it.
                await session.execute(update(Customer).where(Customer.id == customer_id)
                                      .values(lead_stage=Customer.lead_stage,
                                              updated_at=Customer.updated_at)
                                      .execution_options(synchronize_session=False))
                await _send_one(session, job, customer, conversations.get(customer_id), name, kind)
        except Exception as exc:  # noqa: BLE001 - one customer never stops the rest
            log.error("party_nudge_failed", customer_id=str(customer_id), error=str(exc),
                      kind=type(exc).__name__)
        await session.commit()


async def _send_one(session: AsyncSession, job: runner.Run, customer: Customer,
                    conversation: Conversation | None, name: str | None, kind: str) -> None:
    sends = list((await session.execute(select(NudgeSend).where(
        NudgeSend.customer_id == customer.id).order_by(NudgeSend.sent_at.desc()))).scalars())
    if any(s.kind == kind and s.status == "sent" for s in sends):
        return                                   # sent by another pass meanwhile
    failures = sum(1 for s in sends if s.kind == kind and s.status != "sent")
    if failures >= runner.MAX_FAILURES:
        return                                   # given up on this customer
    other = next((s for s in sends if s.status == "sent" and s.kind not in KINDS), None)
    if other is not None and job.now - runner.aware(other.sent_at) < GAP:
        return                                   # another nudge today: tomorrow
    step = _Step(failures=failures)
    done = await job._send(customer, step, conversation, name, kind=kind,
                           attempt=1 if kind == INVITE else 2, follow_zoho=False)
    if done == runner.SENT:
        log.info("party_nudge_sent", customer_id=str(customer.id), template=name, kind=kind)


async def note_reply(session: AsyncSession, number: str | None,
                     now: datetime | None = None) -> bool:
    """A message from the customer after their party message (webhook): their
    answer, so no reminder follows. True when it answered one."""
    if not number:
        return False
    now = now or datetime.now(timezone.utc)
    send = (await session.execute(
        select(NudgeSend).join(Customer, Customer.id == NudgeSend.customer_id).where(
            Customer.whatsapp_number == normalise_phone(number), NudgeSend.kind == INVITE,
            NudgeSend.status == "sent", NudgeSend.replied_at.is_(None),
            NudgeSend.sent_at >= now - timedelta(days=ANSWER_DAYS)).limit(1))).scalar_one_or_none()
    if send is None:
        return False
    send.reply, send.replied_at = REPLIED, now
    await session.flush()
    return True
