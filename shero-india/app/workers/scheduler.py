"""APScheduler wiring.

Runs inside the API process. That is the right trade-off for a single-service
deployment, but it means **exactly one instance may run the scheduler**: two
would double-send every reminder. Scale the API horizontally with
`ENABLE_SCHEDULER=false` on the extra instances, or split the scheduler into
its own one-replica service.

The one exception is `settings_refresh`, which only reads and is harmless to
run everywhere - but it is registered here with the rest, so a replica with
the scheduler off picks up settings changes on its next restart instead.
"""

from __future__ import annotations

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.core.logging import get_logger
from app.workers import jobs

log = get_logger(__name__)

_scheduler: AsyncIOScheduler | None = None


def start_scheduler() -> AsyncIOScheduler:
    """Register the jobs and start the scheduler.

    Every job runs once per business (Shero US, DST India), each in its own
    database, so one scheduler serves both."""
    from app.core import tenants
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        return _scheduler

    scheduler = AsyncIOScheduler(timezone="UTC")
    wanted = allowed_jobs()

    def add(job, trigger, *, id: str, only: set[str] | None = None, **options) -> None:
        """One scheduler job per business. Shero US keeps the job's own id,
        exactly as before DST India existed; another business gets
        `<key>_<id>` (dst_nudges). Separate jobs, so a slow or failing DST
        India run never delays, skips or fails a Shero US one. `only`: the
        businesses (keys) a job is for, when it is not for all of them.
        A job SCHEDULER_JOBS does not name is not run on this server."""
        if wanted is not None and id not in wanted:
            return
        for tenant in tenants.enabled():
            if only is not None and tenant.key not in only:
                continue
            job_id = id if tenant.is_default else f"{tenant.key}_{id}"
            scheduler.add_job(jobs.in_business(tenant, job), trigger, id=job_id, **options)

    # The team's notifications (services/notify.py): what the log queued, saved
    # to each business's own database. One job: the queue is shared.
    from app.services import notify
    scheduler.add_job(notify.flush, IntervalTrigger(seconds=20), id="notifications",
                      max_instances=1, coalesce=True, misfire_grace_time=60)

    # Conversion events to Meta (services/capi.py): each business its own ad
    # account. Registered for every business on every server, whatever
    # SCHEDULER_JOBS names: it only sends what this server itself recorded.
    for tenant in tenants.enabled():
        scheduler.add_job(jobs.in_business(tenant, jobs.send_capi_events),
                          IntervalTrigger(minutes=1),
                          id="capi" if tenant.is_default else f"{tenant.key}_capi",
                          max_instances=1, coalesce=True, misfire_grace_time=120)

    # Payment chasing runs on a tight loop: a minute of drift on a 15-minute
    # reminder or a 30-minute expiry is acceptable, ten minutes is not.
    add(
        jobs.send_payment_reminders, IntervalTrigger(minutes=1),
        id="payment_reminders", max_instances=1, coalesce=True,
        misfire_grace_time=120,
    )
    add(
        jobs.expire_payment_links, IntervalTrigger(minutes=1),
        id="payment_expiry", max_instances=1, coalesce=True,
        misfire_grace_time=120,
    )
    add(
        jobs.send_feedback_requests, IntervalTrigger(minutes=5),
        id="feedback_requests", max_instances=1, coalesce=True,
        misfire_grace_time=300,
    )
    # Couriers are booked 2 hours ahead, so a few minutes' drift is harmless.
    add(
        jobs.dispatch_couriers, IntervalTrigger(minutes=5),
        id="courier_dispatch", max_instances=1, coalesce=True,
        misfire_grace_time=300,
    )
    # Kitchen alerts go out at KITCHEN_ALERT_HOUR on the delivery day.
    add(
        jobs.send_kitchen_alerts, IntervalTrigger(minutes=5),
        id="kitchen_alerts", max_instances=1, coalesce=True,
        misfire_grace_time=300,
    )
    # Nudges by stage. Off until switched on on the Nudges page.
    add(
        jobs.send_nudges, IntervalTrigger(minutes=5),
        id="nudges", max_instances=1, coalesce=True,
        misfire_grace_time=300,
    )
    # Dish photos still linked from the ERP, copied to our store a batch at a time.
    add(
        jobs.store_menu_photos, IntervalTrigger(minutes=5),
        id="menu_photos", max_instances=1, coalesce=True,
        misfire_grace_time=300,
    )
    # DST India's own CRM: what happened to its customers, posted in order.
    # DST India only: Shero US's CRM is Zoho, and its jobs stay as they were.
    add(
        jobs.send_crm_events, IntervalTrigger(minutes=1),
        id="crm_outbox", only={"dst"}, max_instances=1, coalesce=True,
        misfire_grace_time=120,
    )
    # Shero Food Training (app/sft/): its follow-ups and team tasks, and its
    # leads to Zoho. Shero US only; both do nothing while SFT is off.
    add(
        jobs.send_sft_nudges, IntervalTrigger(minutes=5),
        id="sft_nudges", only={"us"}, max_instances=1, coalesce=True,
        misfire_grace_time=300,
    )
    add(
        jobs.sync_sft_crm, IntervalTrigger(minutes=1),
        id="sft_crm", only={"us"}, max_instances=1, coalesce=True,
        misfire_grace_time=120,
    )
    # Party Orders (app/party/): stage-wise follow-ups, "Later" check-ins,
    # escalation to an executive, lapsed payment links. Nothing while it is off.
    add(
        jobs.send_party_nudges, IntervalTrigger(minutes=5),
        id="party_nudges", max_instances=1, coalesce=True,
        misfire_grace_time=300,
    )
    # Sweet & Snacks' recurring cycle (app/snacks/cycles.py): each plan's
    # review reminder, the cutoff, one payment reminder, unpaid cycles
    # skipped. Nothing while it is off. On a server with SCHEDULER_JOBS set,
    # "snacks_cycles" must be listed there to run.
    add(
        jobs.run_snack_cycles, IntervalTrigger(minutes=15),
        id="snacks_cycles", max_instances=1, coalesce=True,
        misfire_grace_time=600,
    )
    # Party Orders' Shiprocket riders: where each booked one is, and the
    # customer told when it is picked up and delivered (app/party/delivery.py).
    add(
        jobs.track_party_deliveries, IntervalTrigger(minutes=5),
        id="party_delivery", max_instances=1, coalesce=True,
        misfire_grace_time=300,
    )
    # Party Orders into DST India's CRM, under its Party Orders vertical
    # (app/party/crm.py): each order sent again whenever it changed.
    add(
        jobs.sync_party_crm, IntervalTrigger(minutes=1),
        id="party_crm", only={"dst"}, max_instances=1, coalesce=True,
        misfire_grace_time=120,
    )
    # Slots only need topping up occasionally; 03:00 UTC is outside service
    # hours for the US east-coast outlets in the spec.
    add(
        jobs.generate_upcoming_slots, CronTrigger(hour=3, minute=0),
        id="slot_generation", max_instances=1, coalesce=True,
    )

    # Settings saved on another instance are picked up here. This one is
    # safe to run on every replica - it only reads.
    add(
        jobs.refresh_settings, IntervalTrigger(minutes=1),
        id="settings_refresh", max_instances=1, coalesce=True,
        misfire_grace_time=120,
    )

    scheduler.start()
    _scheduler = scheduler
    log.info("scheduler_started",
             jobs=[job.id for job in scheduler.get_jobs()])
    return scheduler


def allowed_jobs() -> set[str] | None:
    """The job ids SCHEDULER_JOBS names, or None (blank) for every job."""
    from app.core.config import settings

    names = {part.strip() for part in (settings.scheduler_jobs or "").split(",") if part.strip()}
    return names or None


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
        log.info("scheduler_stopped")
    _scheduler = None
