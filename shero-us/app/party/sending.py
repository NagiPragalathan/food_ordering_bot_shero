"""Sending Party Orders' messages, each logged on the order's timeline.

Every send goes through the current sender, on the business's own WhatsApp
number. A send Gallabox refuses is logged and recorded, never raised: the
customer's next message, and the page they are on, must still be answered.

Inside WhatsApp's 24-hour window (24 hours from their last message) any
message can go; outside it WhatsApp delivers only an approved template, so
then the template the Nudges tab chose goes instead (wa_templates.py), and
when there is none, nothing goes and the timeline says so.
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
        # The template it was (the Nudges report counts a template that failed).
        kept = {"template": extra["template"]} if extra and "template" in extra else {}
        await event(session, order, "send_failed", f"{what}: {exc}"[:300],
                    data={"what": what, **kept})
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


def template_values(order: PartyOrder, *, pay: bool = False) -> dict[str, str]:
    """What a template's {{1}}, {{2}}... can hold for this order
    (wa_templates.FIELDS). WhatsApp refuses an empty value."""
    from app.party import orders

    return {"name": orders.first(order) or "there",
            "link": pay_url(order) if pay else page_url(order),
            "number": order.number,
            "kitchen": order.outlet_name or "our kitchen"}


async def template(session, order: PartyOrder, name: str, values: dict[str, str], *,
                   what: str) -> bool:
    """An approved template, for when WhatsApp's 24 hours are over. Sent only
    when it is approved on this number with the values it is known to hold;
    otherwise nothing goes and the timeline says why."""
    from app.integrations.gallabox.templates import TemplateSpec
    from app.party import wa_templates

    body, problem = await wa_templates.ready(name)
    if problem:
        await event(session, order, "not_sent",
                    f"{what}: WhatsApp's 24-hour window is closed and {problem}",
                    data={"what": what, "template": name})
        return False
    known = wa_templates.catalogue()[name]
    args = [str(values.get(field) or "") for field in known.values]
    spec = TemplateSpec(name=name, category="MARKETING", trigger="party follow-up",
                        params=known.values, sample_body=body)
    return await _go(session, order, what,
                     lambda s: s.send_template_only(order.whatsapp_number, spec, *args),
                     f"[template {name}] " + wa_templates.fill(body, args),
                     {"template": name})


async def update(session, order: PartyOrder, cfg: PartyConfig, key: str, body: str, *,
                 at=None) -> bool:
    """An update after payment (paid, kitchen, packing, delivery): the bot's
    own words inside WhatsApp's 24 hours, the chosen template after them."""
    if in_window(order, at):
        return await text(session, order, body, what=key)
    name = (cfg.update_templates or {}).get(key) or ""
    if not name:
        await event(session, order, "not_sent",
                    f"{key}: WhatsApp's 24-hour window is closed and no template is chosen "
                    "for it (Nudges tab)", data={"what": key})
        return False
    return await template(session, order, name, template_values(order), what=key)


# What carries Pay Now once WhatsApp's 24 hours are over, when the Nudges tab
# chose no template with a link for that stage.
PAY_TEMPLATES = {"quote": "dst_quotation_party", "payment": "smo_payment_retry"}
PAY_TEMPLATES_US = {"quote": "smo_us_payment_reminder", "payment": "smo_us_payment_retry"}


def pay_template(cfg: PartyConfig, key: str) -> str:
    """The template that takes the pay link to them: the first one chosen for
    this stage's reminders that holds a link, else the usual one."""
    from app.party import wa_templates

    for name in cfg.nudge_templates.get(key) or []:
        known = wa_templates.catalogue().get(name)
        if known and "link" in known.values:
            return name
    usual = PAY_TEMPLATES_US if wa_templates.catalogue() is wa_templates.CATALOGUE_US \
        else PAY_TEMPLATES
    return usual.get(key, "")


async def pay_request(session, order: PartyOrder, cfg: PartyConfig, key: str, body: str, *,
                      label: str) -> bool:
    """The quote or Pay Now: the bot's own words with its button inside
    WhatsApp's 24 hours; after them (an executive quoting the next day, a
    customer confirming on the page two days on) only a template arrives."""
    if in_window(order):
        if key == "quote":
            # Accept Quote / Request Changes / Talk to Support (the client's
            # flow image); Accept Quote then sends the pay link (flow.py).
            return await buttons(session, order, body, list(c.QUOTE_BUTTONS), what=key)
        return await link(session, order, body, url=pay_url(order), label=label, what=key)
    name = pay_template(cfg, key)
    if not name:
        await event(session, order, "not_sent",
                    f"{key}: WhatsApp's 24-hour window is closed and no template carries "
                    "the pay link (Nudges tab)", data={"what": key})
        return False
    return await template(session, order, name, template_values(order, pay=True), what=key)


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
        f"Custom menu: {orders.custom_line(order)}" if orders.custom_line(order) else "",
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
