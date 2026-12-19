"""The nudges' run, every five minutes (workers/jobs.py).

For each customer in a stage with a rule turned on:

  * after `wait_hours` in the stage, send the rule's message - once for each
    time they enter the stage;
  * if they are still in the stage `no_response_hours` after it, move them to
    the No response bucket.

For each customer in a bucket (No response, Later, No) whose sequence is on:
send its next message when due, and make them a Dead Lead when it ends.

Moving to another stage means they are ordering again: any bucket ends and
the new stage's rule applies. Paying ends it all. Messages only go inside the
send hours, never while the customer is chatting with the bot or the team,
and never once they replied STOP; moves to a bucket happen at any hour.
Before each send the customer's stage in Zoho is read, and the team's
decision there wins (services/nudges/crm.py).

A message whose values can't be filled for this customer (SMO India's dish,
slot, payment link... - services/nudges/fill.py) is skipped, not sent: the
step counts as done, so they still move on to No response as usual.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import false, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConfigurationError, IntegrationError
from app.core.logging import get_logger
from app.db.models import (Conversation, ConversationStep, Customer, LeadStage, NudgeBucket,
                           NudgeLead, NudgeSend)
from app.integrations.gallabox.sender import current_sender
from app.services import dst_crm, ops_webhooks
from app.services.customers import food_customer
from app.services.nudges import config, crm, fill, messages
from app.services.nudges.config import BUCKETS, NudgeSettings

log = get_logger(__name__)

# A stage entered longer ago than its wait plus this is left alone, so turning
# a rule on does not write to everyone who stopped there months ago.
LOOKBACK = timedelta(days=7)
# Chatting with the bot this recently, mid-order: the message waits.
CHATTING = timedelta(hours=1)
IDLE_STEPS = {ConversationStep.START, ConversationStep.COMPLETED, ConversationStep.MAIN_MENU}
MAX_FAILURES = 3        # a message that fails this often in a row is given up
MAX_SENDS_PER_RUN = 300
# Gallabox limits the whole account per minute (bot replies, both businesses'
# nudges, SFT): 15 Dec 2026 a run sent 300 in one minute and the last 5 were
# refused with 429 RequestLimitHit. At most this many sends a second, paced
# between customers (after each commit, so no database lock is held).
SENDS_PER_SECOND = 2
BUSY = "Gallabox was busy (too many messages a minute): sent on the next run"
# What a send step came to (Run._send); empty means it waits.
SENT, SKIPPED, GAVE_UP, WAITS = "sent", "skipped", "gave_up", ""
MARKETING_OFF = "Turned off marketing messages in WhatsApp"


def rate_limited(exc: Exception) -> bool:
    """Gallabox's 429: the account sent too many messages this minute."""
    text = str(exc)
    return "returned 429" in text or "RequestLimitHit" in text


def turned_off_marketing(exc: Exception) -> bool:
    """Gallabox's 421 for a customer who turned off this business's marketing
    messages in WhatsApp (\"User opted out of marketing template message\")."""
    return "opted out of marketing" in str(exc).lower()


def aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)   # SQLite: naive UTC


def stage_entered(customer: Customer) -> datetime | None:
    stamp = (customer.stage_timestamps or {}).get(customer.lead_stage)
    try:
        return aware(datetime.fromisoformat(stamp)) if stamp else None
    except ValueError:
        return None


def in_send_hours(cfg: NudgeSettings, now: datetime) -> bool:
    hour = now.astimezone(ZoneInfo(cfg.timezone)).hour
    return cfg.send_from <= hour < cfg.send_to


def chatting(conversation: Conversation | None, now: datetime) -> str | None:
    """Why a message must wait for this conversation, if it must."""
    if conversation is None:
        return None
    if conversation.step == ConversationStep.HANDED_OVER:
        return "Chat is with your team"
    last = aware(conversation.last_message_at)
    if conversation.step not in {s.value for s in IDLE_STEPS} and last and now - last < CHATTING:
        return "Ordering with the bot right now"
    return None


class Run:
    """One pass over everyone. Counts what it did, for the log and the page."""

    def __init__(self, session: AsyncSession, cfg: NudgeSettings, now: datetime, *,
                 file_messages: bool = False, zoho: bool | None = None):
        self.session, self.cfg, self.now = session, cfg, now
        # Zoho's stages are read and written only where Zoho is in use for
        # this business (nudges/crm.in_use); otherwise the bot's own stages.
        self.zoho = cfg.zoho_sync if zoho is None else zoho
        self.in_hours = in_send_hours(cfg, now)
        self.counts = {"sent": 0, "failed": 0, "skipped": 0, "moved": 0, "dead": 0}
        # Each message also gets a record in Zoho's Nudge Messages module.
        self.file_messages = file_messages
        # Pacing (SENDS_PER_SECOND), and Gallabox's 429: the rest of the run waits.
        self.last_send: float | None = None
        self.busy = False

    async def pace(self) -> None:
        """Wait, if needed, so sends stay under SENDS_PER_SECOND. Called
        between customers, never inside a transaction."""
        if self.last_send is None or SENDS_PER_SECOND <= 0:
            return
        wait = 1 / SENDS_PER_SECOND - (time.monotonic() - self.last_send)
        if wait > 0:
            await asyncio.sleep(wait)

    # -- one customer --------------------------------------------------------------
    async def customer(self, customer: Customer, lead: NudgeLead | None,
                       conversation: Conversation | None) -> None:
        lines: list[str] = []
        template = None
        stage, entered = customer.lead_stage, stage_entered(customer)

        if lead is not None and (lead.stage != stage or (
                entered and lead.stage_entered_at and entered > aware(lead.stage_entered_at))):
            if lead.bucket:
                lines.append(f"Back to ordering ({stage}): out of {_bucket_name(lead.bucket)}.")
            _restart(lead, stage, entered)

        if stage == LeadStage.CONVERTED:
            if lead is not None and (lead.bucket or lead.next_due_at):
                lead.bucket, lead.next_due_at, lead.waiting = None, None, None
                lines.append("Ordered: nudges stopped.")
        elif customer.nudges_opted_out_at is not None:
            if lead is not None:
                lead.next_due_at = None
                if lead.waiting != MARKETING_OFF:
                    lead.waiting = "Replied STOP"
        elif lead is not None and lead.bucket:
            template = await self._bucket(customer, lead, conversation, lines)
        else:
            lead, template = await self._stage(customer, lead, conversation, entered, lines)

        if lead is not None and (lines or template) and self.zoho:
            await crm.sync(customer, lead, lines, template=template)

    async def _stage(self, customer, lead, conversation, entered, lines):
        rule = self.cfg.rule(customer.lead_stage)
        if rule is None or not rule.active or entered is None:
            if lead is not None:
                lead.next_due_at, lead.waiting = None, "No rule on for this stage"
            return lead, None
        due = entered + timedelta(hours=rule.wait_hours)
        if lead is None or lead.stage_sent_at is None:
            if self.now > due + LOOKBACK:
                return lead, None              # stopped here long before the rule was on
            if lead is None:
                lead = NudgeLead(customer_id=customer.id, stage=customer.lead_stage,
                                 stage_entered_at=entered, attempts=0, failures=0)
                self.session.add(lead)
            lead.next_due_at, lead.waiting = due, None
            if self.now < due:
                return lead, None
            done = await self._send(customer, lead, conversation, rule.message, kind="stage",
                                    attempt=1)
            if done:
                lead.stage_sent_at = self.now
                lead.next_due_at = (self.now + timedelta(hours=rule.no_response_hours)
                                    if rule.no_response_hours else None)
                if done == SKIPPED:
                    lines.append(f"{lead.waiting} ({customer.lead_stage}).")
                    return lead, None
                lines.append(f"Sent {rule.message} ({customer.lead_stage}, after "
                             f"{rule.wait_hours}h in the stage).")
                return lead, rule.message
            return lead, None
        if not rule.no_response_hours:
            lead.next_due_at = None
            return lead, None
        due = aware(lead.stage_sent_at) + timedelta(hours=rule.no_response_hours)
        lead.next_due_at = due
        if self.now >= due:
            _into_bucket(lead, NudgeBucket.NO_RESPONSE, self.now)
            lead.next_due_at = self._next_due(lead)
            self.counts["moved"] += 1
            lines.append(f"No answer {rule.no_response_hours}h after the {customer.lead_stage} "
                         f"message: moved to No response.")
        return lead, None

    async def _bucket(self, customer, lead, conversation, lines) -> str | None:
        if lead.bucket == NudgeBucket.DEAD:
            lead.next_due_at = None
            return None
        seq = self.cfg.sequences[lead.bucket]
        if not seq.active:
            lead.next_due_at, lead.waiting = None, f"{_bucket_name(lead.bucket)} sequence is off"
            return None
        started = aware(lead.bucket_at) or self.now
        if seq.dead_after_days and self.now >= started + timedelta(days=seq.dead_after_days):
            return self._dead(lead, lines, f"{seq.dead_after_days} days in {_bucket_name(lead.bucket)}")
        if seq.dead_after_messages and lead.attempts >= seq.dead_after_messages:
            return self._dead(lead, lines, f"{lead.attempts} message(s) sent")
        due = self._next_due(lead)
        if due is None:
            return self._dead(lead, lines, "the sequence ran its full length")
        lead.next_due_at = due
        if self.now < due:
            return None
        name = seq.message_for(lead.attempts)
        done = await self._send(customer, lead, conversation, name, kind=lead.bucket,
                                attempt=lead.attempts + 1)
        if done:
            # A skipped message counts as a step, so the sequence goes on.
            lead.attempts += 1
            lead.last_sent_at = self.now
            lead.next_due_at = self._next_due(lead)
            if done == SKIPPED:
                lines.append(f"{lead.waiting} ({_bucket_name(lead.bucket)}, message "
                             f"{lead.attempts}).")
                return None
            lines.append(f"Sent {name} ({_bucket_name(lead.bucket)}, message {lead.attempts}).")
            return name
        return None

    def _next_due(self, lead: NudgeLead) -> datetime | None:
        seq = self.cfg.sequences.get(lead.bucket or "")
        if seq is None:
            return None
        delay = seq.delay(lead.attempts)
        if delay is None:
            return None
        start = aware(lead.last_sent_at) if lead.attempts else aware(lead.bucket_at)
        return (start or self.now) + delay

    def _dead(self, lead: NudgeLead, lines: list[str], why: str) -> None:
        lead.bucket, lead.next_due_at, lead.waiting = NudgeBucket.DEAD, None, None
        self.counts["dead"] += 1
        lines.append(f"Dead Lead: {why}.")
        return None

    # -- sending ---------------------------------------------------------------------
    async def _send(self, customer, lead, conversation, name: str | None, *, kind: str,
                    attempt: int, follow_zoho: bool = True) -> str:
        """Send `name`. The step is done when this is not empty: SENT, SKIPPED
        (a value it needs can't be filled for this customer), or GAVE_UP
        (failed too often). Empty: it waits, and `lead.waiting` says why.

        `follow_zoho` False: Zoho's stage is not asked first (the party-order
        invitation, which goes to customers who have ordered as well)."""
        message = self.cfg.message(name)
        if message is None:
            lead.waiting = "No message chosen"
            return WAITS
        if not self.in_hours:
            lead.waiting = f"Waits for the send hours ({self.cfg.send_from}:00-{self.cfg.send_to}:00)"
            return WAITS
        if sum(self.counts[k] for k in ("sent", "failed")) >= MAX_SENDS_PER_RUN:
            lead.waiting = "Next run (this run sent its limit)"
            return WAITS
        if self.busy:
            lead.waiting = BUSY
            return WAITS
        why = chatting(conversation, self.now)
        if why:
            lead.waiting = why
            return WAITS
        if not await messages.approved(message.name):
            lead.waiting = f"{message.name} is not approved by WhatsApp yet"
            return WAITS
        # Zoho first: the team's decision there (Converted, closed, a bucket)
        # wins over what the bot was about to send.
        if self.zoho and follow_zoho:
            why = await crm.follow(customer, lead, self.now)
            if why:
                lead.waiting = why
                return WAITS
        filled = await fill.values(self.session, message, customer, conversation, self.now,
                                   self.cfg.timezone)
        if filled.missing:
            lead.waiting = f"Skipped {message.name}: {filled.missing}"[:200]
            self.counts["skipped"] += 1
            log.info("nudge_skipped", customer_id=str(customer.id), template=message.name,
                     why=filled.missing)
            return SKIPPED
        send = NudgeSend(customer_id=customer.id, kind=kind, stage=lead.stage, attempt=attempt,
                         template=message.name, sent_at=self.now)
        self.last_send = time.monotonic()
        try:
            result = await current_sender().send_template_only(
                customer.whatsapp_number, messages.spec(message), *filled.values)
        except (IntegrationError, ConfigurationError, ValueError) as exc:
            if rate_limited(exc):
                # Not this customer's fault and nothing was sent: not recorded,
                # not a failure. They and everyone after them wait for the next run.
                self.busy = True
                lead.waiting = BUSY
                log.warning("nudge_rate_limited", customer_id=str(customer.id),
                            template=message.name)
                return WAITS
            send.status, send.error = "failed", str(exc)[:500]
            self.session.add(send)
            await dst_crm.record_nudge(customer, send, bucket=lead.bucket)   # DST India's CRM only
            if self.file_messages:
                await crm.file_message(customer, send)
            self.counts["failed"] += 1
            if turned_off_marketing(exc):
                # They turned off our marketing messages in WhatsApp: WhatsApp
                # refuses every nudge, so stop now, as for a STOP reply, rather
                # than retrying them every day.
                customer.nudges_opted_out_at = self.now
                lead.failures, lead.next_due_at, lead.waiting = 0, None, MARKETING_OFF
                log.info("nudge_marketing_turned_off", customer_id=str(customer.id),
                         template=message.name)
                return WAITS
            lead.failures += 1
            log.warning("nudge_send_failed", customer_id=str(customer.id), template=message.name,
                        error=str(exc))
            if lead.failures >= MAX_FAILURES:
                lead.failures, lead.waiting = 0, f"Gave up after {MAX_FAILURES} failed sends: {exc}"[:200]
                return GAVE_UP
            lead.waiting = f"Send failed, will retry: {exc}"[:200]
            return WAITS
        send.status, send.provider_message_id = "sent", provider_id(result)
        self.session.add(send)
        await dst_crm.record_nudge(customer, send, bucket=lead.bucket,       # DST India's CRM only
                                   summary=messages.text_with(message, filled.values))
        if self.file_messages:
            await crm.file_message(customer, send)
        ops_webhooks.customer_event(self.session, customer, ops_webhooks.NUDGE_SENT, {
            "template_name": message.name, "stage": lead.stage,
            "sequence": None if kind == "stage" else kind, "attempt": attempt,
            "provider_message_id": send.provider_message_id})
        self.counts["sent"] += 1
        lead.failures, lead.waiting, lead.last_sent_at = 0, None, self.now
        log.info("nudge_sent", customer_id=str(customer.id), template=message.name, kind=kind)
        return SENT


def _bucket_name(bucket: str) -> str:
    return BUCKETS.get(bucket) or ("Dead Lead" if bucket == NudgeBucket.DEAD else bucket)


def _restart(lead: NudgeLead, stage: str, entered: datetime | None) -> None:
    """A new stage: they are ordering again."""
    lead.stage, lead.stage_entered_at, lead.stage_sent_at = stage, entered, None
    lead.bucket = lead.bucket_from = lead.bucket_at = None
    lead.attempts = lead.failures = 0
    lead.next_due_at = lead.waiting = None


def _into_bucket(lead: NudgeLead, bucket: str, now: datetime) -> None:
    lead.bucket, lead.bucket_from, lead.bucket_at = bucket, lead.stage, now
    lead.attempts = lead.failures = 0
    lead.waiting = None


def provider_id(result) -> str | None:
    """The message id in Gallabox's answer to a send."""
    if not isinstance(result, dict):
        return None
    for source in (result, result.get("data") or {}, result.get("message") or {}):
        if isinstance(source, dict):
            for name in ("id", "messageId", "message_id", "_id"):
                if source.get(name):
                    return str(source[name])[:120]
    return None


async def run(session: AsyncSession, now: datetime | None = None) -> dict:
    """One pass. Nothing is sent while the nudges are switched off; Zoho is
    still set up for them (once a day), so it is ready when they are on."""
    cfg = await config.load(session)
    use_zoho = cfg.zoho_sync and crm.in_use()
    zoho = await crm.ensure(session) if use_zoho else {}
    if not cfg.enabled:
        return {"off": True}
    now = now or datetime.now(timezone.utc)
    job = Run(session, cfg, now, file_messages=bool(zoho.get("module_ready")), zoho=use_zoho)
    active_stages = [r.stage for r in cfg.rules if r.active]

    leads = {lead.customer_id: lead for lead in (await session.execute(select(NudgeLead))).scalars()}
    # Shero Food Training's leads who reached this bot on the shared number get
    # SFT's follow-ups, not the ordering bot's as well.
    query = select(Customer).where(or_(
        Customer.id.in_(list(leads)) if leads else false(),
        Customer.lead_stage.in_(active_stages) if active_stages else false()),
        food_customer())
    customers = list((await session.execute(query)).scalars())
    conversations = {c.customer_id: c for c in (await session.execute(select(Conversation).where(
        Conversation.customer_id.in_([c.id for c in customers])))).scalars()} if customers else {}

    for customer in customers:
        # Read now: after a failed step's rollback the customer is unreadable
        # here, and reading its id in the handler raised an error of its own.
        customer_id = customer.id
        await job.pace()           # after the last commit: no lock held while it waits
        try:
            # Its own savepoint: one customer's failure undoes only their rows.
            async with session.begin_nested():
                # Write first (as app/sft/nudges.py): a step that reads, sends
                # on WhatsApp, then records it is refused at once by SQLite if
                # another writer started meanwhile, and the unrecorded send
                # would go again on the next pass.
                await session.execute(update(Customer).where(Customer.id == customer_id)
                                      # (updated_at kept: nothing changed, and the
                                      # CRM reads customers by it)
                                      .values(lead_stage=Customer.lead_stage,
                                              updated_at=Customer.updated_at)
                                      .execution_options(synchronize_session=False))
                await job.customer(customer, leads.get(customer_id),
                                   conversations.get(customer_id))
        except Exception as exc:  # noqa: BLE001 - one customer never stops the rest
            log.error("nudge_customer_failed", customer_id=str(customer_id), error=str(exc),
                      kind=type(exc).__name__)
        # Saved now, not after the whole batch: the database has one writer
        # (SQLite), and a hundred sends in one transaction kept every other
        # request waiting until "database is locked".
        await session.commit()
    if cfg.party.active:
        from app.services.nudges import party
        await party.run(session, job)
    if cfg.repeat.active:
        from app.services.nudges import reorder
        await reorder.run(session, job)
    if any(job.counts.values()):
        log.info("nudges_run", **job.counts)
    return job.counts
