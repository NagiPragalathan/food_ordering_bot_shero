"""Sending Party Orders' messages, each logged on the order's timeline.

Every send goes through the current sender, on the business's own WhatsApp
number. A send Gallabox refuses is logged and recorded, never raised: the
customer's next message, and the page they are on, must still be answered.

Inside WhatsApp's 24-hour window (24 hours from their last message) any
message can go; outside it WhatsApp delivers only an approved template, so a
nudge due then is not sent and the order goes to an executive instead.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConfigurationError, IntegrationError
from app.core.logging import get_logger
from app.db.models import PartyOrder
from app.integrations.gallabox import messages as m
from app.integrations.gallabox.sender import current_sender
from app.party import content as c
from app.party.config import PartyConfig
from app.party.orders import aware, event, label, now

log = get_logger(__name__)

WINDOW = timedelta(hours=24)
# A little margin: a message that leaves at 23:59 may arrive after 24:00.
WINDOW_MARGIN = timedelta(minutes=10)
SEND_ERRORS = (IntegrationError, ConfigurationError, ValueError)


def in_window(order: PartyOrder, at=None) -> bool:
    """Inside WhatsApp's 24 hours from their last message."""
    last = aware(order.last_inbound_at)
    return last is not None and (at or now()) - last < WINDOW - WINDOW_MARGIN


async def _go(session: AsyncSession, order: PartyOrder, what: str, send, detail: str,
              extra: dict | None = None) -> bool:
    try:
        await send(current_sender())
    except SEND_ERRORS as exc:
        log.error("party_send_failed", what=what, number=order.number, error=str(exc))
        await event(session, order, "send_failed", f"{what}: {exc}"[:300], data={"what": what})
        return False
    order.last_outbound_at = now()
    await event(session, order, "sent", detail, data={"what": what, **(extra or {})})
    return True


async def text(session, order, body: str, *, what: str = "text") -> bool:
    return await _go(session, order, what,
                     lambda s: s.send_text(order.whatsapp_number, body), body)


async def buttons(session, order, body: str, choices, *, what: str = "buttons") -> bool:
    rows = [m.Button(id=b.id, title=b.title) for b in choices]
    shown = body + "  [" + " | ".join(b.title for b in choices) + "]"
    return await _go(session, order, what,
                     lambda s: s.send_buttons(order.whatsapp_number, body, rows), shown,
                     {"buttons": [[b.id, b.title] for b in choices]})


async def link(session, order, body: str, *, url: str, label: str, what: str = "link") -> bool:
    return await _go(session, order, what,
                     lambda s: s.send_cta_url(order.whatsapp_number, body, url=url,
                                              display_text=label),
                     f"{body}  [{label}]", {"link": url, "label": label})


def page_url(order: PartyOrder) -> str:
    return f"{settings.public_base_url.rstrip('/')}/party/{order.token}"


def pay_url(order: PartyOrder) -> str:
    return f"{settings.public_base_url.rstrip('/')}/party/pay/{order.token}"


async def page_link(session, order, cfg: PartyConfig, key: str = "link", **values) -> bool:
    from app.party import orders

    return await link(session, order, c.say(cfg, key, first=orders.first(order), **values),
                      url=page_url(order), label=c.OPEN_MENU, what=key)


async def handover(order: PartyOrder, note: str) -> None:
    """Ask Gallabox to put the chat in the team inbox (best effort)."""
    try:
        sender = current_sender()
        if hasattr(sender, "handover_to_agent"):
            await sender.handover_to_agent(order.whatsapp_number, note=note)
    except Exception as exc:  # noqa: BLE001 - the team still sees the chat in Gallabox
        log.warning("party_handover_failed", number=order.number, error=str(exc))


async def alert_team(session, order: PartyOrder, cfg: PartyConfig, headline: str) -> int:
    """Tell the party team's numbers on WhatsApp. An ordinary message, so it
    reaches a number that wrote to the business number in the last 24 hours;
    the admin page shows the task either way."""
    from app.party import orders, rules

    body = "\n".join(p for p in (
        f"🎉 Party order {order.number}: {headline}",
        f"{label(order)}",
        orders.event_line(order),
        f"{order.quantity} items · {order.currency} {rules.subtotal(order)}"
        if order.items else "",
        f"Why: {order.executive_reason}" if order.executive_reason else "",
        f"{settings.public_base_url.rstrip('/')}/admin/party?order={order.number}",
    ) if p)
    told = 0
    for number in cfg.team_numbers:
        try:
            await current_sender().send_text(number, body)
            told += 1
        except Exception as exc:  # noqa: BLE001 - an alert never fails the order
            log.warning("party_team_alert_failed", number_tail=number[-4:], error=str(exc))
    if cfg.team_numbers:
        await event(session, order, "team", f"Team alerted ({told} of {len(cfg.team_numbers)}): "
                                            f"{headline}")
    return told
