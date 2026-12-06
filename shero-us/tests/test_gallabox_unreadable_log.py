"""What is logged about a Gallabox webhook the bot could not read: its shape
and, for an "interaction" event, what kind it is. Never the customer's number
or words (api/routes/webhooks_gallabox.py)."""

from __future__ import annotations

from datetime import datetime, timezone

from app.api.routes import webhooks_gallabox as hook
from app.db.models import Customer, NudgeSend

BODY = {"id": "evt-1", "timestamp": "1765000000", "message": {"recipient_id": "17325550111"},
        "recipient_id": "17325550111", "localMessageId": "gbx-msg-9", "accountId": "acc",
        "channelId": "chan", "interaction": "button_reply", "reply": {"text": "Order Food"}}


async def test_an_interaction_is_described_without_its_text_or_number(session):
    person = Customer(whatsapp_number="17325550111", name="Asha Rao")
    session.add(person)
    await session.flush()
    session.add(NudgeSend(customer_id=person.id, kind="stage", stage="Cart Created", attempt=1,
                          template="shero_nudge_x", status="sent",
                          sent_at=datetime.now(timezone.utc), provider_message_id="gbx-msg-9"))
    await session.flush()

    found = await hook._interaction(session, BODY)
    assert found == {"kind": "button_reply", "nudge_button": True, "text_length": 10,
                     "answers_a_nudge": 1}
    logged = str(found) + str(hook._shape(BODY)) + str(hook._status_words(BODY))
    assert "17325550111" not in logged and "Order Food" not in logged

    other = await hook._interaction(session, {**BODY, "localMessageId": "someone-else",
                                              "reply": {"text": "We will call you at 5, Asha"},
                                              "interaction": "a value with spaces 17325550111"})
    assert other == {"kind": "other", "nudge_button": False, "text_length": 27,
                     "answers_a_nudge": 0}
    assert await hook._interaction(session, {"id": "x"}) is None
