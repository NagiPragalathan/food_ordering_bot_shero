"""Nudges: the targeting rules by stage, the No / Later / No response
sequences, the messages they send, and who got what. The run itself is in
services/nudges/runner.py.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone
from functools import partial
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import csv_safe
from app.admin import listing
from app.admin.deps import redirect, render, require_admin
from app.core.exceptions import ConfigurationError, IntegrationError
from app.core.logging import get_logger
from app.db.models import AdminUser, Customer, NudgeBucket, NudgeLead, NudgeSend
from app.db.session import get_session
from app.services.nudges import config, crm, messages, report, sent_log
from app.sft import periods
from app.services.nudges.config import BUCKETS, BUTTONS, STAGES, Message, NudgeConfigError

log = get_logger(__name__)
router = APIRouter(prefix="/nudges", tags=["admin"])

TABS = {"rules": "Targeting Rules", "sequence": "Retargeting Sequence", "messages": "Messages",
        "leads": "Leads", "sent": "Sent messages", "report": "Report"}
BUCKET_NAMES = {**BUCKETS, NudgeBucket.DEAD: "Dead Lead"}
PAGE_SIZE = 100


def _url(request: Request, tab: str, **query) -> str:
    params = urlencode({"tab": tab, **{k: v for k, v in query.items() if v}})
    return f"{request.url_for('admin_nudges')}?{params}"


def _local(cfg: config.NudgeSettings, when: datetime | None) -> str:
    if when is None:
        return ""
    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)   # SQLite: naive UTC
    return when.astimezone(ZoneInfo(cfg.timezone)).strftime("%d %b, %I:%M %p")


def _when(cfg: config.NudgeSettings, stamp: str | None) -> str:
    try:
        return _local(cfg, datetime.fromisoformat(stamp)) if stamp else ""
    except ValueError:
        return ""


def _int(value, default: int | None = None) -> int | None:
    text = str(value or "").strip()
    try:
        return int(text) if text else default
    except ValueError:
        raise NudgeConfigError(f"{text!r} is not a whole number") from None


def _in_use(cfg: config.NudgeSettings) -> set[str]:
    """Messages a rule or sequence that is on would send."""
    used = {r.message for r in cfg.rules if r.active and r.message}
    for seq in cfg.sequences.values():
        if seq.active:
            used |= {n for n in (seq.first_message, seq.follow_up_message) if n}
    if cfg.party.active:
        used |= {n for n in (cfg.party.message, cfg.party.reminder) if n}
    if cfg.repeat.active:
        used |= {n for n in cfg.repeat.messages if n}
    return used


@router.get("", name="admin_nudges")
async def nudges_page(request: Request, tab: str = "rules", stage: str | None = None,
                      bucket: str | None = None, page: int | str | None = None,
                      fresh: bool = False, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    tab = tab if tab in TABS else "rules"
    cfg = await config.load(session)
    statuses = await messages.statuses(fresh=fresh)
    # Not approved yet (or refused): the page counts them, and warns when a
    # rule that is on would send one.
    zoho = await crm.setup_status(session)
    waiting = [m.name for m in cfg.messages
               if statuses is not None and statuses.get(m.name) != "approved"]
    context = {"current_user": current_user, "tab": tab, "tabs": TABS, "cfg": cfg,
               "statuses": statuses, "stages": STAGES, "buckets": BUCKETS,
               "bucket_names": BUCKET_NAMES, "preview": messages.preview, "buttons": BUTTONS,
               "hours": range(0, 25), "waiting": waiting,
               "blocked": sorted(_in_use(cfg) & set(waiting)),
               "zoho": zoho, "zoho_checked": _when(cfg, zoho.get("checked_at")),
               # A business without Zoho (DST India) is offered no Zoho sync.
               "zoho_in_use": crm.in_use(),
               "zoho_stages": list(crm.STAGES.values()), "local": lambda when: _local(cfg, when),
               # What a message fills in beyond the first name (SMO India's dish, slot...).
               "fields_of": config.fields_of, "field_names": config.FIELDS,
               "repeat_stages": config.REPEAT_STAGES}
    if tab == "messages":
        context["addable"] = await messages.addable({m.name for m in cfg.messages})
    if tab == "leads":
        context.update(await _leads(session, cfg, stage=stage, bucket=bucket, page=page))
        context["url_with"] = partial(listing.url_with, request)
    if tab == "sent":
        context.update(await _sent(request, session, cfg, page))
        context["url_with"] = partial(listing.url_with, request)
    if tab == "report":
        rng = _report_range(request, cfg)
        by = _report_by(request)
        rows = await report.build(session, rng.start, rng.end, by)
        context.update({"report_rows": rows, "report_total": report.total(rows), "rng": rng,
                        "presets": periods.PRESETS, "by": by, "report_bases": report.BASES,
                        "report_query": urlencode({**rng.query(), "by": by})})
    return render(request, "admin/nudges.html", context)


def _report_by(request: Request) -> str:
    """What the Report tab's dates read: "sent" (default) or "lead" (came in)."""
    by = request.query_params.get("by")
    return by if by in report.BASES else "sent"


def _report_range(request: Request, cfg: config.NudgeSettings) -> periods.Range:
    """The Report tab's dates: a preset (?range=30) or From/To, in the
    business's own timezone. Last 30 days when nothing is chosen."""
    q = request.query_params
    custom = q.get("from") or q.get("to")
    # A preset chip is pressed with the date boxes still filled: the chip wins.
    return periods.resolve(q.get("range") or (periods.CUSTOM if custom else None),
                           q.get("from"), q.get("to"), tz=cfg.timezone, default="30")


@router.get("/report.csv", name="admin_nudges_report_csv")
async def report_csv(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """The Report tab's table, for the same dates."""
    cfg = await config.load(session)
    rng = _report_range(request, cfg)
    by = _report_by(request)
    rows = await report.build(session, rng.start, rng.end, by)
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow([f"Nudges report: {rng.label} (by {report.BASES[by].lower()})"])
    writer.writerow(report.COLUMNS)
    for found in rows:
        writer.writerow(found.cells())
    name = f"nudges-report-{rng.first or 'all'}-to-{rng.last or 'now'}.csv"
    # The BOM lets Excel read the names and the "·" as they are.
    return Response(content="﻿" + out.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{name}"'})


def _sent_range(request: Request, cfg: config.NudgeSettings) -> periods.Range:
    """Sent messages' dates: as the Report tab's, last 7 days by default."""
    q = request.query_params
    custom = q.get("from") or q.get("to")
    return periods.resolve(q.get("range") or (periods.CUSTOM if custom else None),
                           q.get("from"), q.get("to"), tz=cfg.timezone, default="7")


def _sent_for(send: NudgeSend) -> str:
    """What a send was for, as the page's `about` macro says it."""
    if send.kind == "stage":
        return send.stage or ""
    if send.kind == "party":
        return "Party order"
    if send.kind == "party_reminder":
        return "Party order · reminder"
    if send.kind in config.REPEAT_STAGES:
        return config.REPEAT_STAGES[send.kind]
    return f"{BUCKET_NAMES.get(send.kind, send.kind)} · message {send.attempt}"


async def _sent(request: Request, session: AsyncSession, cfg, page) -> dict:
    rng = _sent_range(request, cfg)
    who, status = sent_log.clean(request.query_params.get("who"),
                                 request.query_params.get("status"))
    by = sent_log.basis(request.query_params.get("by"))
    total = await sent_log.count(session, rng, who, status, by)
    pager = listing.Page.of(page, PAGE_SIZE, total)
    return {"rng": rng, "presets": periods.PRESETS, "who": who, "status": status,
            "whos": sent_log.WHO, "status_names": sent_log.STATUSES,
            "sent_summary": await sent_log.summary(session, rng, who, by),
            "by": by, "sent_bases": sent_log.BASES,
            "uploads": await sent_log.uploaded_progress(session),
            "sent_rows": await sent_log.rows(session, rng, who, status,
                                             offset=pager.offset, limit=PAGE_SIZE, by=by),
            "pager": pager, "nudges_on": cfg.enabled,
            "send_hours": f"{cfg.send_from}:00–{cfg.send_to}:00 "
                          f"{cfg.timezone.split('/')[-1].replace('_', ' ')} time",
            "sent_query": urlencode({**rng.query(), "who": who, "status": status, "by": by})}


@router.get("/sent.csv", name="admin_nudges_sent_csv")
async def sent_csv(request: Request, session: AsyncSession = Depends(get_session),
                   current_user: AdminUser = Depends(require_admin)):
    """Sent messages, every row for the page's dates and filters."""
    cfg = await config.load(session)
    rng = _sent_range(request, cfg)
    who, status = sent_log.clean(request.query_params.get("who"),
                                 request.query_params.get("status"))
    by = sent_log.basis(request.query_params.get("by"))
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow([f"Nudges sent: {rng.label} (by {sent_log.BASES[by].lower()}) · {sent_log.WHO[who]}"
                     + (f" · {sent_log.STATUSES[status]}" if status else "")])
    writer.writerow(sent_log.COLUMNS)
    for send, customer in await sent_log.rows(session, rng, who, status, by=by):
        writer.writerow([_local(cfg, send.sent_at), customer.shown_name or "",
                         f"+{customer.whatsapp_number}", customer.lead_source or "",
                         _sent_for(send), send.template,
                         sent_log.STATUSES[sent_log.status_of(send)], send.reply or "",
                         send.error or ""])
    name = f"nudges-sent-{who}-{rng.first or 'all'}-to-{rng.last or 'now'}.csv"
    log.info("nudges_sent_exported", who=who, status=status, by=current_user.email)
    return Response(content="﻿" + out.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{name}"'})


async def _leads(session: AsyncSession, cfg, *, stage, bucket, page) -> dict:
    stage = stage if stage in STAGES else None
    bucket = bucket if bucket in BUCKET_NAMES else None
    in_stage = dict((await session.execute(
        select(Customer.lead_stage, func.count()).where(Customer.nudges_opted_out_at.is_(None))
        .group_by(Customer.lead_stage))).all())
    sent_in_stage = dict((await session.execute(
        select(NudgeLead.stage, func.count()).where(NudgeLead.bucket.is_(None),
                                                    NudgeLead.stage_sent_at.is_not(None))
        .group_by(NudgeLead.stage))).all())
    in_bucket = dict((await session.execute(
        select(NudgeLead.bucket, func.count()).where(NudgeLead.bucket.is_not(None))
        .group_by(NudgeLead.bucket))).all())

    query = select(Customer, NudgeLead).join(NudgeLead, NudgeLead.customer_id == Customer.id)
    if stage:
        query = query.where(NudgeLead.stage == stage, NudgeLead.bucket.is_(None))
    if bucket:
        query = query.where(NudgeLead.bucket == bucket)
    total = (await session.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
    pager = listing.Page.of(page, PAGE_SIZE, total)
    rows = (await session.execute(query.order_by(NudgeLead.updated_at.desc())
                                  .offset(pager.offset).limit(PAGE_SIZE))).all()
    ids = [c.id for c, _ in rows]
    last: dict = {}
    if ids:
        for send in (await session.execute(select(NudgeSend).where(NudgeSend.customer_id.in_(ids))
                                           .order_by(NudgeSend.sent_at))).scalars():
            last[send.customer_id] = send
    log_query = select(NudgeSend, Customer).join(Customer, Customer.id == NudgeSend.customer_id)
    if stage:
        log_query = log_query.where(NudgeSend.stage == stage, NudgeSend.kind == "stage")
    if bucket:
        log_query = log_query.where(NudgeSend.kind == bucket)
    sends = (await session.execute(log_query.order_by(NudgeSend.sent_at.desc()).limit(100))).all()
    return {"in_stage": in_stage, "sent_in_stage": sent_in_stage, "in_bucket": in_bucket,
            "rows": rows, "last": last, "pager": pager, "sends": sends, "stage": stage,
            "bucket": bucket, "local": lambda when: _local(cfg, when)}


async def _save(request: Request, session, data: dict, actor: str, tab: str, done: str):
    try:
        await config.save(session, data, actor)
    except NudgeConfigError as exc:
        return redirect(_url(request, tab), flash=("error", f"Not saved: {exc}"))
    log.info("nudges_saved", by=actor, tab=tab)
    return redirect(_url(request, tab), flash=("success", done))


@router.post("/settings", name="admin_nudges_settings")
async def save_settings(request: Request, session: AsyncSession = Depends(get_session),
                        current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    tab = str(form.get("tab") or "rules")
    cfg = await config.load(session)
    try:
        data = cfg.model_dump() | {
            "enabled": form.get("enabled") == "on", "zoho_sync": form.get("zoho_sync") == "on",
            "send_from": _int(form.get("send_from"), cfg.send_from),
            "send_to": _int(form.get("send_to"), cfg.send_to),
            "timezone": str(form.get("timezone") or cfg.timezone).strip()}
    except NudgeConfigError as exc:
        return redirect(_url(request, tab), flash=("error", f"Not saved: {exc}"))
    return await _save(request, session, data, current_user.email, tab,
                       "Nudges are on." if data["enabled"] else "Nudges are off: nothing will be sent.")


@router.post("/rules", name="admin_nudges_rules")
async def save_rules(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    cfg = await config.load(session)
    try:
        rules = [{"stage": s, "active": form.get(f"active_{i}") == "on",
                  "wait_hours": _int(form.get(f"wait_{i}"), 24),
                  "message": str(form.get(f"message_{i}") or "") or None,
                  "no_response_hours": _int(form.get(f"no_response_{i}"))}
                 for i, s in enumerate(STAGES)]
    except NudgeConfigError as exc:
        return redirect(_url(request, "rules"), flash=("error", f"Not saved: {exc}"))
    return await _save(request, session, cfg.model_dump() | {"rules": rules}, current_user.email,
                       "rules", "Targeting rules saved.")


@router.post("/party", name="admin_nudges_party")
async def save_party(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """The party-order invitation's card on Targeting rules (nudges/party.py)."""
    form = await request.form()
    cfg = await config.load(session)
    try:
        party = {"active": form.get("party_active") == "on",
                 "wait_hours": _int(form.get("party_wait"), 24),
                 "message": str(form.get("party_message") or "") or None,
                 "reminder_hours": _int(form.get("party_reminder_hours"), 24),
                 "reminder": str(form.get("party_reminder") or "") or None}
    except NudgeConfigError as exc:
        return redirect(_url(request, "rules"), flash=("error", f"Not saved: {exc}"))
    return await _save(request, session, cfg.model_dump() | {"party": party}, current_user.email,
                       "rules", "Party order nudge is on." if party["active"]
                       else "Party order nudge saved. It is off: nothing is sent.")


@router.post("/repeat", name="admin_nudges_repeat")
async def save_repeat(request: Request, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    """The repeat-order nudges' card on Targeting rules (nudges/reorder.py)."""
    form = await request.form()
    cfg = await config.load(session)
    try:
        repeat = {"active": form.get("repeat_active") == "on",
                  "first_days": _int(form.get("repeat_first_days"), cfg.repeat.first_days),
                  "first_message": str(form.get("repeat_first_message") or "") or None,
                  "second_days": _int(form.get("repeat_second_days"), cfg.repeat.second_days),
                  "second_message": str(form.get("repeat_second_message") or "") or None,
                  "later_days": _int(form.get("repeat_later_days"), cfg.repeat.later_days),
                  "later_message": str(form.get("repeat_later_message") or "") or None,
                  "assume_delivered": form.get("repeat_assume_delivered") == "on"}
    except NudgeConfigError as exc:
        return redirect(_url(request, "rules"), flash=("error", f"Not saved: {exc}"))
    return await _save(request, session, cfg.model_dump() | {"repeat": repeat}, current_user.email,
                       "rules", "Repeat order nudges are on." if repeat["active"]
                       else "Repeat order nudges saved. They are off: nothing is sent.")


@router.post("/sequences", name="admin_nudges_sequences")
async def save_sequences(request: Request, session: AsyncSession = Depends(get_session),
                         current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    cfg = await config.load(session)
    sequences = {}
    try:
        for b in BUCKETS:
            phases = []
            for k in range(3):
                every = _int(form.get(f"{b}_every_{k}"))
                if every:
                    phases.append({"every_days": every, "times": _int(form.get(f"{b}_times_{k}"))})
            sequences[b] = {
                "active": form.get(f"{b}_active") == "on",
                "first_after": _int(form.get(f"{b}_first_after"), 1),
                "first_unit": str(form.get(f"{b}_first_unit") or "days"),
                "first_message": str(form.get(f"{b}_first_message") or "") or None,
                "follow_up_message": str(form.get(f"{b}_follow_up_message") or "") or None,
                "phases": phases,
                "dead_after_days": _int(form.get(f"{b}_dead_days")),
                "dead_after_messages": _int(form.get(f"{b}_dead_messages")),
                "reply": str(form.get(f"{b}_reply") or "").strip(),
            }
    except NudgeConfigError as exc:
        return redirect(_url(request, "sequence"), flash=("error", f"Not saved: {exc}"))
    return await _save(request, session, cfg.model_dump() | {"sequences": sequences},
                       current_user.email, "sequence", "Retargeting sequences saved.")


@router.post("/messages", name="admin_nudges_message_add")
async def add_message(request: Request, session: AsyncSession = Depends(get_session),
                      current_user: AdminUser = Depends(require_admin)):
    form = await request.form()
    cfg = await config.load(session)
    label, text = str(form.get("label") or "").strip(), str(form.get("text") or "").strip()
    if not label:
        return redirect(_url(request, "messages"), flash=("error", "Give the message a name."))
    known = await messages.statuses(fresh=True) or {}
    name = messages.name_for(label, {m.name for m in cfg.messages} | set(known))
    try:
        message = Message(name=name, text=text, label=label[:80], created_at=datetime.now(timezone.utc),
                          created_by=current_user.email)
    except ValueError as exc:
        return redirect(_url(request, "messages"),
                        flash=("error", f"Not saved: {config.readable(exc)}"))
    try:
        status = await messages.submit(message)
    except (IntegrationError, ConfigurationError, ValueError) as exc:
        return redirect(_url(request, "messages"), flash=(
            "error", f"WhatsApp did not take the message, so it was not saved: {exc}"))
    return await _save(request, session, cfg.model_dump() | {
        "messages": [*cfg.model_dump()["messages"], message.model_dump()]},
        current_user.email, "messages",
        f"Saved {name} and sent it to WhatsApp for approval ({status}). It can be used in a "
        f"rule once approved, usually within a few minutes to a day.")


@router.post("/zoho-setup", name="admin_nudges_zoho_setup")
async def zoho_setup(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """Set Zoho up for the nudges now rather than at the next daily try."""
    form = await request.form()
    result = await crm.ensure(session, force=True)
    log.info("nudge_zoho_setup_run", by=current_user.email, error=result.get("error"))
    if result.get("error") and not result.get("fields_missing"):
        return redirect(_url(request, str(form.get("tab") or "rules")),
                        flash=("error", f"Zoho: {result['error']}"))
    missing = len(result.get("fields_missing") or [])
    ready = not missing and result.get("module_ready")
    if ready:
        message = ("Zoho is ready for the nudges: stages, fields and the Nudge Messages "
                   "module are in place.")
    else:
        why = "; ".join(w for w in (result.get("error"), result.get("module_error")) if w)
        parts = [f"{missing} fields"] if missing else []
        if not result.get("module_ready"):
            parts.append("the Nudge Messages module")
        message = (f"Zoho has the nudge stages. {' and '.join(parts)} can't be created yet: "
                   f"{why or 'Zoho refused them'}. The bot tries again every day.")
    return redirect(_url(request, str(form.get("tab") or "rules")),
                    flash=("success" if ready else "error", message))


@router.get("/statuses", name="admin_nudges_statuses")
async def message_statuses(session: AsyncSession = Depends(get_session),
                           current_user: AdminUser = Depends(require_admin)):
    """Each listed message's approval, asked of Gallabox now: the page polls
    this while a message waits, so its badge turns Approved by itself."""
    cfg = await config.load(session)
    statuses = await messages.statuses(fresh=True)
    if statuses is None:
        return JSONResponse({"statuses": None})
    return JSONResponse({"statuses": {m.name: statuses.get(m.name, "missing")
                                      for m in cfg.messages}})


@router.post("/messages/from-whatsapp", name="admin_nudges_message_import")
async def add_from_whatsapp(request: Request, session: AsyncSession = Depends(get_session),
                            current_user: AdminUser = Depends(require_admin)):
    """Add approved templates already on WhatsApp (the SMO messages) to the list."""
    form = await request.form()
    cfg = await config.load(session)
    addable = await messages.addable({m.name for m in cfg.messages})
    if addable is None:
        return redirect(_url(request, "messages"), flash=(
            "error", "Gallabox could not be reached, so nothing was added. Try again shortly."))
    wanted = set(form.getlist("names"))
    chosen = addable if form.get("all") == "on" else [m for m in addable if m["name"] in wanted]
    if not chosen:
        return redirect(_url(request, "messages"), flash=("error", "Tick the messages to add."))
    now = datetime.now(timezone.utc)
    data = cfg.model_dump()
    data["messages"] = [*data["messages"], *({**m, "created_at": now,
                                              "created_by": current_user.email} for m in chosen)]
    return await _save(request, session, data, current_user.email, "messages",
                       f"Added {len(chosen)} approved message{'s' if len(chosen) != 1 else ''} "
                       f"from WhatsApp. Choose them in your rules and sequences.")


@router.post("/messages/{name}/remove", name="admin_nudges_message_remove")
async def remove_message(request: Request, name: str, session: AsyncSession = Depends(get_session),
                         current_user: AdminUser = Depends(require_admin)):
    cfg = await config.load(session)
    used = cfg.uses(name)
    if used:
        return redirect(_url(request, "messages"), flash=(
            "error", f"{name} is used by {', '.join(used)}. Choose another message there first."))
    data = cfg.model_dump()
    data["messages"] = [m for m in data["messages"] if m["name"] != name]
    return await _save(request, session, data, current_user.email, "messages",
                       f"Removed {name} from the list. The template stays in Gallabox, "
                       f"which cannot delete it; delete it there if you want it gone.")
