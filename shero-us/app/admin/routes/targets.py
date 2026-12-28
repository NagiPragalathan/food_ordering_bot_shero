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
from app.services import kpi_rates, targets
from app.services.settings_store import save_many

log = get_logger(__name__)
router = APIRouter(prefix="/targets", tags=["admin"])

def today() -> date:
    """Today in the Dashboard's order days: US Eastern for SMO US (its orders
    count on the delivery day there), the business's own time elsewhere."""
    from app.core import tenants
    from app.core.config import settings
    tz = "America/New_York" if tenants.current().key == tenants.US.key else settings.report_timezone
    return datetime.now(ZoneInfo(tz)).date()


def card(saved: dict | None = None, now: date | None = None) -> dict:
    """The card's rows: the months offered, each with what is saved (SFT
    passes its own months and day)."""
    saved = targets.parse() if saved is None else saved
    this_month = (now or today()).strftime("%Y-%m")
    # A short list (owner, 18 Dec 2026: Nov and Dec typed in were never saved,
    # the Save button sat under 13 months): three back, this one, three ahead.
    shown = targets.form_months(now or today(), back=3, ahead=3)
    # A month saved outside the offered ones is kept, and shown too.
    months = sorted(set(shown) | set(saved))
    return {"rows": [{"month": m,
                      "label": date(int(m[:4]), int(m[5:]), 1).strftime("%b %Y"),
                      "orders": "" if saved.get(m, {}).get("orders") is None else saved[m]["orders"],
                      "revenue": "" if saved.get(m, {}).get("revenue") is None else saved[m]["revenue"],
                      "current": m == this_month}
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


# --- KPI targets: new customer conversion % and repeat rate % ----------------------------------
def kpi_card() -> dict:
    """The Settings page's KPI targets card: one row per dashboard this
    business has, with its saved (or the review's) targets."""
    saved = kpi_rates.targets()
    return {"rows": [{"key": board, "name": kpi_rates.DASHBOARDS[board],
                      "conversion": _shown(saved[board]["conversion"]),
                      "repeat": _shown(saved[board]["repeat"]),
                      # SFT sells a course once: no repeat rate.
                      "has_repeat": board != "sft"}
                     for board in kpi_rates.dashboards()]}


def _shown(value) -> str:
    return "" if value is None else ("%g" % float(value))


@router.post("/kpi", name="admin_kpi_targets_save")
async def save_kpi_targets(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    chosen, bad = kpi_rates.read_form(await request.form())
    back = str(request.url_for("admin_settings")) + "#kpi-targets"
    if bad:
        return redirect(back, flash=("error", "Targets are percentages from 0 to 100. Check: " + ", ".join(bad)))
    await save_many(session, {kpi_rates.KEY: kpi_rates.dump(chosen)}, updated_by=current_user.email,
                    allow_blank={kpi_rates.KEY})
    log.info("kpi_targets_saved", targets=chosen, by=current_user.email)
    return redirect(back, flash=("success", "KPI targets saved."))
