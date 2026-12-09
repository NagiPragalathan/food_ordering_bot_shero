"""The team's notifications: the bell in every page's header, and its page.

Each business has its own (services/notify.py): Orders for SMO US and for
SMO India, Shero Food Training, Party Orders. Reading and marking read, and
"Browser alerts": this browser's switch for one business's notifications as
push (services/push.py). Nothing here messages a customer.
"""

from __future__ import annotations

from urllib.parse import urlencode

from pathlib import Path

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.deps import redirect, render, require_admin
from app.core import alerts
from app.db.models import AdminUser
from app.db.session import get_session
from app.services import notify, push

router = APIRouter(prefix="/notifications", tags=["admin"])
# The push service worker, at the business's root so the whole dashboard is
# in its scope (/push-sw.js, /dst/push-sw.js). No sign-in: it holds no data.
public_router = APIRouter(tags=["admin"])
WORKER = Path(__file__).resolve().parents[2] / "static" / "admin" / "push-sw.js"


@public_router.get("/push-sw.js", include_in_schema=False)
async def worker() -> FileResponse:
    return FileResponse(WORKER, media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


def _page(request: Request, area: str, kind: str = "", show: str = "") -> str:
    query = {"area": area, **({"kind": kind} if kind else {}), **({"show": show} if show else {})}
    return f"{request.url_for('admin_notifications')}?{urlencode(query)}"


def _switchable(area: str) -> dict[str, str]:
    """The bells this page may switch between: Party Orders' page only its
    own, the dashboard's never Party Orders' (a dashboard of its own)."""
    mine = notify.areas()
    if area == alerts.PARTY:
        return {alerts.PARTY: mine[alerts.PARTY]}
    return {key: name for key, name in mine.items() if key != alerts.PARTY}


@router.get("", name="admin_notifications")
async def page(request: Request, area: str = "", kind: str = "", show: str = "unread",
               session: AsyncSession = Depends(get_session),
               current_user: AdminUser = Depends(require_admin)):
    area = notify.area(area)
    kind = kind if kind in alerts.SHOWN_KINDS else ""
    show = "all" if show == "all" else "unread"
    rows, by_kind = await notify.listing(session, area, kind=kind, show=show)
    root = request.scope.get("root_path", "")
    extra = {}
    if area == alerts.SFT:
        # Its own layout (admin/sft/base.html), which shows SFT's mode.
        from app.sft import config as sft_config

        extra = {"cfg": await sft_config.load(session), "tab": "notifications"}
    if area == alerts.PARTY:
        # Its own layout (admin/party/base.html), which shows its mode.
        from app.admin.deps import whatsapp_channel
        from app.party import config as party_config
        from app.party import content as party_content
        extra = {"cfg": await party_config.load(session), "tab": "notifications",
                 "party_name": party_content.title(), "channel": whatsapp_channel()}
    template = {alerts.SFT: "admin/sft/notifications.html",
                alerts.PARTY: "admin/party/notifications.html"}.get(area, "admin/notifications.html")
    return render(request, template, {
        **extra,
        "current_user": current_user, "area": area, "areas": _switchable(area),
        "area_name": alerts.AREAS[area], "kind": kind, "show": show, "kinds": alerts.SHOWN_KINDS,
        "rows": rows, "by_kind": by_kind, "unread_total": sum(by_kind.values()),
        "root": root, "page_size": notify.PAGE,
        "bell_area": area, "push_ready": push.ready(), "push_key": push.public_key(),
    })


@router.get("/count", name="admin_notifications_count")
async def count(area: str = "", session: AsyncSession = Depends(get_session),
                current_user: AdminUser = Depends(require_admin)) -> dict:
    """The bell's number (asked by admin/_bell.html once a minute). A read
    only: saving is the scheduler's (notify.flush, every 20 seconds)."""
    return await notify.unread(session, notify.area(area))


@router.post("/read", name="admin_notifications_read")
async def read(request: Request, area: str = Form(""), one: str = Form(""),
               kind: str = Form(""), show: str = Form(""), go: str = Form(""),
               session: AsyncSession = Depends(get_session),
               current_user: AdminUser = Depends(require_admin)):
    """Mark one read (and open what it is about, with `go`), or all shown."""
    area = notify.area(area)
    done = await notify.mark_read(session, area, current_user.name or current_user.email,
                                  one=one, kind="" if one else kind)
    if one and go.startswith("/admin") and "//" not in go and "\\" not in go:
        return redirect(request.scope.get("root_path", "") + go)
    back = _page(request, area, kind, show)
    if one:
        return redirect(back)
    return redirect(back, flash=("success", f"{done} marked as read."))


# --- browser alerts (push) -----------------------------------------------------------------
def _push_on() -> None:
    if not push.ready():
        raise HTTPException(503, "Browser alerts are not set up on this server yet.")


@router.post("/push/state", name="admin_push_state")
async def push_state(area: str = Body(""), endpoint: str = Body(""),
                     session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)) -> dict:
    """Is this browser getting this business's notifications."""
    return await push.state(session, notify.area(area), endpoint)


@router.post("/push/subscribe", name="admin_push_subscribe")
async def push_subscribe(area: str = Body(""), subscription: dict = Body(...),
                         urgent_only: bool = Body(False),
                         session: AsyncSession = Depends(get_session),
                         current_user: AdminUser = Depends(require_admin)) -> dict:
    _push_on()
    problem = await push.subscribe(session, notify.area(area),
                                   current_user.name or current_user.email, subscription,
                                   urgent_only=urgent_only)
    if problem:
        raise HTTPException(422, problem)
    return {"on": True, "urgent_only": urgent_only}


@router.post("/push/unsubscribe", name="admin_push_unsubscribe")
async def push_unsubscribe(area: str = Body(""), endpoint: str = Body(""),
                           session: AsyncSession = Depends(get_session),
                           current_user: AdminUser = Depends(require_admin)) -> dict:
    await push.unsubscribe(session, notify.area(area), endpoint)
    return {"on": False}

