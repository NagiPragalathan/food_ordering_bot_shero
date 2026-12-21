"""Customers: everyone who has messaged the bot, with Delete, Forget completely
and Push to Zoho.

See services/customer_admin.py for what each action touches.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from functools import partial
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import listing, uploads
from app.admin.deps import redirect, render, require_admin
from app.core.logging import get_logger
from app.db.models import AdminUser, LeadStage
from app.db.session import get_session
from app.core.config import settings
from app.services import crm_sync, customer_admin, customer_detail, customer_import
from app.sft import periods

log = get_logger(__name__)
router = APIRouter(prefix="/customers", tags=["admin"])


PER_PAGE = 25


def _local(when) -> str:
    """A time on the Customers page, in the report time zone (as the CSV)."""
    if when is None:
        return ""
    if when.tzinfo is None:                       # SQLite hands back naive UTC
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(ZoneInfo(settings.report_timezone)).strftime("%d %b, %H:%M")


def date_range(request: Request) -> tuple[periods.Range, str]:
    """The page's dates (?range=, or ?range=custom&from=&to=), in this
    business's timezone (all time by default), and what they mean (?date=)."""
    q = request.query_params
    rng = periods.resolve(q.get("range"), q.get("from"), q.get("to"),
                          tz=settings.report_timezone, default="all")
    return rng, listing.choice(q.get("date"), customer_admin.DATE_BASES, "came")


def _dates(rng: periods.Range, date_by: str, within: list | None = None) -> dict:
    return {"start": rng.start, "end": rng.end, "date": date_by, "within": within}


async def reorder_step(session: AsyncSession, request: Request, rng: periods.Range) -> dict | None:
    """?reorder=<step>: the Dashboard's Reorder funnel step for these dates
    (services/reorder_funnel.py), with its people. None when not asked."""
    raw = (request.query_params.get("reorder") or "").strip()
    if not raw.isdigit():
        return None
    from app.services import reorder_funnel
    rows = await reorder_funnel.counts(session, rng)
    step = int(raw)
    if step >= len(rows):
        return None
    # The funnel keeps ids as text; the filter compares them with the column's own type.
    import uuid
    ids = [uuid.UUID(str(p["id"])) for p in rows[step]["people"]]
    return {"step": step, "stage": rows[step]["stage"], "ids": ids}


async def _within(session: AsyncSession, rng: periods.Range, date_by: str, stage: str | None,
                  reorder: dict | None = None):
    """The people the list is limited to, worked out beforehand: a Reorder
    funnel step's, or for "Reached the stage in these dates" who reached the
    Stage in the dates (the Dashboard funnel's own rule); else None."""
    if reorder is not None:
        return reorder["ids"]
    if date_by != "step":
        return None
    return await customer_admin.reached_in(session, stage, rng.start, rng.end)


@router.get("", name="admin_customers")
async def customers_index(
    request: Request,
    q: str | None = None,
    stage: str | None = None,
    at: str | None = None,
    activity: str | None = None,
    zoho: str | None = None,
    sort: str | None = None,
    page: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    filters = {
        "stage": customer_admin.stage_filter(stage, at),
        "activity": listing.choice(activity, customer_admin.ACTIVITY, "") or None,
        "zoho": listing.choice(zoho, customer_admin.ZOHO_FILTERS, "") or None,
        "origin": listing.choice(request.query_params.get("origin"), customer_admin.ORIGINS, "") or None,
    }
    rng, date_by = date_range(request)
    reorder = await reorder_step(session, request, rng)
    within = await _within(session, rng, date_by, filters["stage"], reorder)
    order = listing.choice(sort, customer_admin.SORTS, "recent")
    total = await customer_admin.count_customers(session, q, **filters, **_dates(rng, date_by, within))
    pager = listing.Page.of(page, PER_PAGE, total, per=request)
    rows = await customer_admin.list_customers(
        session, q, pager.size, verify=True, offset=pager.offset, sort=order, **filters,
        **_dates(rng, date_by, within))
    return render(request, "admin/customers.html", {
        "current_user": current_user,
        "rows": rows,
        "query": q or "",
        "filters": filters,
        "sort": order,
        "page": pager,
        "filtering": bool(q or any(filters.values()) or rng.key != "all" or reorder),
        # A Reorder funnel step from the Dashboard (?reorder=).
        "reorder": reorder,
        # "New this week": the same 7 local days as the Dashboard's "Last 7 days".
        # With dates, every card counts inside them, as the Dashboard does.
        "stats": await customer_admin.customer_stats(
            session, since=periods.resolve("7", tz=settings.report_timezone).start,
            start=rng.start, end=rng.end, origin=filters["origin"]),
        "origin_options": customer_admin.ORIGINS,
        "rng": rng, "date_by": date_by, "date_bases": customer_admin.DATE_BASES,
        "presets": periods.PRESETS,
        "stages": [str(s) for s in LeadStage],
        # The Stage filter as two separate choices: which stage, and how it
        # counts (reached it, as the Dashboard funnel; or sitting at it now).
        "stage_name": (filters["stage"] or "").removeprefix(customer_admin.NOW_PREFIX),
        "stage_at": "now" if (filters["stage"] or "").startswith(customer_admin.NOW_PREFIX) else "reached",
        # (reached, sitting at now) per stage, for the Stage filter's labels.
        "stage_counts": await customer_admin.stage_counts(session, **_dates(rng, date_by, within)),
        "activity_options": customer_admin.ACTIVITY,
        "zoho_options": customer_admin.ZOHO_FILTERS,
        "sort_options": customer_admin.SORTS,
        "url_with": partial(listing.url_with, request),
        "ago": listing.ago,
        "local": _local,
        "zoho_connected": customer_admin.zoho_connected(),
        "unsynced": sum(1 for r in rows if r.needs_push),
        # Upload CSV (services/customer_import.py).
        "country_code": customer_import.default_country_code(),
        "first_message_on": (await customer_import.first_message_on(session))[0],
    })


@router.get("/export.csv", name="admin_customers_export")
async def customers_export(
    request: Request,
    q: str | None = None,
    stage: str | None = None,
    at: str | None = None,
    activity: str | None = None,
    zoho: str | None = None,
    sort: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Everyone the page lists (its search, filters and order), as a CSV."""
    from app.services import customer_export

    filters = {
        "stage": customer_admin.stage_filter(stage, at),
        "activity": listing.choice(activity, customer_admin.ACTIVITY, "") or None,
        "zoho": listing.choice(zoho, customer_admin.ZOHO_FILTERS, "") or None,
        "origin": listing.choice(request.query_params.get("origin"), customer_admin.ORIGINS, "") or None,
    }
    rng, date_by = date_range(request)
    within = await _within(session, rng, date_by, filters["stage"],
                           await reorder_step(session, request, rng))
    text, count = await customer_export.csv_text(
        session, timezone=settings.report_timezone, query=q,
        sort=listing.choice(sort, customer_admin.SORTS, "recent"), **filters,
        **_dates(rng, date_by, within))
    stamp = datetime.now(ZoneInfo(settings.report_timezone)).strftime("%Y-%m-%d")
    log.info("customers_exported", count=count)
    return Response(content=text, media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="customers-{stamp}.csv"'})


@router.post("/import", name="admin_customers_import")
async def import_customers(request: Request, session: AsyncSession = Depends(get_session),
                           current_user: AdminUser = Depends(require_admin)):
    """Customers from an uploaded CSV: New Enquiry, then the nudges."""
    form = await request.form()
    back = str(request.url_for("admin_customers"))
    upload = form.get("file")
    try:
        rows = await uploads.read(upload, customer_import.COLUMNS, required="whatsapp")
    except uploads.UploadError as exc:
        return redirect(back, flash=("error", str(exc)))
    report = await customer_import.import_customers(
        session, rows, country_code=str(form.get("country_code") or ""),
        filename=(getattr(upload, "filename", "") or "")[:80],
        by=current_user.name or current_user.email)
    on, _ = await customer_import.first_message_on(session)
    note = ("" if not report.added else
            " Each gets the New Enquiry message within about 5 minutes (inside the send hours), "
            "then the follow-ups." if on else
            " The New Enquiry nudge is off on the Nudges page, so nothing is sent yet.")
    return redirect(back, flash=("success" if report.added or not report.skipped else "warning",
                                 report.message("customer") + note))


@router.post("/push-all", name="admin_customers_push_all")
async def push_all(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Push every customer on the page that is not fully in Zoho yet."""
    url = str(request.url_for("admin_customers"))
    if not customer_admin.zoho_connected():
        return redirect(url, flash=("error", "Connect Zoho in Settings first."))
    pending = [r.customer
               for r in await customer_admin.list_customers(session, verify=True)
               if r.needs_push]
    if not pending:
        return redirect(url, flash=("success", "Everyone is already in Zoho."))

    failed = []
    for customer in pending:
        if await customer_admin.push_to_zoho(session, customer):
            failed.append(customer.whatsapp_number)
    log.info("admin_customers_push_all", total=len(pending), failed=len(failed),
             by=current_user.email)
    if failed:
        return redirect(url, flash=(
            "warning",
            f"Pushed {len(pending) - len(failed)} of {len(pending)}. Failed: "
            f"{', '.join(failed)} - push them one by one to see why.",
        ))
    return redirect(url, flash=("success", f"Pushed {len(pending)} customer(s) to Zoho."))


@router.get("/{customer_id}/details", name="admin_customer_details")
async def details(
    request: Request,
    customer_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """The detail popup's body (a fragment the page loads into its dialog)."""
    try:
        cid = uuid.UUID(customer_id)
    except ValueError:
        cid = None
    detail = await customer_detail.load(session, cid) if cid else None
    if detail is None:
        return Response("That customer no longer exists.", status_code=404)
    return render(request, "admin/_customer_detail.html", {
        "current_user": current_user, "d": detail, "c": detail.customer,
        "kinds": customer_detail.KINDS, "ago": listing.ago, "local": _local,
        "zoho_connected": customer_admin.zoho_connected(),
        "stages": customer_admin.EDITABLE_STAGES,
    })


def _back(request: Request) -> str:
    """The Customers list the edit came from, with its filters; else the list."""
    referer = request.headers.get("referer") or ""
    base = str(request.url_for("admin_customers"))
    return referer if referer.startswith(base) else base


@router.post("/{customer_id}/edit", name="admin_customer_edit")
async def edit_one(
    request: Request,
    customer_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """The popup's Edit tab: their name and email, typed in by the team. A
    Zoho-linked customer is pushed again so Zoho shows the same."""
    url = _back(request)
    customer = await customer_admin.get(session, customer_id)
    if customer is None:
        return redirect(url, flash=("error", "That customer no longer exists."))
    form = await request.form()
    changes, problem = customer_admin.edit_changes(customer, form)
    if problem:
        return redirect(url, flash=("error", problem))
    if not changes:
        return redirect(url, flash=("warning", "Nothing changed."))
    customer_admin.apply_edit(customer, changes)
    note = ""
    if "lead_stage" in changes:
        # Stamped here first (record_stage), then Zoho / SMO India's CRM, as
        # the bot's own moves; a CRM failure leaves the stage saved here.
        try:
            await crm_sync.advance_stage(customer, LeadStage(changes["lead_stage"]))
        except crm_sync.ZOHO_ERRORS as exc:
            log.error("admin_customer_stage_crm_failed", customer_id=customer_id, error=str(exc))
            note = " Zoho was not updated: Zoho could not be reached. Use Push again to Zoho."
    await session.flush()
    log.info("admin_customer_edit", customer_id=str(customer.id), by=current_user.email,
             fields=sorted(changes))
    who = customer.shown_name or ("+" + customer.whatsapp_number)
    if (not note and changes.keys() - {"lead_stage"} and customer_admin.zoho_connected()
            and (customer.zoho_contact_id or customer.zoho_lead_id)):
        try:
            problems = await customer_admin.push_to_zoho(session, customer)
        except crm_sync.ZOHO_ERRORS as exc:
            log.error("admin_customer_edit_zoho_failed", customer_id=customer_id, error=str(exc))
            problems = ["Zoho could not be reached."]
        note = (" Zoho was not updated: " + " ".join(problems) + " Use Push again to Zoho."
                if problems else " Zoho updated too.")
    return redirect(url, flash=("warning" if note.startswith(" Zoho was not") else "success",
                                f"Saved {who}'s details"
                                + (f" (stage now {customer.lead_stage})" if "lead_stage" in changes
                                   else "") + f".{note}"))


@router.post("/{customer_id}/push", name="admin_customer_push")
async def push_one(
    request: Request,
    customer_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    url = str(request.url_for("admin_customers"))
    if not customer_admin.zoho_connected():
        return redirect(url, flash=("error", "Connect Zoho in Settings first."))
    customer = await customer_admin.get(session, customer_id)
    if customer is None:
        return redirect(url, flash=("error", "That customer no longer exists."))

    problems = await customer_admin.push_to_zoho(session, customer)
    who = customer.name or customer.whatsapp_number
    if problems:
        return redirect(url, flash=("error", f"{who}: " + " ".join(problems)))
    return redirect(url, flash=("success", f"{who} is up to date in Zoho."))


@router.post("/{customer_id}/delete", name="admin_customer_delete")
async def delete_one(
    request: Request,
    customer_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    url = str(request.url_for("admin_customers"))
    customer = await customer_admin.get(session, customer_id)
    if customer is None:
        return redirect(url, flash=("error", "That customer no longer exists."))

    who = customer.name or customer.whatsapp_number
    try:
        removed = await customer_admin.delete_number(session, customer.whatsapp_number)
    except ValueError as exc:
        return redirect(url, flash=("error", f"Not deleted: {exc}"))
    log.info("admin_customer_delete", by=current_user.email)
    return redirect(url, flash=(
        "success",
        f"Deleted {who} with {removed['orders']} order(s){_party_part(removed)} and "
        f"{removed['addresses']} address(es). Their next message starts fresh. "
        "Zoho was not changed.",
    ))


def _party_part(removed: dict) -> str:
    n = removed.get("party_orders") or 0
    return f", {n} party order{'' if n == 1 else 's'}" if n else ""


@router.post("/{customer_id}/forget", name="admin_customer_forget")
async def forget_one(
    request: Request,
    customer_id: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Delete, plus their Zoho Lead/Contact: the bot greets them as new."""
    url = str(request.url_for("admin_customers"))
    if not customer_admin.zoho_connected():
        return redirect(url, flash=("error", "Connect Zoho in Settings first, or use Delete."))
    customer = await customer_admin.get(session, customer_id)
    if customer is None:
        return redirect(url, flash=("error", "That customer no longer exists."))

    who = customer.name or customer.whatsapp_number
    try:
        await customer_admin.can_delete(session, customer.whatsapp_number)
    except ValueError as exc:
        return redirect(url, flash=("error", f"Not forgotten: {exc}"))
    try:
        zoho_records = await customer_admin.forget_in_zoho(customer)
    except crm_sync.ZOHO_ERRORS as exc:
        log.error("admin_customer_forget_failed", customer_id=customer_id, error=str(exc))
        return redirect(url, flash=(
            "error", f"Zoho could not be updated, so nothing was deleted for {who}. "
                     "Try again in a minute."))
    removed = await customer_admin.delete_number(session, customer.whatsapp_number)
    log.info("admin_customer_forget", by=current_user.email)
    return redirect(url, flash=(
        "success",
        f"Forgot {who}: deleted here with {removed['orders']} order(s){_party_part(removed)}, and "
        f"{zoho_records} Lead/Contact record(s) in Zoho (in Zoho's Recycle Bin for 60 days). "
        "Their next message is treated as a brand-new customer.",
    ))
