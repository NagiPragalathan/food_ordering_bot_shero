"""Monthly targets: the Settings page's card that the Dashboard's Target vs
achievement compares with (services/targets.py). Saves DASHBOARD_TARGETS."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.deps import redirect, require_admin
from app.core.logging import get_logger
from app.db.models import AdminUser
from app.db.session import get_session
from app.services import targets
from app.services.settings_store import save_many

log = get_logger(__name__)
router = APIRouter(prefix="/targets", tags=["admin"])

# The Dashboard's order days are US Eastern, so its months are too.
TZ = ZoneInfo("America/New_York")


def today() -> date:
    return datetime.now(TZ).date()


def card() -> dict:
    """The card's rows: the months offered, each with what is saved."""
    saved = targets.parse()
    shown = targets.form_months(today())
    # A month saved outside the offered ones is kept, and shown too.
    months = sorted(set(shown) | set(saved))
    return {"rows": [{"month": m,
                      "label": date(int(m[:4]), int(m[5:]), 1).strftime("%b %Y"),
                      "orders": "" if saved.get(m, {}).get("orders") is None else saved[m]["orders"],
                      "revenue": "" if saved.get(m, {}).get("revenue") is None else saved[m]["revenue"],
                      "current": m == today().strftime("%Y-%m")}
                     for m in months],
            "set": len(saved)}


def _back(request: Request) -> str:
    return str(request.url_for("admin_settings")) + "#targets"


@router.post("", name="admin_targets_save")
async def save_targets(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    form = await request.form()
    months, bad = targets.read_form([str(v) for v in form.getlist("month")],
                                    [str(v) for v in form.getlist("orders")],
                                    [str(v) for v in form.getlist("revenue")])
    if bad:
        return redirect(_back(request), flash=("error", "Targets must be whole orders and an amount "
                                                        "of 0 or more. Check: " + ", ".join(bad)))
    await save_many(session, {targets.KEY: targets.dump(months)}, updated_by=current_user.email,
                    allow_blank={targets.KEY})
    log.info("targets_saved", months=len(months), by=current_user.email)
    return redirect(_back(request), flash=("success", f"Targets saved for {len(months)} month(s)."
                                           if months else "Targets cleared."))
