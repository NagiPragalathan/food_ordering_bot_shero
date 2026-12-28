"""The recurring cycle (flow image C-D): the review reminder before the cutoff,
Keep / Edit / Change Dates, confirm and pay, the lock at the cutoff, the one
payment reminder, a skipped unpaid cycle, delivery updates, pause, resume and
cancel."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.snacks import cycles, ops, subs
from app.snacks import content as c
from tests.snacks.conftest import BOX, NUMBER, say, to_shop

pytestmark = pytest.mark.asyncio


async def subscribed(session, cfg, client):
    """A fortnightly plan, paid (test payment): active with its first cycle."""
    sub = await to_shop(session, cfg)
    base = f"/dst/snacks/{sub.token}"
    client.post(base + "/box", json={"items": BOX})
    client.post(base + "/schedule", json={"plan": "fortnightly", "weeks": [1, 3],
                                          "time_slot": cfg.time_slots[0],
                                          "address": "12, 3rd Street, Anna Nagar, Chennai"})
    assert client.post(base + "/confirm", json={}).json()["ok"]
    client.post(f"/dst/snacks/pay/{sub.token}/test-paid")
    await session.flush()
    assert sub.status == "active"
    return sub


async def test_the_next_cycle_is_reviewed_confirmed_and_paid(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    first = (await subs.cycles(session, sub))[0]
    review_day = sub.next_review_on
    assert review_day == first.ends_on + timedelta(days=1) or review_day < first.ends_on + \
        timedelta(days=40)

    # 14. On the review day: the next cycle, and its reminder.
    rec.clear()
    assert await cycles._start_reviews(session, cfg, review_day) == 1
    cycle = await subs.open_cycle(session, sub)
    assert cycle.seq == 2 and cycle.status == "review"
    assert cycle.starts_on > first.ends_on and len(cycle.dates) == 2
    assert cycle.review_on <= cycle.cutoff_on < cycle.starts_on
    assert rec.buttons() == ["Keep Snack Box", "Edit Snacks", "Change Dates"]
    assert sub.next_review_on is None and sub.step == c.REVIEW

    # 15. Keep Snack Box: the review, then Confirm & Continue.
    assert await say(session, cfg, button="sns:keep", title="Keep Snack Box") == "cycle_review"
    assert rec.buttons() == ["Confirm & Continue", "Edit Items", "Change Dates"]
    # 16. Confirm: the payment link (automatic billing is off).
    assert await say(session, cfg, button="sns:confirm", title="Confirm & Continue") == "payment"
    assert cycle.status == "confirmed" and payments_open(cycle)
    url, label = rec.links()[-1]
    assert url.endswith(f"/snacks/pay/{sub.token}")

    # 17. Paid: Order Confirmed, and its deliveries.
    rec.clear()
    from app.snacks import payments
    assert await payments.mark_paid(session, sub, cycle, cfg, test=True)
    made = await subs.deliveries(session, sub)
    assert [d.number for d in made] == ["SNS-O-2001", "SNS-O-2002", "SNS-O-2003", "SNS-O-2004"]
    assert rec.links()[-1][1] == c.VIEW_ORDER
    assert sub.next_review_on is not None


def payments_open(cycle) -> bool:
    from app.snacks import payments
    return payments.link_open(cycle)


async def test_edit_and_change_dates_send_the_page(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    await cycles._start_reviews(session, cfg, sub.next_review_on)
    assert await say(session, cfg, button="sns:edit", title="Edit Snacks") == "change_link"
    assert rec.links()[-1][0].endswith("?go=box")
    assert await say(session, cfg, button="sns:dates", title="Change Dates") == "change_link"
    assert rec.links()[-1][0].endswith("?go=schedule")
    # The page changes this cycle's box until the cutoff.
    base = f"/dst/snacks/{sub.token}"
    done = client.post(base + "/box", json={"items": [
        {"product_id": "kaju-katli", "pack": "400g", "quantity": 1}]}).json()
    assert done["ok"]
    cycle = await subs.open_cycle(session, sub)
    assert [i["name"] for i in cycle.items] == ["Kaju Katli"] and cycle.box_total == 500


async def test_a_cycle_not_reviewed_is_locked_at_the_cutoff(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    await cycles._start_reviews(session, cfg, sub.next_review_on)
    cycle = await subs.open_cycle(session, sub)
    rec.clear()
    assert await cycles._lock_at_cutoff(session, cfg, cycle.cutoff_on) == 1
    assert cycle.status == "confirmed"
    assert rec.links()[-1][0].endswith(f"/snacks/pay/{sub.token}")
    # After the cutoff day nothing changes.
    assert not cycles.editable(cycle, cycle.cutoff_on + timedelta(days=1))
    # Before it, a change sends the cycle back for confirming: the old link
    # (for the old amount) is closed, and Pay Now comes again on confirming.
    old_total = cycle.total
    done = client.post(f"/dst/snacks/{sub.token}/box", json={"items": [
        {"product_id": "kaju-katli", "pack": "400g", "quantity": 2}]}).json()
    assert done["ok"]
    assert cycle.status == "review" and cycle.payment_status == "not_started"
    assert cycle.total != old_total and not payments_open(cycle)
    page = client.get(f"/dst/snacks/pay/{sub.token}")
    assert 'data-snacks-pay="not_ready"' in page.text
    assert client.post(f"/dst/snacks/{sub.token}/confirm", json={}).json()["ok"]
    assert cycle.status == "confirmed" and payments_open(cycle)


async def test_one_payment_reminder_then_skipped_unpaid(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    await cycles._start_reviews(session, cfg, sub.next_review_on)
    cycle = await subs.open_cycle(session, sub)
    await cycles._lock_at_cutoff(session, cfg, cycle.cutoff_on)
    day_before = cycle.starts_on - timedelta(days=1)
    rec.clear()
    assert await cycles._pay_reminders(session, cfg, day_before) == 1
    assert await cycles._pay_reminders(session, cfg, day_before) == 0     # only once
    assert len(rec.links()) == 1
    # Unpaid on the first delivery day: skipped, the plan carries on.
    assert await cycles._skip_unpaid(session, cfg, cycle.starts_on) == 1
    assert cycle.status == "skipped" and sub.status == "active"
    assert sub.next_review_on is not None
    assert len(await subs.deliveries(session, sub)) == 2      # only the first cycle's


async def test_delivery_updates_tell_the_customer(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    first = (await subs.deliveries(session, sub))[0]
    rec.clear()
    for status in ("preparing", "out", "delivered"):
        assert await ops.set_delivery(session, first, status, cfg, by="ops")
    assert first.status == "delivered" and set(first.status_times) >= {"preparing", "out",
                                                                       "delivered"}
    assert len(rec.bodies()) == 3 and first.number in rec.bodies()[-1]
    with pytest.raises(ops.OpsError):
        await ops.set_delivery(session, first, "preparing", cfg, by="ops")


async def test_pause_resume_and_cancel(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    await say(session, cfg, "Sweet & Snacks")
    await say(session, cfg, button="sns:m:pause", title="Pause Subscription")
    assert await say(session, cfg, button="sns:pause_yes", title="Yes, Pause") == "paused"
    assert sub.status == "paused" and sub.paused_at
    # Paid deliveries still go.
    assert all(d.status == "confirmed" for d in await subs.deliveries(session, sub))
    assert await cycles._start_reviews(session, cfg, sub.created_at.date() + timedelta(days=90)) \
        == 0
    assert await say(session, cfg, button="sns:m:resume", title="Resume") == "resumed"
    assert sub.status == "active" and sub.next_review_on
    await say(session, cfg, button="sns:m:cancel", title="Cancel Subscription")
    assert rec.buttons() == ["Yes, Cancel", "Keep My Plan"]
    assert await say(session, cfg, button="sns:cancel_yes", title="Yes, Cancel") == "cancelled"
    assert sub.status == "cancelled" and sub.cancelled_at and sub.next_review_on is None
    # After a cancel the keyword starts over.
    assert await say(session, cfg, "Sweet & Snacks") == "welcome"


async def test_the_job_does_nothing_when_off(session, rec, kitchen):
    assert await cycles.run(session) == 0


async def test_the_admin_buttons(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    said = await ops.act(session, sub, cfg, "take", by="ops")
    assert sub.with_team and "team" in said
    await ops.act(session, sub, cfg, "handback", by="ops")
    assert not sub.with_team and not sub.needs_team
    await ops.act(session, sub, cfg, "pause", by="ops")
    assert sub.status == "paused"
    with pytest.raises(ops.OpsError):
        await ops.act(session, sub, cfg, "pause", by="ops")
    await ops.act(session, sub, cfg, "resume", by="ops")
    assert sub.status == "active"
    with pytest.raises(ops.OpsError):
        await ops.act(session, sub, cfg, "close", by="ops")
    await ops.act(session, sub, cfg, "cancel", by="ops", note="moving city")
    assert sub.status == "cancelled" and sub.cancel_reason == "moving city"
    assert (await subs.current(session, NUMBER)) is None or \
        (await subs.current(session, NUMBER)).status != "active"
