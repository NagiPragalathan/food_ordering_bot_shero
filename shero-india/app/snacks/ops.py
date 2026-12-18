"""What the team does to Sweet & Snacks from the admin page: a delivery's
status (each one tells the customer, flow image 18), a cycle marked paid by
hand, the chat taken or handed back, a plan paused, resumed or cancelled,
the shop or pay link sent again, a lead closed."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SnackDelivery, SnackSubscription
from app.snacks import content as c
from app.snacks import cycles, flow, payments, rules, sending, subs
from app.snacks.config import SnacksConfig

STEPS = ("confirmed", "preparing", "out", "delivered")


class OpsError(ValueError):
    pass


async def delivery_by_number(session: AsyncSession, number: str) -> SnackDelivery | None:
    return (await session.execute(select(SnackDelivery).where(
        SnackDelivery.number == (number or "").strip().upper()))).scalar_one_or_none()


async def set_delivery(session: AsyncSession, delivery: SnackDelivery, status: str,
                       cfg: SnacksConfig, *, by: str) -> bool:
    """Move a delivery on; the customer is told (being prepared, out for
    delivery, delivered). Returns whether the message went."""
    if status not in c.DELIVERY_STATUSES:
        raise OpsError("Unknown delivery status.")
    if delivery.status == status:
        return False
    if delivery.status in ("delivered", "cancelled") and status != "confirmed":
        raise OpsError(f"{delivery.number} is already {c.DELIVERY_STATUSES[delivery.status].lower()}.")
    sub = await session.get(SnackSubscription, delivery.subscription_id)
    before = delivery.status
    delivery.status = status
    times = dict(delivery.status_times or {})
    times[status] = subs.now().isoformat()
    delivery.status_times = times
    await subs.event(session, sub, "delivery",
                     f"{delivery.number}: {c.DELIVERY_STATUSES[before]} → "
                     f"{c.DELIVERY_STATUSES[status]} (by {by})",
                     data={"delivery": delivery.number, "to": status})
    told = False
    if status in ("preparing", "out", "delivered"):
        told = await sending.update(session, sub, cfg, status,
                                    c.say(cfg, status, order=delivery.number),
                                    values={"number": delivery.number})
    await _after_delivery(session, sub)
    return told


async def _after_delivery(session: AsyncSession, sub: SnackSubscription) -> None:
    rows = await subs.deliveries(session, sub)
    pending = [d for d in rows if d.status not in ("delivered", "cancelled")]
    sub.next_delivery_on = min((d.deliver_on for d in pending), default=None)
    if sub.kind == c.ONE_TIME and rows and not pending and sub.status == "active":
        sub.status = "completed"
        sub.closed_at = subs.now()
        sub.closed_reason = "Delivered"
        sub.step = c.DONE


async def mark_paid(session: AsyncSession, sub: SnackSubscription, cfg: SnacksConfig, *,
                    by: str) -> bool:
    cycle = await subs.open_cycle(session, sub)
    if cycle is None:
        raise OpsError("Nothing is waiting for payment.")
    if cycle.status != "confirmed":
        await cycles.price(session, sub, cycle, cfg)
        if cycle.total <= 0:
            raise OpsError("This cycle's box is empty.")
    return await payments.mark_paid(session, sub, cycle, cfg, by=by)


async def act(session: AsyncSession, sub: SnackSubscription, cfg: SnacksConfig, action: str, *,
              by: str, note: str = "") -> str:
    """One admin button on a subscription; returns the flash message."""
    if action == "take":
        sub.with_team = True
        await subs.need_team(session, sub, note or f"Taken by {by}")
        return "The chat is with the team: the bot stays quiet."
    if action == "handback":
        sub.with_team = False
        await subs.resolve(session, sub, note or "handed back to the bot", by=by)
        return "Handed back to the bot."
    if action == "resolve":
        await subs.resolve(session, sub, note or "done", by=by)
        return "Task closed."
    if action == "pause":
        if await flow.pause(session, sub, cfg, by=by) != "paused":
            raise OpsError("Only an active plan can be paused.")
        await _tell(session, sub, c.say(cfg, "paused", number=sub.number), "paused")
        return f"{sub.number} paused."
    if action == "resume":
        if await flow.resume(session, sub, cfg, by=by) != "resumed":
            raise OpsError("Only a paused plan can be resumed.")
        return f"{sub.number} resumed: its next review is {rules.day(sub.next_review_on)}."
    if action == "cancel":
        if await flow.cancel(session, sub, cfg, by=by, reason=note) != "cancelled":
            raise OpsError("This plan can't be cancelled.")
        return f"{sub.number} cancelled. Paid deliveries still go."
    if action == "close":
        if sub.status != "lead":
            raise OpsError("Only a lead that never paid can be closed; cancel a plan instead.")
        await subs.close(session, sub, note or "closed by the team", by=by)
        return f"{sub.number} closed."
    if action == "reopen":
        if sub.closed_at is None or sub.status not in ("closed", "lead"):
            raise OpsError("Only a closed lead can be opened again.")
        sub.closed_at, sub.closed_reason, sub.status = None, None, "lead"
        await subs.event(session, sub, "change", f"Opened again by {by}")
        return f"{sub.number} is open again."
    if action == "link":
        sent = await sending.shop_link(session, sub, cfg,
                                       c.say(cfg, "shop_again", first=subs.first(sub)),
                                       what="shop_again")
        return "Snack shop link sent." if sent else _not_told()
    if action == "pay_again":
        cycle = await subs.open_cycle(session, sub)
        if cycle is None or cycle.status != "confirmed":
            raise OpsError("Nothing is waiting for payment.")
        sent = await payments.request(session, sub, cycle, cfg, key="pay_again")
        return "Pay Now sent again." if sent else _not_told()
    if action == "remind":
        cycle = await subs.open_cycle(session, sub)
        if cycle is None or cycle.status != "review":
            raise OpsError("No cycle is waiting for review.")
        sent = await cycles.remind(session, sub, cycle, cfg)
        return "Review reminder sent." if sent else _not_told()
    if action == "mark_paid":
        if await mark_paid(session, sub, cfg, by=by):
            return "Marked paid: its deliveries are made and the customer told."
        return "It was already paid."
    raise OpsError("Unknown action.")


async def _tell(session, sub: SnackSubscription, body: str, what: str) -> None:
    if sending.in_window(sub):
        await sending.text(session, sub, body, what=what)


def _not_told() -> str:
    return ("Not sent: WhatsApp only delivers the bot's own words within 24 hours of their "
            "last message; after that it needs a template (Nudges tab). The timeline says why.")
