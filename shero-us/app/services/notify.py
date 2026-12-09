"""The team's notifications: saving what core/alerts.py queued, and what the
dashboard's bell and Notifications page read.

    flush()                    save the queue, each entry in its own business's database
    unread(session, area)      the bell's number
    listing(session, area...)  the page
    mark_read(...)             one, or everything shown

The same thing happening again while its notification is unread (the same
event about the same order or lead) adds to that notification's count, so a
job failing every five minutes is one line that says "x12", not twelve.
Read notifications older than KEEP_DAYS are removed as new ones are saved.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import alerts, tenants
from app.core.logging import get_logger
from app.db.models.notification import Notification
from app.db.session import session_scope

log = get_logger(__name__)

KEEP_DAYS = 30
PAGE = 100
MAX_TRIES = 3
HOOK_SECONDS = 30
# Called after each business's save with (tenant, the new notifications'
# entries): services/push.py adds the browser push here.
AFTER_SAVE: list = []


def areas() -> dict[str, str]:
    """The bells the business being served has: SMO US has Orders, Shero
    Food Training and Party Orders; SMO India has Orders (its Party Orders
    run on india.shero.in)."""
    found = {alerts.SMO: alerts.AREAS[alerts.SMO]}
    if tenants.current().is_default:
        found[alerts.SFT] = alerts.AREAS[alerts.SFT]
        if alerts.HAS_PARTY:
            found[alerts.PARTY] = alerts.AREAS[alerts.PARTY]
    return found


def area(value: str | None) -> str:
    """A valid area for this business (its first when `value` is not one)."""
    mine = areas()
    return value if value in mine else next(iter(mine))


def link_for(entry: dict) -> str | None:
    """The admin page that shows what the notification is about."""
    if entry["area"] == alerts.SFT:
        return f"/admin/sft/leads/{quote(entry['lead'])}" if entry.get("lead") else "/admin/sft?tab=leads"
    if entry["event"] == "handed_over_to_agent":
        # No page per customer, and no phone number in a notification: the
        # list, most recently active first, has them at the top.
        return "/admin/customers"
    if not entry.get("order"):
        return None
    # A party order's page, or an everyday order's (the party app has both).
    page = "/admin/party" if entry["event"].startswith("party_") else "/admin/orders"
    return f"{page}?q={quote(entry['order'])}"


async def save(session: AsyncSession, entry: dict, times: int = 1) -> bool:
    """One queued entry (that happened `times` times): added to its unread
    notification, or a new one. True when it is new. The count is added in
    the database, so nothing is lost if two saves ever overlap."""
    changes = {"count": Notification.count + times, "last_at": entry["at"],
               "updated_at": entry["at"]}
    if entry["detail"]:
        changes["detail"] = entry["detail"]
    if entry["level"] == "urgent":
        changes["level"] = "urgent"
    again = await session.execute(
        update(Notification).where(Notification.area == entry["area"],
                                   Notification.ref == entry["ref"],
                                   Notification.read_at.is_(None))
        .values(**changes).execution_options(synchronize_session=False))
    if again.rowcount:
        return False
    session.add(Notification(area=entry["area"], kind=entry["kind"], level=entry["level"],
                             event=entry["event"], ref=entry["ref"], title=entry["title"],
                             detail=entry["detail"], link=link_for(entry), count=times,
                             last_at=entry["at"]))
    await session.flush()
    return True


def _waiting() -> dict[str, dict[tuple[str, str], list]]:
    """The queue, emptied: per business, each (area, ref) once with how many
    times it happened. A burst of one error (Gallabox down: hundreds of
    lines) is then one short write, not hundreds."""
    found: dict[str, dict[tuple[str, str], list]] = {}
    while alerts.QUEUE:
        entry = alerts.QUEUE.popleft()
        slots = found.setdefault(entry["tenant"], {})
        slot = slots.get((entry["area"], entry["ref"]))
        if slot is None:
            slots[(entry["area"], entry["ref"])] = [dict(entry), entry.get("times", 1)]
            continue
        first = slot[0]
        first["at"] = entry["at"]
        if entry["detail"]:
            first["detail"] = entry["detail"]
        if entry["level"] == "urgent":
            first["level"] = "urgent"
        first["tries"] = max(first.get("tries", 0), entry.get("tries", 0))
        slot[1] += entry.get("times", 1)
    return found


async def flush() -> int:
    """Save everything queued, each entry in its own business's database;
    returns how many log lines that was. Run every few seconds by the
    scheduler, and by nothing else: one writer, so two saves never overlap.
    Never raises. What could not be saved (the database busy) goes back in
    the queue, up to MAX_TRIES times."""
    saved = 0
    for key, entries in _waiting().items():
        tenant = tenants.by_key(key)
        if tenant is None:
            continue
        fresh: list[dict] = []
        try:
            with tenants.use(tenant):
                async with session_scope() as session:
                    for entry, times in entries.values():
                        if await save(session, entry, times):
                            fresh.append(entry)
                    await session.execute(delete(Notification).where(
                        Notification.read_at.is_not(None),
                        Notification.read_at < datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)))
        except Exception as exc:  # noqa: BLE001 - the bell must never break a job
            again = [{**entry, "times": times, "tries": entry.get("tries", 0) + 1}
                     for entry, times in entries.values() if entry.get("tries", 0) + 1 < MAX_TRIES]
            alerts.QUEUE.extend(again)
            log.warning("notification_save_failed", business=key, kept=len(again),
                        lost=len(entries) - len(again), error=str(exc)[:200])
            continue
        saved += sum(times for _entry, times in entries.values())
        for hook in AFTER_SAVE:
            try:
                # A time limit: a slow push service must not hold up the next save.
                await asyncio.wait_for(hook(tenant, fresh), HOOK_SECONDS)
            except Exception as exc:  # noqa: BLE001 - a hook (browser push) never breaks the bell
                log.warning("notification_hook_failed", why=type(exc).__name__,
                            error=str(exc)[:200])
    return saved


async def unread(session: AsyncSession, of: str) -> dict:
    """The bell: how many unread, and whether any is urgent."""
    rows = (await session.execute(
        select(Notification.level, func.count()).where(
            Notification.area == of, Notification.read_at.is_(None),
            Notification.kind.in_(list(alerts.SHOWN_KINDS)))
        .group_by(Notification.level))).all()
    counts = {level: number for level, number in rows}
    return {"unread": sum(counts.values()), "urgent": counts.get("urgent", 0)}


async def listing(session: AsyncSession, of: str, *, kind: str = "", show: str = "unread"):
    """The page's rows (newest first), and the unread number of each kind."""
    query = select(Notification).where(Notification.area == of,
                                       Notification.kind.in_(list(alerts.SHOWN_KINDS)))
    if kind in alerts.SHOWN_KINDS:
        query = query.where(Notification.kind == kind)
    if show != "all":
        query = query.where(Notification.read_at.is_(None))
    rows = (await session.execute(query.order_by(Notification.last_at.desc()).limit(PAGE))
            ).scalars().all()
    by_kind = dict((await session.execute(
        select(Notification.kind, func.count()).where(
            Notification.area == of, Notification.read_at.is_(None),
            Notification.kind.in_(list(alerts.SHOWN_KINDS)))
        .group_by(Notification.kind))).all())
    return rows, by_kind


async def mark_read(session: AsyncSession, of: str, by: str, *, one: str = "",
                    kind: str = "") -> int:
    """One notification (its id), or every unread one of the area (of `kind`,
    when the page is showing one kind)."""
    query = update(Notification).where(Notification.area == of, Notification.read_at.is_(None))
    if one:
        import uuid

        try:
            query = query.where(Notification.id == uuid.UUID(one))
        except ValueError:
            return 0
    elif kind in alerts.SHOWN_KINDS:
        query = query.where(Notification.kind == kind)
    else:
        # "Mark all as read" is all the page shows: the technical ones are not its.
        query = query.where(Notification.kind.in_(list(alerts.SHOWN_KINDS)))
    done = await session.execute(query.values(read_at=datetime.now(timezone.utc), read_by=by[:120]))
    return done.rowcount or 0


async def system_errors(session: AsyncSession, *, include_read: bool = False,
                        limit: int = 100) -> list[dict]:
    """The bot's own errors (every area), newest first: for the developers,
    through the MCP connector. Never shown on the dashboard."""
    query = select(Notification).where(Notification.kind == alerts.SYSTEM)
    if not include_read:
        query = query.where(Notification.read_at.is_(None))
    rows = (await session.execute(query.order_by(Notification.last_at.desc()).limit(limit))
            ).scalars().all()
    return [{"area": alerts.AREAS.get(r.area, r.area), "event": r.event, "title": r.title,
             "detail": r.detail, "times": r.count, "urgent": r.level == "urgent",
             "first_at": r.created_at.isoformat() if r.created_at else None,
             "last_at": r.last_at.isoformat() if r.last_at else None,
             "read": r.read_at is not None} for r in rows]
