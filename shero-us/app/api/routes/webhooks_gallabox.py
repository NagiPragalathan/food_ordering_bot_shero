"""Inbound WhatsApp webhook (Gallabox).

Always answers 200 once the caller is authenticated. Gallabox retries on any
non-2xx, and a retry of a message we already partly processed is worse than a
logged failure - the engine catches its own errors and tells the customer, so
there is nothing useful for a retry to fix.

Genuine infrastructure failures (database down) do return 500, because those
*are* worth retrying.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import verify_gallabox_token
from app.db.session import get_session, session_scope
from app.integrations.gallabox import channel
from app.schemas.inbound import parse_inbound
from app.services import allowlist, opt_out, reply_triggers, welcome_menu
from app.services.conversation.engine import claim_message, handle_event, remember_ad_click
from app.party import router as party_router
from app.services.nudges import delivery
from app.services.nudges import party as party_nudge
from app.services.nudges import reorder as reorder_nudge
from app.sft import ad_clicks
from app.sft import router as sft

log = get_logger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/gallabox", status_code=status.HTTP_200_OK)
async def gallabox_webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
    authorization: str | None = Header(default=None),
    x_gallabox_token: str | None = Header(default=None),
    x_webhook_secret: str | None = Header(default=None),
    token: str | None = None,
) -> dict:
    """Receive one WhatsApp message and run it through the bot.

    The token may arrive as `X-Gallabox-Token`, `Authorization`,
    `X-Webhook-Secret`, or a `?token=` query parameter. Several webhook
    consoles let you set only a URL, so the query form is there as a fallback
    - it is the same shared secret either way, though it does end up in access
    logs, so a header is preferable where the console allows one.
    """
    supplied = x_gallabox_token or authorization or x_webhook_secret or token
    if not verify_gallabox_token(supplied):
        # Name the headers that arrived (never their values) so a misconfigured
        # sender can be diagnosed without a guessing game.
        log.warning("gallabox_webhook_rejected", reason="bad token",
                    headers_seen=sorted(request.headers.keys()),
                    had_query_token=bool(token))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid webhook token")

    try:
        body = await request.json()
    except ValueError:
        log.warning("gallabox_webhook_bad_json")
        return {"status": "ignored", "reason": "malformed json"}

    if not isinstance(body, dict):
        return {"status": "ignored", "reason": "unexpected payload"}

    event = parse_inbound(body)
    event_name = request.headers.get("x-event-name") or str(body.get("event") or "")
    # A customer wrote: their Gallabox chat goes to a lead agent if nobody is
    # on it (owner, 18 Dec 2026), in the background so the reply is not held.
    if event.whatsapp_number and not delivery.is_status_event(event_name, body):
        _assign_lead_later(channel.tenant_for(event), event.whatsapp_number)

    # STOP means stop (services/opt_out.py): checked before any flow, on any
    # of our numbers, so neither SFT, Party Orders, a bot nor another business
    # answers it, and an opted-out number's messages reach none of them.
    if event.is_actionable and not delivery.is_status_event(event_name, body):
        owner = channel.tenant_for(event)
        if owner is not None or await _on_sft_number(session, event):
            stopped = await opt_out.intercept(session, event, reply_tenant=owner)
            if stopped is not None:
                return stopped

    # Shero Food Training (app/sft/) first: its own number, or a chat that
    # asks for it on Shero US's. Off, or not SFT's: it changes nothing here.
    if tenants.current().is_default and not delivery.is_status_event(event_name, body):
        taken = await sft.route(session, event)
        if taken is not None:
            return taken

    # Which business's WhatsApp number it came in on (Shero US, DST India -
    # one Gallabox account, one webhook). Another team's number in the same
    # account is not ours to answer, record or send to a CRM. Checked first.
    tenant = channel.tenant_for(event)
    if tenant is None and delivery.is_status_event(event_name, body):
        # A receipt only ever updates a message a business sent (matched by
        # its message id). One that names no channel is looked for in each
        # business's own database: all of them come to this one URL, and
        # SMO India's were looked for in Shero US's only - 6,067 India nudges
        # had no receipt at all (found 19 Dec 2026).
        return await _receipt_anywhere(body, event, event_name, session)
    if tenant is None:
        log.info("other_channel_ignored", message_id=event.message_id,
                 channel_id=event.channel_id, channel_number_tail=event.channel_number[-4:])
        return {"status": "ignored", "reason": "another channel"}
    if tenant != tenants.current():
        # The other business: its own settings and its own database.
        with tenants.use(tenant):
            async with session_scope() as own_session:
                return await _handle(body, event, event_name, own_session)
    return await _handle(body, event, event_name, session)


async def _on_sft_number(session: AsyncSession, event) -> bool:
    """On Shero Food Training's own WhatsApp number (when it has one)."""
    if not tenants.current().is_default:
        return False
    from app.sft import config as sft_config

    return sft.on_sft_channel(event, await sft_config.load(session))


async def _receipt_anywhere(body: dict, event, event_name: str, session: AsyncSession) -> dict:
    """A receipt naming no channel: this business first, then the others."""
    result = await _handle(body, event, event_name, session)
    if result.get("status") == "ok":
        return result
    for other in tenants.enabled():
        if other == tenants.current():
            continue
        try:
            with tenants.use(other):
                async with session_scope() as own_session:
                    found = await _handle(body, event, event_name, own_session)
        except OperationalError as exc:
            if "locked" not in str(exc.orig).lower():
                raise                     # database down: a real 500, as above
            # SQLite busy: the nudge job holds the other business's database
            # while it sends. The receipt is dropped (a later one - delivered,
            # read - still lands) rather than failing Gallabox's webhook: 2,578
            # did on 20 Dec 2026.
            log.warning("receipt_not_saved_db_busy", business=other.key,
                        error=str(exc.orig)[:80])
            continue
        if found.get("status") == "ok":
            return found
    return result


# A customer is looked at once per LEAD_CHECK_SECONDS: one Gallabox list call
# then, not one per message.
LEAD_CHECK_SECONDS = 30 * 60
_lead_checked: dict[tuple[str, str], float] = {}


def _assign_lead_later(tenant, number: str) -> None:
    """Assign the customer's Gallabox chat to a lead agent, in the background
    (integrations/gallabox/client.py assign_lead); off where no agents are set."""
    import asyncio
    import time

    from app.integrations.gallabox.client import gallabox

    if tenant is None:
        return
    with tenants.use(tenant):
        if not (settings.gallabox_lead_agents or "").strip():
            return
    key, now = (tenant.key, number[-10:]), time.monotonic()
    if now - _lead_checked.get(key, -LEAD_CHECK_SECONDS) < LEAD_CHECK_SECONDS:
        return
    _lead_checked[key] = now
    if len(_lead_checked) > 5000:
        _lead_checked.clear()

    async def run() -> None:
        # Gallabox opens the conversation as the message arrives: give it a moment.
        await asyncio.sleep(3)
        with tenants.use(tenant):
            await gallabox.assign_lead(number)
    asyncio.get_running_loop().create_task(run())


def _shape(body: dict) -> dict:
    """Each top-level field as its type, a dict as its own keys. No values:
    the body holds the customer's number and words."""
    return {str(key)[:40]: sorted(str(k)[:40] for k in value)[:20] if isinstance(value, dict)
            else type(value).__name__ for key, value in list(body.items())[:30]}


async def _interaction(session: AsyncSession, body: dict) -> dict | None:
    """For Gallabox's "interaction" event (a reply tied to a message we sent):
    is it a customer's tap on a nudge button, which the bot should answer, or
    something else (a person replying in the Gallabox inbox)? Logged as its
    kind, whether the text is one of the nudge buttons, and whether the
    message it answers is a nudge: never the text or the number."""
    if "interaction" not in body:
        return None
    from sqlalchemy import func, select

    from app.db.models import NudgeSend
    from app.services.nudges import replies

    kind = str(body.get("interaction") or "")
    said = body.get("reply")
    text = str(said.get("text") or "") if isinstance(said, dict) else ""
    ids = [str(body.get(key)) for key in ("localMessageId", "id") if body.get(key)]
    try:
        # In a savepoint: a failed read must not spoil the request's transaction.
        async with session.begin_nested():
            nudges = await session.scalar(select(func.count()).select_from(NudgeSend).where(
                NudgeSend.provider_message_id.in_(ids))) if ids else 0
    except Exception:  # noqa: BLE001 - a diagnostic must never break the webhook
        nudges = None
    return {"kind": kind if kind.replace("_", "").replace("-", "").isalnum() and len(kind) < 40
            else "other", "nudge_button": replies.word(text) is not None,
            "text_length": len(text), "answers_a_nudge": nudges}


def _status_words(body: dict) -> list[str]:
    """Which known receipt words (delivered, read...) the body holds, and
    where; any other value is not logged."""
    found = []
    for name, place in [("", body)] + [(k, v) for k, v in body.items() if isinstance(v, dict)]:
        for key, value in place.items():
            if isinstance(value, str) and value.strip().lower() in delivery.STATUSES:
                found.append(f"{name + '.' if name else ''}{key}={value.strip().lower()}")
    return found[:10]


async def _keep_ad_lead(session: AsyncSession, event) -> None:
    """An ad click answered with the welcome menu is still the ad's lead.
    The menu used to keep no record: the customer was made only when they
    tapped a button, from a message without the ad, so they were tagged
    "WhatsApp"; someone who never tapped was not in the CRM at all (SMO US,
    1-9 Dec 2026: 12 such clicks, 17 mistagged). Never in the way of the
    menu: a failure is logged and the message carries on."""
    if not (event.referral and event.ad_id and event.whatsapp_number):
        return
    from app.services import capi
    from app.services.customers import get_or_create_customer
    from app.sft import config as sft_config
    try:
        async with session.begin_nested():
            # An ad listed as SFT's is SFT's lead, never an ordering customer.
            if tenants.current().is_default and \
                    event.ad_id in (await sft_config.load(session)).ad_ids:
                return
            customer, created = await get_or_create_customer(
                session, event.whatsapp_number, ad_id=event.ad_id or None,
                campaign_id=event.campaign_id or None, referral_payload=event.referral)
            clid = capi.note_click(customer, event.referral)
            if clid and (created or customer.ad_id == event.ad_id):
                await capi.record(session, capi.LEAD, f"lead:{customer.id}", clid)
    except Exception:  # noqa: BLE001 - the menu must still go out
        log.exception("ad_lead_not_kept", ad_id=event.ad_id)


async def _handle(body: dict, event, event_name: str, session: AsyncSession) -> dict:
    """One message (or receipt) on one business's own number."""
    # A delivery or read receipt for a message we sent (Gallabox's
    # Message.WA.Status.* events), not a message from the customer.
    if delivery.is_status_event(event_name, body):
        updated = await delivery.record(session, body)
        if not updated:
            updated = await _receipt_for_guests(body)
        return {"status": "ok" if updated else "ignored", "reason": "delivery status"}

    # Any message after a party-order invitation is its answer: no reminder
    # follows, whoever answers it - Party Orders, the bot or the team
    # (nudges/party.py). Never in the way of the message itself.
    if event.is_actionable:
        try:
            async with session.begin_nested():
                await party_nudge.note_reply(session, event.whatsapp_number)
                await reorder_nudge.note_reply(session, event.whatsapp_number)
        except Exception:  # noqa: BLE001 - the message must still be handled
            log.exception("party_nudge_reply_not_noted")

    # Party Orders (app/party/) first: a chat that asks for it, or is part-way
    # through it. Off, or not Party Orders': it changes nothing here. SMO US
    # only on this server (config.load reads Off for SMO India).
    taken = await party_router.route(session, event)
    if taken is not None:
        return taken

    # Test mode: answer only the listed numbers. Checked before anything else
    # happens, so another customer gets no record, no reply and no Zoho lead -
    # their message simply carries on to your team in Gallabox.
    if event.whatsapp_number and not allowlist.permits(event.whatsapp_number):
        # Last four digits only: enough to tell the tester from a customer
        # without writing strangers' full numbers into the logs.
        log.info("sender_not_allowlisted", message_id=event.message_id,
                 number_tail=event.whatsapp_number[-4:])
        return {"status": "ignored", "reason": "sender not whitelisted"}

    # Keyword mode: a chat only starts the bot on a trigger keyword. Like the
    # whitelist, a message that does not is left for your team untouched.
    decision = await reply_triggers.decide(session, event)
    number = event.whatsapp_number
    # Gallabox resends a message it thinks we missed: recognised here, before
    # the welcome menu or a flow hand-off could answer it a second time. Only
    # what the bot acts on is recorded (as before: the team's chats are not).
    acts = (decision.answer or decision.action in (welcome_menu.SEND,
                                                   welcome_menu.LEFT_TO_GALLABOX))
    claimed = bool(acts and event.is_actionable and event.message_id)
    if claimed and not await claim_message(session, event):
        return {"status": "ignored", "reason": "duplicate"}
    if not acts:
        # An ad click left to Gallabox's own bot: kept, so the customer the
        # tap on that bot's menu makes is still the ad's lead.
        await remember_ad_click(session, event)
    # The welcome menu: a new chat gets it; a button for a Gallabox flow is
    # left to that flow (Gallabox starts it on the button's words).
    if (decision.action == welcome_menu.SEND or not decision.answer) \
            and decision.action != welcome_menu.LEFT_TO_GALLABOX and tenants.current().is_default:
        # An ad click neither bot recognised (not SFT's above, no ordering
        # keyword here): kept for the SFT team to place, so nobody who clicked
        # an ad is out of sight (app/sft/ad_clicks.py).
        await ad_clicks.note(session, event)
    if decision.action == welcome_menu.SEND:
        await _keep_ad_lead(session, event)
        sent = await welcome_menu.send(session, number)
        return {"status": "ok" if sent else "ignored", "reason": "welcome menu"}
    if decision.action == welcome_menu.LEFT_TO_GALLABOX:
        # A business on this number (S&S India on SMO India's) takes the chat
        # from here; a Gallabox flow starts on the button's words by itself.
        owner = _set_up(welcome_menu.owner_of(welcome_menu.load(), decision.label))
        if owner is not None and not _answers(owner, number):
            # Not one of the numbers it answers yet (its Bot replies page):
            # this customer keeps what the button gave before, the Gallabox flow.
            log.info("handover_not_for_this_number", business=owner.key,
                     number_tail=number[-4:])
            owner = None
        await welcome_menu.left_to_gallabox(session, number, decision.label,
                                            owner=owner.key if owner else "")
        if owner is not None:
            return await _hand_over(owner, event, fresh_start=True)
        return {"status": "ignored", "reason": "Gallabox flow"}
    if not decision.answer and event.is_actionable:
        # A chat such a business has: every message is its own, until a
        # trigger or a menu pick brings the customer back here.
        from datetime import datetime, timezone

        owner = _set_up(await welcome_menu.chat_owner(session, number, datetime.now(timezone.utc)))
        if owner is not None:
            return await _hand_over(owner, event, fresh_start=False)
    if not decision.answer:
        log.info("message_without_trigger", message_id=event.message_id,
                 number_tail=number[-4:], reason=decision.reason)
        return {"status": "ignored", "reason": "no trigger keyword"}
    if decision.fresh_start:
        await welcome_menu.back_to_bot(session, number)

    log.info("gallabox_webhook_received", kind=str(event.kind),
             message_id=event.message_id, reply_reason=decision.reason)

    if not event.is_actionable and "interaction" in body and "reply" in body \
            and not event.whatsapp_number:
        # Gallabox's "interaction" copy of a tap or reply: the same tap also
        # arrives, within ~30 ms, as an ordinary message event that the bot
        # answers (checked on live 17 Dec 2026: 3 of 3 paired, each stored and
        # answered). Not lost, so not a warning; still counted here.
        log.info("gallabox_interaction_copy", interaction=await _interaction(session, body))
    elif not event.is_actionable:
        # An envelope we could not read looks identical to a delivered message
        # from Gallabox's side: it gets its 200 and never retries, while the
        # customer waits for a reply that is never coming. Log the shape (keys
        # only - the body carries the customer's own words and number) so the
        # gap is diagnosable from the log rather than by guesswork.
        log.warning("gallabox_webhook_unreadable",
                    reason="no number" if not event.whatsapp_number else "unknown type",
                    body_keys=sorted(body.keys()),
                    whatsapp_keys=sorted((body.get("whatsapp") or {}).keys())
                    if isinstance(body.get("whatsapp"), dict) else [],
                    event_name=str(body.get("event") or body.get("type") or ""),
                    # Shape only, never values: these may be the delivery
                    # receipts the Nudges report is missing, in a form
                    # delivery.read does not know yet.
                    shape=_shape(body), status_words=_status_words(body),
                    interaction=await _interaction(session, body))

    handled = await handle_event(session, event, fresh_start=decision.fresh_start,
                                 reply=decision.reply, claimed=claimed)
    return {"status": "ok" if handled else "ignored"}


async def _receipt_for_guests(body: dict) -> bool:
    """A receipt on this number for a message a business sharing it sent
    (S&S India on SMO India's): looked for in that business's database."""
    here = tenants.current()
    for guest in tenants.enabled():
        if guest.channel_of != here.key:
            continue
        try:
            with tenants.use(guest):
                async with session_scope() as own:
                    if await delivery.record(own, body):
                        return True
        except OperationalError as exc:
            if "locked" not in str(exc.orig).lower():
                raise
            log.warning("receipt_not_saved_db_busy", business=guest.key,
                        error=str(exc.orig)[:80])
    return False


def _answers(owner: tenants.Tenant, number: str) -> bool:
    """Would `owner`'s bot answer this number (its own Bot replies page)?"""
    with tenants.use(owner):
        return bool(number) and allowlist.permits(number)


def _set_up(key: str) -> tenants.Tenant | None:
    """The business `key` names, if it is set up on this server."""
    tenant = tenants.by_key(key) if key else None
    return tenant if tenant is not None and tenant in tenants.enabled() else None


async def _hand_over(owner: tenants.Tenant, event, *, fresh_start: bool) -> dict:
    """A message on this number for the business that has the chat (S&S India
    on SMO India's number): answered by its bot, with its own settings, menu,
    kitchens and database, exactly as this one answers its own. Its Bot
    replies page decides whom it answers (test numbers first)."""
    number = event.whatsapp_number
    with tenants.use(owner):
        async with session_scope() as own:
            if number and not allowlist.permits(number):
                log.info("handed_over_not_allowlisted", business=owner.key,
                         number_tail=number[-4:])
                return {"status": "ignored", "reason": "sender not whitelisted",
                        "business": owner.key}
            claimed = bool(event.is_actionable and event.message_id)
            if claimed and not await claim_message(own, event):
                return {"status": "ignored", "reason": "duplicate", "business": owner.key}
            log.info("gallabox_webhook_handed_over", business=owner.key,
                     message_id=event.message_id, fresh_start=fresh_start)
            handled = await handle_event(own, event, fresh_start=fresh_start,
                                         reply=reply_triggers.WHATSAPP if fresh_start else "",
                                         claimed=claimed)
            return {"status": "ok" if handled else "ignored", "business": owner.key}


@router.get("/gallabox", include_in_schema=False)
async def gallabox_webhook_verify() -> dict:
    """Reachability check for configuring the webhook in Gallabox."""
    return {"status": "ready"}
