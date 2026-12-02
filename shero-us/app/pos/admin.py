"""The dashboard's Shero POS page: /dst/admin/pos (SMO India only).

The key the POS sends (made here, shown once), whether POS mode is on (the
switch is on the Settings page), the stores the POS has told us about, the
sync log of every call it made, and the calls we make to it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.deps import redirect, render, require_admin
from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import AdminUser, Outlet
from app.db.models.pos import PosCall, PosStore, PosStoreItem
from app.db.session import get_session
from app.pos import POS_ADDRESS, keys
from app.pos import outbound as pos_outbound
from app.pos.checks import DAYS

log = get_logger(__name__)
router = APIRouter(prefix="/pos", tags=["admin"])

ENDPOINTS = ("menu", "item-status", "store-status", "store-operating-hours", "order-status")
SHORT_DAYS = {short: name[:3].title() for name, short in DAYS.items()}


def _here(request: Request) -> str:
    return str(request.url_for("admin_pos"))


@router.get("", name="admin_pos")
async def pos_page(request: Request, session: AsyncSession = Depends(get_session),
                   current_user: AdminUser = Depends(require_admin)):
    if tenants.current() != tenants.DST:
        return redirect(str(request.url_for("admin_dashboard")))
    return await _page(request, session, current_user)


@router.post("/key/{action}", name="admin_pos_key")
async def pos_key(request: Request, action: str, session: AsyncSession = Depends(get_session),
                  current_user: AdminUser = Depends(require_admin)):
    if tenants.current() != tenants.DST:
        return redirect(str(request.url_for("admin_dashboard")))
    if action == "off":
        await keys.switch_off(session, current_user.email)
        log.info("pos_key_switched_off", by=current_user.email)
        return redirect(_here(request), flash=("success", "Switched off: the POS's key no longer "
                                                          "works, and every call answers 503."))
    if action != "generate":
        return redirect(_here(request), flash=("error", f"Unknown action '{action}'."))
    key = await keys.generate(session, current_user.email)
    log.info("pos_key_generated", by=current_user.email)
    return await _page(request, session, current_user, new_key=key)


@router.post("/outbox/{action}", name="admin_pos_outbox")
async def pos_outbox(request: Request, action: str, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """Send what is waiting now, or put the refused calls back in the queue."""
    url = _here(request) + "#pos-outbox"
    if tenants.current() != tenants.DST:
        return redirect(str(request.url_for("admin_dashboard")))
    if action == "retry":
        count = await pos_outbound.retry_failed(session)
        log.info("pos_outbox_retry", count=count, by=current_user.email)
        return redirect(url, flash=("success", f"{count} call(s) back in the queue; they go within a minute."))
    if action != "send":
        return redirect(url, flash=("error", f"Unknown action '{action}'."))
    if not pos_outbound.connected():
        return redirect(url, flash=("error", "Set the POS address and token on the Settings page first."))
    counts = await pos_outbound.flush(session)
    return redirect(url, flash=("success", f"Sent {counts['sent']}, to try again {counts['retry']}, "
                                           f"refused {counts['failed']}."))


def _local(moment: datetime | None, zone: ZoneInfo) -> str:
    """A stored moment in the business's time (SQLite hands it back without a zone: UTC)."""
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(zone).strftime("%d %b, %I:%M:%S %p")


def hours_text(week: dict | None) -> str:
    """{"mon": [["11:00", "15:00"]], ...} as "Mon 11:00-15:00 · Tue closed ..."."""
    if not week:
        return ""
    parts = []
    for short, label in SHORT_DAYS.items():
        slots = week.get(short) or []
        parts.append(f"{label} " + (", ".join(f"{a}-{b}" for a, b in slots) if slots else "closed"))
    return " · ".join(parts)


async def _page(request: Request, session: AsyncSession, current_user: AdminUser, *,
                new_key: str | None = None):
    counts = (select(PosStoreItem.store_id,
                     func.count().label("n_items"),
                     func.sum(case((PosStoreItem.offered, 1), else_=0)).label("n_offered"),
                     func.sum(case(((PosStoreItem.offered & PosStoreItem.in_stock), 1),
                                   else_=0)).label("n_in_stock"),
                     func.sum(case((PosStoreItem.menu_item_id.is_not(None), 1),
                                   else_=0)).label("n_matched"))
              .group_by(PosStoreItem.store_id).subquery())
    rows = (await session.execute(
        select(PosStore, Outlet.name, Outlet.is_active, counts.c.n_items, counts.c.n_offered,
               counts.c.n_in_stock, counts.c.n_matched)
        .join(Outlet, Outlet.id == PosStore.outlet_id)
        .outerjoin(counts, counts.c.store_id == PosStore.id)
        .order_by(PosStore.store_code))).all()
    stores = [{"store": store, "kitchen": name, "kitchen_active": active,
               "items": int(items or 0), "offered": int(offered or 0),
               "in_stock": int(in_stock or 0), "matched": int(matched or 0),
               "hours": hours_text(store.operating_hours)}
              for store, name, active, items, offered, in_stock, matched in rows]
    calls = (await session.execute(
        select(PosCall).order_by(PosCall.at.desc()).limit(50))).scalars().all()
    totals = dict((await session.execute(
        select(PosCall.endpoint, func.count()).group_by(PosCall.endpoint))).all())
    failed = int(await session.scalar(
        select(func.count()).select_from(PosCall).where(PosCall.http_status >= 400)) or 0)
    active = int(await session.scalar(
        select(func.count()).select_from(Outlet).where(Outlet.is_active.is_(True))) or 0)
    zone = ZoneInfo(settings.default_timezone)
    return render(request, "admin/pos.html", {
        "current_user": current_user, "key": await keys.load(session), "new_key": new_key,
        "address": POS_ADDRESS, "endpoints": ENDPOINTS, "stores": stores, "calls": calls,
        "totals": totals, "failed": failed, "active_kitchens": active,
        "local": lambda moment: _local(moment, zone),
        "pos_mode": settings.pos_sync_on,
        "outbox": await pos_outbound.status(session, limit=50),
    })

