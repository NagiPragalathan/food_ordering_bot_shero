"""Scheduled background jobs.

Five things happen on a clock rather than in response to a message:

  * the 15-minute unpaid payment reminder            (spec step 15)
  * the 30-minute payment expiry and slot release    (spec step 15)
  * the post-delivery feedback request               (spec step 19)
  * topping up delivery slots for the days ahead     (spec step 13)
  * picking up settings saved on another instance
  * nudges by stage, only while switched on        (services/nudges)

Each job opens its own session, handles one order at a time and never lets a
single failure abort the batch - one broken order must not stop the other
twenty from being processed.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from app.core import tenants
from app.core.logging import get_logger
from app.db.models import (
    Conversation,
    ConversationStep,
    Customer,
    Outlet,
)
from app.db.session import session_scope
from app.integrations.gallabox import templates as tpl
from app.integrations.gallabox.client import gallabox
from app.services import orders as order_service
from app.services import dispatch, kitchen_alerts, payments, slots

log = get_logger(__name__)


async def send_payment_reminders() -> int:
    """Nudge customers who have not paid after 15 minutes."""
    sent = 0
    async with session_scope() as session:
        due = await order_service.find_orders_for_reminder(session)
        for order in due:
            customer = await session.get(Customer, order.customer_id)
            if customer is None:
                continue
            try:
                if await payments.send_reminder(session, order, customer):
                    sent += 1
            except Exception as exc:  # noqa: BLE001 - keep the batch going
                log.error("reminder_job_failed", order_number=order.order_number,
                          error=str(exc))
    if sent:
        log.info("payment_reminders_sent", count=sent)
    return sent


async def expire_payment_links() -> int:
    """Expire lapsed links and release their slots.

    Stripe also emits `checkout.session.expired`; this is the safety net for a
    webhook that never arrives. It asks Stripe first (payments.settle_lapsed_link),
    so a payment whose webhook was lost is confirmed rather than expired.
    """
    expired = 0
    async with session_scope() as session:
        due = await order_service.find_expired_orders(session)
        for order in due:
            customer = await session.get(Customer, order.customer_id)
            if customer is None:
                continue
            try:
                if await payments.settle_lapsed_link(session, order, customer) == "expired":
                    expired += 1
            except Exception as exc:  # noqa: BLE001
                log.error("expiry_job_failed", order_number=order.order_number,
                          error=str(exc))
    if expired:
        log.info("payment_links_expired", count=expired)
    return expired


async def send_feedback_requests() -> int:
    """Ask for a rating 30 minutes after delivery (spec step 19)."""
    sent = 0
    async with session_scope() as session:
        due = await order_service.find_orders_for_feedback(session)
        for order in due:
            customer = await session.get(Customer, order.customer_id)
            if customer is None:
                continue
            try:
                await gallabox.send_template(
                    customer.whatsapp_number, tpl.FEEDBACK_REQUEST,
                    order.order_number,
                )
                order.feedback_requested_at = datetime.now(timezone.utc)
                await _park_for_feedback(session, customer)
                sent += 1
            except Exception as exc:  # noqa: BLE001
                log.error("feedback_job_failed", order_number=order.order_number,
                          error=str(exc))
    if sent:
        log.info("feedback_requests_sent", count=sent)
    return sent


async def dispatch_couriers() -> int:
    """Book the Uber courier for orders whose slot starts within
    UBER_DISPATCH_HOURS_BEFORE (services/dispatch.py)."""
    paused = dispatch.auto_booking_paused()
    if paused:
        log.info("courier_dispatch_paused", reason="stripe test mode")
        return 0
    booked = 0
    async with session_scope() as session:
        for order in await dispatch.due_orders(session):
            try:
                if await dispatch.dispatch(session, order):
                    booked += 1
            except Exception as exc:  # noqa: BLE001 - one bad order must not stop the rest
                log.error("dispatch_job_failed", order_number=order.order_number,
                          error=str(exc))
    if booked:
        log.info("couriers_booked", count=booked)
    return booked


async def send_kitchen_alerts() -> int:
    """Retry pending kitchen notifications (services/kitchen_alerts.py)."""
    sent = 0
    async with session_scope() as session:
        for order in await kitchen_alerts.due_alerts(session):
            try:
                if await kitchen_alerts.send_alert(session, order):
                    sent += 1
            except Exception as exc:  # noqa: BLE001 - one bad order must not stop the rest
                log.error("kitchen_alert_job_failed", order_number=order.order_number,
                          error=str(exc))
    if sent:
        log.info("kitchen_alerts_sent", count=sent)
    return sent


async def send_nudges() -> int:
    """Nudges by stage (services/nudges). Does nothing at all while they are
    switched off on the Nudges page."""
    from app.services.nudges import runner

    async with session_scope() as session:
        try:
            counts = await runner.run(session)
            return counts.get("sent", 0)
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("nudge_job_failed", error=str(exc))
            return 0


async def generate_upcoming_slots() -> int:
    """Keep every active outlet stocked with bookable slots."""
    created = 0
    async with session_scope() as session:
        result = await session.execute(
            select(Outlet).where(Outlet.is_active.is_(True))
        )
        for outlet in result.scalars():
            try:
                created += await slots.ensure_slots(session, outlet)
            except Exception as exc:  # noqa: BLE001
                log.error("slot_generation_failed", outlet=outlet.code,
                          error=str(exc))
    if created:
        log.info("slots_generated_scheduled", count=created)
    return created


async def store_menu_photos() -> int:
    """Copy dish photos still linked from the ERP to our own store, a batch
    per run (services/erp_import.py), so the ordering page never depends on
    another server."""
    from app.services import erp_import

    async with session_scope() as session:
        return await erp_import.store_remote_photos(session)


async def send_crm_events() -> int:
    """DST India: post what is waiting in the outbox to its own CRM
    (services/dst_crm.py). Nothing for a business without that CRM."""
    from app.services import dst_crm

    if not dst_crm.connected():
        return 0
    async with session_scope() as session:
        counts = await dst_crm.flush(session)
    return counts["sent"]


async def send_capi_events() -> int:
    """Conversion events to Meta for the business being served (services/capi.py)."""
    from app.services import capi

    return await capi.flush()


async def send_sft_nudges() -> int:
    """Shero Food Training's follow-ups and team tasks (app/sft/nudges.py).
    Shero US only; nothing while SFT is off."""
    from app.sft import nudges as sft_nudges

    if not tenants.current().is_default:
        return 0
    async with session_scope() as session:
        try:
            return await sft_nudges.run(session)
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("sft_nudge_job_failed", error=str(exc))
            return 0


async def sync_sft_crm() -> int:
    """Shero Food Training's leads to Zoho (app/sft/crm.py). Shero US only."""
    from app.sft import crm as sft_crm

    if not tenants.current().is_default:
        return 0
    async with session_scope() as session:
        try:
            return await sft_crm.run(session)
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("sft_crm_job_failed", error=str(exc))
            return 0


async def make_sft_accounts() -> int:
    """Shero Food Training: course accounts not made at payment time, tried
    again (app/sft/platform.py). Shero US only."""
    from app.sft import platform as sft_platform

    if not tenants.current().is_default:
        return 0
    async with session_scope() as session:
        try:
            return await sft_platform.run(session)
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("sft_platform_job_failed", error=str(exc))
            return 0


async def send_party_nudges() -> int:
    """Party Orders' follow-ups, Later check-ins, escalations and lapsed
    payment links (app/party/nudges.py). Nothing while Party Orders is off."""
    from app.party import nudges as party_nudges

    async with session_scope() as session:
        try:
            return await party_nudges.run(session)
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("party_nudge_job_failed", error=str(exc))
            return 0


async def run_snack_cycles() -> int:
    """Sweet & Snacks' recurring cycle (app/snacks/cycles.py): review
    reminders, the cutoff with Pay Now, one payment reminder, unpaid cycles
    skipped. Nothing while Sweet & Snacks is off."""
    from app.snacks import cycles as snack_cycles

    async with session_scope() as session:
        try:
            return await snack_cycles.run(session)
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("snacks_cycle_job_failed", error=str(exc))
            return 0


async def track_party_deliveries() -> int:
    """Party Orders' booked Shiprocket riders: where each one is, and the
    customer told when it is picked up and delivered (app/party/delivery.py).
    Nothing while no rider is booked."""
    from app.party import delivery as party_delivery

    async with session_scope() as session:
        try:
            return await party_delivery.run(session)
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("party_delivery_job_failed", error=str(exc))
            return 0


async def sync_party_crm() -> int:
    """Party Orders into DST India's CRM, each order under its Party Orders
    vertical (app/party/crm.py). Nothing until the CRM's address and key are set."""
    from app.party import crm as party_crm

    async with session_scope() as session:
        try:
            return (await party_crm.sync(session))["sent"]
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("party_crm_job_failed", error=str(exc))
            return 0


async def refresh_settings() -> int:
    """Pick up settings saved through the admin dashboard elsewhere.

    The Settings page applies changes to its own instance immediately. This is
    what carries them to the others, so a rotated key does not need a restart
    across the fleet.
    """
    from app.services.settings_store import apply_overrides

    async with session_scope() as session:
        try:
            return await apply_overrides(session)
        except Exception as exc:  # noqa: BLE001 - never kill the scheduler
            log.error("settings_refresh_failed", error=str(exc))
            return 0


async def _park_for_feedback(session, customer: Customer) -> None:
    """Point the conversation at the feedback step so the reply is understood.

    Skipped if the customer is mid-order or with an agent - a rating request
    must not hijack a live conversation.
    """
    result = await session.execute(
        select(Conversation).where(Conversation.customer_id == customer.id)
    )
    conversation = result.scalar_one_or_none()
    if conversation is None:
        return

    parked = {ConversationStep.COMPLETED, ConversationStep.START,
              ConversationStep.MAIN_MENU}
    if conversation.step in {str(s) for s in parked}:
        conversation.previous_step = conversation.step
        conversation.step = str(ConversationStep.AWAIT_FEEDBACK)


async def everywhere(job) -> int:
    """Run `job` once for each business set up here (Shero US, DST India),
    each inside its own settings and database. One business failing does not
    stop the other; the first failure is raised once both have run, so the
    scheduler and /cron/tick still report it."""
    total, failure = 0, None
    for tenant in tenants.enabled():
        with tenants.use(tenant):
            try:
                total += int(await job() or 0)
            except Exception as exc:  # noqa: BLE001 - run the other business too
                log.error("job_failed_for_business", job=getattr(job, "__name__", "job"),
                          business=tenant.key, error=str(exc))
                failure = failure or exc
    if failure is not None:
        raise failure
    return total


def in_business(tenant: tenants.Tenant, job):
    """`job` as the scheduler registers it for one business: run inside that
    business's settings and database (scheduler.py adds one per business)."""
    async def run() -> int:
        with tenants.use(tenant):
            return await job()

    run.__name__ = getattr(job, "__name__", "job")
    return run


# Exposed for the scheduler and for manual invocation from a shell. Each runs
# for the business being served; the scheduler and /cron run them through
# `everywhere`.
ALL_JOBS = {
    "payment_reminders": send_payment_reminders,
    "payment_expiry": expire_payment_links,
    "feedback_requests": send_feedback_requests,
    "courier_dispatch": dispatch_couriers,
    "kitchen_alerts": send_kitchen_alerts,
    "nudges": send_nudges,
    "slot_generation": generate_upcoming_slots,
    "menu_photos": store_menu_photos,
    "crm_outbox": send_crm_events,
    "sft_nudges": send_sft_nudges,
    "sft_crm": sync_sft_crm,
    "sft_platform": make_sft_accounts,
    "party_nudges": send_party_nudges,
    "party_delivery": track_party_deliveries,
    "party_crm": sync_party_crm,
    "settings_refresh": refresh_settings,
}
