"""Gallabox resends a message it thinks we missed. The resend is recognised
before anything answers it: the welcome menu goes once, the ordering bot
answers once, and a message the bot leaves to the team is not recorded."""

from __future__ import annotations

from sqlalchemy import func, select

from app.db.models import InboundMessage
from tests.services.test_welcome_menu import PHONE, menu_on  # noqa: F401 - fixture


async def _webhook(session, monkeypatch, message_id: str, body: str) -> list:
    from app.api.routes import webhooks_gallabox
    from app.integrations.gallabox.sender import use_sender
    from tests.conversation.test_happy_path import FakeGallabox

    monkeypatch.setattr(webhooks_gallabox, "verify_gallabox_token", lambda t: True)
    fake = _webhook.fake = getattr(_webhook, "fake", None) or FakeGallabox()

    class FakeRequest:
        headers: dict = {}

        async def json(self):
            return {"whatsapp": {"from": PHONE, "id": message_id, "type": "text",
                                 "text": {"body": body}}}
    before = len(fake.sent)
    with use_sender(fake):
        await webhooks_gallabox.gallabox_webhook(FakeRequest(), session=session,
                                                 authorization="t", x_gallabox_token=None,
                                                 x_webhook_secret=None, token=None)
    return fake.sent[before:]


async def test_a_resent_message_gets_the_menu_once(session, menu_on, monkeypatch):  # noqa: F811
    _webhook.fake = None
    assert [m.kind for m in await _webhook(session, monkeypatch, "wamid.A1", "Hi")] == ["buttons"]
    # The same message again (Gallabox's retry): nothing more is sent.
    assert await _webhook(session, monkeypatch, "wamid.A1", "Hi") == []
    count = await session.scalar(select(func.count()).select_from(InboundMessage))
    assert count == 1


async def test_a_message_left_to_the_team_is_not_recorded(session, menu_on,  # noqa: F811
                                                          monkeypatch):
    _webhook.fake = None
    await _webhook(session, monkeypatch, "wamid.B1", "Hi")          # the menu
    assert await _webhook(session, monkeypatch, "wamid.B2", "hello?") == []
    ids = (await session.execute(select(InboundMessage.provider_message_id))).scalars().all()
    assert ids == ["wamid.B1"]
