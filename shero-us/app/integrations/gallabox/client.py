"""Gallabox WhatsApp client.

Auth is a static apiKey/apiSecret header pair (Gallabox > Settings > API Keys).

Endpoint shapes below match Gallabox's public dev API. They are isolated in
this one module on purpose: if the client's Gallabox plan exposes a different
route, only this file changes - the bot engine talks in terms of
`send_text` / `send_buttons` / `send_template`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from app.core.config import is_unset, settings
from app.core.exceptions import IntegrationError
from app.core.logging import get_logger
from app.integrations.base import ApiClient
from app.integrations.gallabox import messages as m
from app.integrations.gallabox.templates import TemplateSpec, render

log = get_logger(__name__)

# The channel (WhatsApp number) to send from instead of the business's own,
# for the rest of this task: Shero Food Training may have a number of its
# own in the same Gallabox account (app/sft/sending.py).
_channel: ContextVar[str | None] = ContextVar("gallabox_channel", default=None)


def channel_id() -> str:
    """The channel sends go out on: an override, or the business's own."""
    return _channel.get() or settings.gallabox_channel_id


@contextmanager
def use_channel(channel: str | None) -> Iterator[None]:
    """Send from `channel` inside this block (None or "": the business's own)."""
    token = _channel.set(channel or None)
    try:
        yield
    finally:
        _channel.reset(token)


class GallaboxClient(ApiClient):
    service = "gallabox"

    def __init__(self) -> None:
        super().__init__(base_url=settings.gallabox_base_url)

    async def default_headers(self) -> dict[str, str]:
        return {
            "apiKey": settings.gallabox_api_key,
            "apiSecret": settings.gallabox_api_secret,
            "Content-Type": "application/json",
        }

    # -- core send ------------------------------------------------------------
    async def _send(self, to: str, whatsapp_block: dict, *, name: str | None = None) -> dict:
        payload = {
            "channelId": channel_id(),
            "channelType": "whatsapp",
            "recipient": {"phone": normalise_phone(to), **({"name": name} if name else {})},
            "whatsapp": whatsapp_block,
        }
        result = await self.post("/messages/whatsapp", json=payload)
        log.info("whatsapp_sent", to=mask_phone(to), kind=whatsapp_block.get("type"))
        return result or {}

    # -- convenience wrappers used by the conversation engine -----------------
    async def send_text(self, to: str, body: str, *, name: str | None = None) -> dict:
        return await self._send(to, m.text_message(body), name=name)

    async def send_buttons(self, to: str, body: str, buttons: list[m.Button], *,
                           header: str | None = None, footer: str | None = None) -> dict:
        return await self._send(to, m.button_message(body, buttons, header=header, footer=footer))

    async def send_list(self, to: str, body: str, sections: list[m.ListSection], *,
                        button_text: str = "Choose", header: str | None = None,
                        footer: str | None = None) -> dict:
        return await self._send(
            to, m.list_message(body, sections, button_text=button_text,
                               header=header, footer=footer)
        )

    async def send_cta_url(self, to: str, body: str, *, url: str,
                           display_text: str, header: str | None = None,
                           footer: str | None = None) -> dict:
        return await self._send(to, m.cta_url_message(
            body, url=url, display_text=display_text,
            header=header, footer=footer))

    async def send_document(self, to: str, *, url: str, filename: str,
                            caption: str | None = None) -> dict:
        """A file (the SFT brochure PDF) the customer taps to open.

        WhatsApp fetches `url` itself when it delivers the message, so it
        must be public."""
        return await self._send(to, m.document_message(url, filename=filename, caption=caption))

    async def request_location(self, to: str, body: str) -> dict:
        return await self._send(to, m.location_request_message(body))

    async def send_product_list(self, to: str, sections: list[dict], *, header: str,
                                body: str, footer: str | None = None) -> dict:
        return await self._send(
            to,
            m.product_list_message(settings.meta_catalog_id, sections,
                                   header=header, body=body, footer=footer),
        )

    async def send_template(self, to: str, spec: TemplateSpec, *values: object,
                            button_value: str | None = None) -> dict:
        """Send an approved template; otherwise the same message as ordinary
        text (see fallback.py), so the customer always gets it.

        Gallabox accepts a send for an unapproved template and drops it
        silently, so approval is checked before sending rather than inferred
        from an error. A template Gallabox refuses outright falls back too.
        """
        # Imported here: template_status reads the template list through
        # this client, so importing it at module level would be circular.
        from app.integrations.gallabox import fallback, template_status

        payload = render(spec, *values, button_value=button_value)  # validates the values
        if await template_status.is_approved(spec.name):
            try:
                return await self._send(to, payload)
            except IntegrationError as exc:
                log.error("template_send_failed_using_text", template=spec.name,
                          error=str(exc))
        else:
            log.info("template_not_approved_using_text", template=spec.name)
        return await self._send(to, fallback.message(spec, tuple(values), button_value))

    async def send_template_only(self, to: str, spec: TemplateSpec, *values: object,
                                 button_value: str | None = None) -> dict:
        """Send the template and nothing else: no text fallback.

        For messages that go outside the 24-hour window (services/nudges),
        where WhatsApp drops ordinary text, so a fallback would only look
        like it worked. The caller checks approval first; a refusal raises.
        """
        return await self._send(to, render(spec, *values, button_value=button_value))

    # -- agent handover (spec step 5, "Talk to Us") ---------------------------
    async def handover_to_agent(self, to: str, *, note: str | None = None,
                                conversation_id: str | None = None) -> dict:
        """Assign the chat to the business's handover person in Gallabox
        (GALLABOX_HANDOVER_USER_ID), so it is in their inbox.

        By the chat's own conversation id (Assign Conversation), from the
        message being answered. Never "by phone": on 2026-11-30 Gallabox's
        .../conversations/phone/<number>/unassign ignored the number and
        changed the channel's newest chat instead - someone else's.
        """
        conversation = conversation_id or conversation_for(to)
        user = (settings.gallabox_handover_user_id or "").strip()
        problem = ("no Gallabox conversation id for this chat" if not conversation
                   else "GALLABOX_HANDOVER_USER_ID is not set (DST_ for DST India): "
                        "the Gallabox person who takes Talk to Us chats" if is_unset(user)
                   else "GALLABOX_ACCOUNT_ID is not set" if is_unset(settings.gallabox_account_id)
                   else None)
        if problem:
            # The customer has already been told someone is coming; log loudly
            # so ops pick the chat up in Gallabox rather than dropping it.
            log.error("handover_failed", to=mask_phone(to), error=problem, note=note)
            return {}
        try:
            result = await self.post(
                f"/accounts/{settings.gallabox_account_id}/conversations/{conversation}/assign",
                json={"userId": user}) or {}
        except Exception as exc:  # noqa: BLE001 - handover must never break the chat
            log.error("handover_failed", to=mask_phone(to), error=str(exc)[:300], note=note)
            return {}
        got = str(result.get("assigneeId") or result.get("userId") or "")
        if got and got != user:
            log.error("handover_failed", to=mask_phone(to), note=note,
                      error=f"Gallabox assigned the chat to {got}, not {user}")
            return result
        log.info("handed_over_in_gallabox", to=mask_phone(to), conversation=conversation,
                 user=user, note=note)
        return result


# The Gallabox chat of the message being handled (webhooks_gallabox.py), so a
# handover during it acts on that chat only. Each webhook runs in its own
# context: nothing carries over to another customer's message.
_conversation: ContextVar[tuple[str, str] | None] = ContextVar("gallabox_conversation",
                                                                default=None)


def remember_conversation(number: str, conversation_id: str) -> None:
    _conversation.set((normalise_phone(number), conversation_id) if conversation_id else None)


def conversation_for(number: str) -> str | None:
    """The chat id of the message being handled, when it is this number's."""
    current = _conversation.get()
    if current and current[0] == normalise_phone(number):
        return current[1]
    return None


def normalise_phone(raw: str) -> str:
    """Strip to digits only - the format Gallabox/WhatsApp expect (E.164, no +)."""
    return "".join(ch for ch in (raw or "") if ch.isdigit())


def mask_phone(raw: str) -> str:
    """Log-safe phone: keep the last 4 digits only."""
    digits = normalise_phone(raw)
    return f"***{digits[-4:]}" if len(digits) >= 4 else "***"


gallabox = GallaboxClient()
