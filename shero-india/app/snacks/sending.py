"""Sending Sweet & Snacks' messages, each logged on the timeline.

As Party Orders (app/party/sending.py): a send Gallabox refuses is logged,
never raised. Inside WhatsApp's 24 hours from their last message any message
can go; after them only an approved template, the one chosen on the Nudges
tab, and when none is chosen nothing goes and the timeline says so.
"""

from __future__ import annotations

from datetime import timedelta

from app.core.config import settings
from app.core.exceptions import ConfigurationError, IntegrationError
from app.core.logging import get_logger
from app.db.models import SnackSubscription
from app.integrations.gallabox import messages as m
from app.integrations.gallabox.sender import current_sender
from app.snacks import content as c
from app.snacks.config import SnacksConfig
from app.snacks.subs import aware, event, first, label, now

log = get_logger(__name__)

WINDOW = timedelta(hours=24)
WINDOW_MARGIN = timedelta(minutes=10)
SEND_ERRORS = (IntegrationError, ConfigurationError, ValueError)


def in_window(sub: SnackSubscription, at=None) -> bool:
    last = aware(sub.last_inbound_at)
    return last is not None and (at or now()) - last < WINDOW - WINDOW_MARGIN


async def _go(session, sub: SnackSubscription, what: str, send, detail: str,
              extra: dict | None = None) -> bool:
    try:
        await send(current_sender())
    except SEND_ERRORS as exc:
        log.error("snacks_send_failed", what=what, number=sub.number, error=str(exc))
        await event(session, sub, "send_failed", f"{what}: {exc}"[:300], data={"what": what})
        return False
    sub.last_outbound_at = now()
    await event(session, sub, "sent", detail, data={"what": what, **(extra or {})})
    return True


async def text(session, sub, body: str, *, what: str = "text") -> bool:
    return await _go(session, sub, what, lambda s: s.send_text(sub.whatsapp_number, body), body)


async def buttons(session, sub, body: str, choices, *, what: str = "buttons") -> bool:
    rows = [m.Button(id=b.id, title=b.title) for b in choices]
    shown = body + "  [" + " | ".join(b.title for b in choices) + "]"
    return await _go(session, sub, what,
                     lambda s: s.send_buttons(sub.whatsapp_number, body, rows), shown,
                     {"buttons": [[b.id, b.title] for b in choices]})


async def choose(session, sub, body: str, rows, *, button: str = "Choose",
                 section: str = "Options", what: str = "list") -> bool:
    """A WhatsApp list: up to 10 rows, each with a title and a line under it."""
    listed = [m.ListSection(title=section[:24], rows=[
        m.ListRow(id=r.id, title=r.title[:24], description=(r.description or "")[:72])
        for r in list(rows)[:10]])]
    shown = body + "  [" + " | ".join(r.title for r in rows) + "]"
    return await _go(session, sub, what,
                     lambda s: s.send_list(sub.whatsapp_number, body, listed,
                                           button_text=button[:20]), shown,
                     {"rows": [[r.id, r.title] for r in rows]})


async def link(session, sub, body: str, *, url: str, label: str, what: str = "link") -> bool:
    return await _go(session, sub, what,
                     lambda s: s.send_cta_url(sub.whatsapp_number, body, url=url,
                                              display_text=label),
                     f"{body}  [{label}]", {"link": url, "label": label})


def page_url(sub: SnackSubscription, view: str = "") -> str:
    base = f"{settings.public_base_url.rstrip('/')}/snacks/{sub.token}"
    return f"{base}?go={view}" if view else base


def pay_url(sub: SnackSubscription) -> str:
    return f"{settings.public_base_url.rstrip('/')}/snacks/pay/{sub.token}"


def template_values(sub: SnackSubscription, *, pay: bool = False) -> dict[str, str]:
    return {"name": first(sub) or "there", "link": pay_url(sub) if pay else page_url(sub),
            "number": sub.number, "kitchen": sub.outlet_name or "our kitchen"}


async def template(session, sub, name: str, values: dict[str, str], *, what: str) -> bool:
    from app.integrations.gallabox.templates import TemplateSpec
    from app.party import wa_templates

    if not name:
        await event(session, sub, "not_sent",
                    f"{what}: WhatsApp's 24-hour window is closed and no template is chosen "
                    "for it (Nudges tab)", data={"what": what})
        return False
    body, problem = await wa_templates.ready(name)
    if problem:
        await event(session, sub, "not_sent",
                    f"{what}: WhatsApp's 24-hour window is closed and {problem}",
                    data={"what": what, "template": name})
        return False
    known = wa_templates.CATALOGUE[name]
    args = [str(values.get(f) or "") for f in known.values]
    spec = TemplateSpec(name=name, category="UTILITY", trigger="sweet & snacks",
                        params=known.values, sample_body=body)
    return await _go(session, sub, what,
                     lambda s: s.send_template_only(sub.whatsapp_number, spec, *args),
                     f"[template {name}] " + wa_templates.fill(body, args), {"template": name})


async def update(session, sub: SnackSubscription, cfg: SnacksConfig, key: str, body: str, *,
                 values: dict | None = None) -> bool:
    """A delivery update or confirmation: the bot's own words inside
    WhatsApp's 24 hours, the template chosen for it after them."""
    if in_window(sub):
        return await text(session, sub, body, what=key)
    name = (cfg.update_templates or {}).get(key) or ""
    return await template(session, sub, name, {**template_values(sub), **(values or {})},
                          what=key)


async def shop_link(session, sub: SnackSubscription, cfg: SnacksConfig, body: str, *,
                    view: str = "", what: str = "shop_link", label: str = c.OPEN_SHOP) -> bool:
    """The snack shop page: its button inside the 24 hours, the review
    template (with the link) after them."""
    if in_window(sub):
        return await link(session, sub, body, url=page_url(sub, view), label=label, what=what)
    return await template(session, sub, cfg.review_template, template_values(sub), what=what)


async def pay_link(session, sub: SnackSubscription, cfg: SnacksConfig, body: str, *,
                   what: str = "payment", total: str = "") -> bool:
    if in_window(sub):
        return await link(session, sub, body, url=pay_url(sub), label=c.pay_label(total),
                          what=what)
    return await template(session, sub, cfg.payment_template, template_values(sub, pay=True),
                          what=what)


async def handover(sub: SnackSubscription, note: str) -> None:
    try:
        sender = current_sender()
        if hasattr(sender, "handover_to_agent"):
            await sender.handover_to_agent(sub.whatsapp_number, note=note)
    except Exception as exc:  # noqa: BLE001 - the team still sees the chat in Gallabox
        log.warning("snacks_handover_failed", number=sub.number, error=str(exc))


async def alert_team(session, sub: SnackSubscription, cfg: SnacksConfig, headline: str) -> int:
    from app.snacks import rules

    body = "\n".join(p for p in (
        f"🍬 Sweet & Snacks {sub.number}: {headline}",
        label(sub),
        f"{c.KINDS.get(sub.kind or '', 'Lead')} · {sub.postal_code or 'no PIN yet'}",
        f"Box: {rules.show(sub.box_total)}" if sub.items else "",
        f"Why: {sub.team_reason}" if sub.team_reason else "",
        f"{settings.public_base_url.rstrip('/')}/admin/snacks?sub={sub.number}",
    ) if p)
    told = 0
    for number in cfg.team_numbers:
        try:
            await current_sender().send_text(number, body)
            told += 1
        except Exception as exc:  # noqa: BLE001 - an alert never fails the customer's step
            log.warning("snacks_team_alert_failed", number_tail=number[-4:], error=str(exc))
    if cfg.team_numbers:
        await event(session, sub, "team",
                    f"Team alerted ({told} of {len(cfg.team_numbers)}): {headline}")
    return told
