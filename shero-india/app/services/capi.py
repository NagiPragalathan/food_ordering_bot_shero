"""Meta Conversions API for Click-to-WhatsApp ads (Conversions API for
Business Messaging): tells Meta which ad clicks became a lead, an order, a
checkout and a purchase, so the ads can be measured and optimised on them.

When someone taps a Click-to-WhatsApp ad, their first message carries Meta's
click id (`ctwa_clid`). It is kept with the customer; when that customer
does something that counts, the event goes to Meta with the click id:

    LeadSubmitted     their first message from an ad
    OrderCreated      an order (or a party order request) is placed
    InitiateCheckout  the payment link is sent
    Purchase          it is paid, with the amount and currency

    record(session, ...)   note an event, in the caller's own transaction
    flush()                the job: send what is waiting, keep Meta's answer
    check()                Settings' Check connection

Each business sends to its own ad account: META_CAPI_WABA_ID (the WhatsApp
Business Account the ads message) and META_CAPI_TOKEN, set on its admin
Settings page. Shero Food Training is on SMO US's number, so it uses SMO
US's. Empty: nothing is recorded or sent.

Nothing here can hold up a customer: `record` is one insert that never
raises, and Meta is only ever called by the job. An event is written in the
same transaction as what it describes (the payment, the order), so it is
never lost to a restart, and never sent for something that was rolled back.
Each event has an id of its own (purchase:<order number>): recorded once,
sent once. Meta takes events up to 7 days old; older ones are given up on.
No name, phone number or message is sent: the click id is the only identity.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import alerts, tenants
from app.core.config import is_unset, settings
from app.core.logging import get_logger
from app.db.models.capi import CapiEvent
from app.db.session import session_scope

log = get_logger(__name__)

LEAD, ORDER, CHECKOUT, PURCHASE = "LeadSubmitted", "OrderCreated", "InitiateCheckout", "Purchase"
EVENTS = (LEAD, ORDER, CHECKOUT, PURCHASE)
MAX_AGE = timedelta(days=7) - timedelta(hours=1)        # Meta refuses events older than 7 days
MAX_TRIES = 6
# How long after an ad click what the customer does still counts as that ad's.
CLICK_DAYS = 7
BATCH = 50
TIMEOUT = httpx.Timeout(15.0, connect=5.0)
# A dataset id per WhatsApp Business Account, looked up once per start.
_datasets: dict[str, str] = {}


# --- the click id --------------------------------------------------------------------------
def clid_of(referral: dict | None) -> str:
    """The click id in a message's ad referral ("" when it is not from an ad)."""
    if not isinstance(referral, dict):
        return ""
    return str(referral.get("ctwa_clid") or "").strip()[:500]


def note_click(customer, referral: dict | None) -> str:
    """Keep a returning customer's newest ad click (their first campaign stays
    as it is, for the CRM): what they buy next is that ad's. Returns the id."""
    clid = clid_of(referral)
    stored = customer.referral_payload or {}
    latest = stored.get("latest_click") if isinstance(stored.get("latest_click"), dict) else {}
    if clid and clid not in (clid_of(latest), clid_of(stored)):
        customer.referral_payload = {**stored, "latest_click": {
            "ctwa_clid": clid, "at": datetime.now(timezone.utc).isoformat()}}
    return clid


def click_of(customer, now: datetime | None = None) -> str:
    """The customer's newest ad click id, while it is still that ad's doing:
    CLICK_DAYS after the click. Later orders are not the ad's, and are not
    sent ("" then)."""
    now = now or datetime.now(timezone.utc)
    stored = getattr(customer, "referral_payload", None) or {}
    latest = stored.get("latest_click") if isinstance(stored.get("latest_click"), dict) else {}
    if clid_of(latest):
        try:
            clicked = datetime.fromisoformat(str(latest.get("at")))
        except ValueError:
            clicked = None
    else:
        # Their first click came with their first message: when they were created.
        clicked = getattr(customer, "created_at", None)
    if clicked is not None and clicked.tzinfo is None:
        clicked = clicked.replace(tzinfo=timezone.utc)
    if clicked is not None and now - clicked > timedelta(days=CLICK_DAYS):
        return ""
    return clid_of(latest) or clid_of(stored)


# --- recording -----------------------------------------------------------------------------
def enabled() -> bool:
    return not (is_unset(settings.meta_capi_waba_id) or is_unset(settings.meta_capi_token))


async def record(session: AsyncSession, name: str, event_id: str, clid: str, *,
                 value: Decimal | float | str | None = None, currency: str | None = None,
                 order_id: str | None = None, content: str | None = None,
                 at: datetime | None = None) -> bool:
    """Note one event for Meta, in the caller's transaction. Returns whether
    it was recorded: not without a click id (not from an ad), not while this
    business has no Conversions API set up, not twice. Never raises."""
    try:
        if not clid or name not in EVENTS or not enabled():
            return False
        async with session.begin_nested():
            session.add(CapiEvent(
                name=name, event_id=event_id[:120], ctwa_clid=clid[:500],
                event_time=at or datetime.now(timezone.utc),
                value=Decimal(str(value)) if value not in (None, "") else None,
                currency=(currency or "").upper()[:3] or None,
                order_id=(order_id or "")[:60] or None, content=(content or "")[:120] or None))
            await session.flush()
        return True
    except IntegrityError:
        return False                                   # recorded already
    except Exception as exc:  # noqa: BLE001 - never the customer's problem
        log.warning("capi_record_failed", name=name, why=type(exc).__name__)
        return False


# --- sending -------------------------------------------------------------------------------
def payload(event: CapiEvent, waba_id: str) -> dict:
    """One event as Meta takes it (Conversions API for Business Messaging)."""
    moment = event.event_time
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    body: dict = {
        "event_name": event.name, "event_time": int(moment.timestamp()),
        "event_id": event.event_id, "action_source": "business_messaging",
        "messaging_channel": "whatsapp",
        "user_data": {"whatsapp_business_account_id": waba_id, "ctwa_clid": event.ctwa_clid},
    }
    custom: dict = {}
    if event.value is not None and event.value > 0 and event.currency:
        custom.update(value=float(event.value), currency=event.currency)
    if event.order_id:
        custom["order_id"] = event.order_id
    if event.content:
        custom["content_name"] = event.content
    if custom:
        body["custom_data"] = custom
    return body


def _error(answer: httpx.Response) -> str:
    """What Meta said went wrong: never the token (Meta repeats a wrong token
    back in its message), nor anything else it echoed."""
    try:
        error = answer.json().get("error") or {}
        said = " ".join(str(error.get(k) or "") for k in ("message", "error_user_msg")).strip()
        codes = "/".join(str(error[k]) for k in ("code", "error_subcode") if error.get(k))
    except (ValueError, AttributeError):
        said, codes = "", ""
    head = f"HTTP {answer.status_code}" + (f" (code {codes})" if codes else "")
    return (f"{head}: {alerts.scrub(_no_token(said), 240)}" if said else head)[:300]


_TOKEN_LIKE = re.compile(r"(?:EAA|EAB)[A-Za-z0-9_-]{8,}|(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{40,}")


def _no_token(text: str) -> str:
    """`text` without this business's token, or anything shaped like one."""
    token = (settings.meta_capi_token or "").strip()
    if token:
        text = text.replace(token, "[token]")
    return _TOKEN_LIKE.sub("[token]", text)


async def dataset_id(client: httpx.AsyncClient, *, create: bool = False) -> tuple[str, str]:
    """(dataset id, "") for this business's WhatsApp Business Account, or
    ("", why). Looked up once and remembered; `create` (Check connection)
    asks Meta to make one when the account has none yet."""
    manual = (settings.meta_capi_dataset_id or "").strip()
    if manual:
        return manual, ""
    waba = settings.meta_capi_waba_id.strip()
    if waba in _datasets:
        return _datasets[waba], ""
    url = f"{settings.meta_graph_url}/{waba}/dataset"
    answer = await client.get(url, headers=_auth())
    found = _id_in(answer) if answer.status_code < 400 else ""
    if not found and create and answer.status_code < 500:
        answer = await client.post(url, headers=_auth())
        found = _id_in(answer) if answer.status_code < 400 else ""
    if not found:
        return "", _error(answer) if answer.status_code >= 400 else \
            "This WhatsApp Business Account has no dataset yet: press Check connection."
    _datasets[waba] = found
    return found, ""


def _auth() -> dict:
    """The token as a header: never in an address or a body that could be logged."""
    return {"Authorization": f"Bearer {settings.meta_capi_token.strip()}"}


def _id_in(answer: httpx.Response) -> str:
    try:
        body = answer.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        if body.get("id"):
            return str(body["id"])
        rows = body.get("data")
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and rows[0].get("id"):
            return str(rows[0]["id"])
    return ""


# Refusals that say nothing about the event itself (Meta busy, the token wrong
# or expired): the event waits and is tried again, up to Meta's 7 days.
NOT_THE_EVENT = {401, 403, 408, 429}
TOKEN_CODES = {190, 102, 10, 200}


async def send(client: httpx.AsyncClient, dataset: str, events: list[dict]) -> tuple[bool, str, bool]:
    """Post events to the dataset: (accepted, why not, the event was refused).
    The last is False when the refusal is not about the event (Meta busy or
    down, the token refused), so it should simply wait."""
    body: dict = {"data": events, "partner_agent": "shero-bot"}
    if (settings.meta_capi_test_code or "").strip():
        body["test_event_code"] = settings.meta_capi_test_code.strip()
    answer = await client.post(f"{settings.meta_graph_url}/{dataset}/events", json=body,
                               headers=_auth())
    if answer.status_code < 400:
        return True, "", False
    try:
        code = (answer.json().get("error") or {}).get("code")
    except (ValueError, AttributeError):
        code = None
    about_event = (answer.status_code < 500 and answer.status_code not in NOT_THE_EVENT
                   and code not in TOKEN_CODES)
    return False, _error(answer), about_event


async def _keep(row, ok: bool, why: str, about_event: bool) -> None:
    """One event's result, saved at once: a later failure in the same pass
    (or a restart) never makes an accepted event go again."""
    done = datetime.now(timezone.utc)
    if ok:
        values = {"sent_at": done, "error": None, "tries": row.tries + 1, "updated_at": done}
    elif about_event:
        gave_up = row.tries + 1 >= MAX_TRIES
        values = {"tries": row.tries + 1, "error": why[:300], "updated_at": done, "gave_up": gave_up}
        if gave_up:
            log.error("capi_event_refused", name=row.name, reason=why)
    else:
        values = {"error": why[:300], "updated_at": done}            # waits; not counted
    async with session_scope() as session:
        await session.execute(update(CapiEvent).where(CapiEvent.id == row.id)
                              .values(**values).execution_options(synchronize_session=False))


async def flush() -> int:
    """The job (one per business): send what is waiting. Returns how many
    Meta accepted. Never raises."""
    if not enabled():
        return 0
    started = time.monotonic()
    try:
        now = datetime.now(timezone.utc)
        async with session_scope() as session:
            # Too old for Meta: given up on, with the reason kept.
            await session.execute(
                update(CapiEvent).where(CapiEvent.sent_at.is_(None), CapiEvent.gave_up.is_(False),
                                        CapiEvent.event_time < now - MAX_AGE)
                .values(gave_up=True, error="Older than 7 days: Meta no longer takes it.",
                        updated_at=now).execution_options(synchronize_session=False))
        async with session_scope() as session:
            waiting = (await session.execute(
                select(CapiEvent.id, CapiEvent.name, CapiEvent.event_id, CapiEvent.ctwa_clid,
                       CapiEvent.event_time, CapiEvent.value, CapiEvent.currency,
                       CapiEvent.order_id, CapiEvent.content, CapiEvent.tries)
                .where(CapiEvent.sent_at.is_(None), CapiEvent.gave_up.is_(False))
                .order_by(CapiEvent.event_time).limit(BATCH))).all()
        if not waiting:
            return 0
        waba = settings.meta_capi_waba_id.strip()
        sent = 0
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            dataset, why = await dataset_id(client)
            if not dataset:
                log.warning("capi_not_ready", reason=why)
                return 0
            for row in waiting:
                if time.monotonic() - started > 45:          # the next pass takes the rest
                    break
                event = CapiEvent(name=row.name, event_id=row.event_id, ctwa_clid=row.ctwa_clid,
                                  event_time=row.event_time, value=row.value,
                                  currency=row.currency, order_id=row.order_id, content=row.content)
                try:
                    ok, why, about_event = await send(client, dataset, [payload(event, waba)])
                except Exception as exc:  # noqa: BLE001 - Meta unreachable, or an answer we cannot read
                    ok, why, about_event = False, f"Could not reach Meta ({type(exc).__name__}).", False
                await _keep(row, ok, why, about_event)
                sent += int(ok)
                if not ok and not about_event:
                    # Meta busy, or the token refused: the same for every event.
                    # Said once; the rest wait for the next pass.
                    log.warning("capi_waiting", reason=why, waiting=len(waiting) - sent)
                    break
        if sent:
            log.info("capi_events_sent", sent=sent, waiting=len(waiting) - sent)
        return sent
    except Exception as exc:  # noqa: BLE001 - never kill the scheduler
        log.warning("capi_flush_failed", why=type(exc).__name__,
                    error=alerts.scrub(_no_token(str(exc)), 200))
        return 0


async def check() -> tuple[bool, str]:
    """Settings' Check connection: the token can see the account's dataset
    (made now if the account has none). Sends no event."""
    if not enabled():
        return False, "Not set up: enter the WhatsApp Business Account ID and the access token."
    _datasets.pop(settings.meta_capi_waba_id.strip(), None)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            dataset, why = await dataset_id(client, create=True)
    except httpx.HTTPError as exc:
        return False, f"Could not reach Meta ({type(exc).__name__})."
    if not dataset:
        return False, why
    testing = " Test mode: events show under Test events only." \
        if (settings.meta_capi_test_code or "").strip() else ""
    return True, f"Connected: events go to dataset {dataset}.{testing}"


async def counts(session: AsyncSession) -> dict:
    """For the Settings page: what was sent, is waiting, or was refused."""
    rows = (await session.execute(
        select(CapiEvent.name, CapiEvent.sent_at.is_not(None), CapiEvent.gave_up))).all()
    out = {"sent": 0, "waiting": 0, "refused": 0}
    for _name, sent, gave_up in rows:
        out["sent" if sent else "refused" if gave_up else "waiting"] += 1
    return out
