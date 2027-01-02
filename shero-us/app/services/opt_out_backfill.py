"""Who already said STOP before services/opt_out.py existed (2 Jan 2027).

Before then a STOP only reached the one flow that happened to hear it, and
often none. This finds the clear STOPs already on record in one business's
database, so they can be put on the opt-out list (scripts/opt_out_backfill.py):

* a message the bot stored whose words are a STOP word ("STOP", "Stop
  Messages", "Stop promotions"...);
* a nudge answered STOP (NudgeSend.reply);
* an SFT lead moved to Lost because they asked to stop.

Not included: customers who only turned off marketing messages in WhatsApp's
own settings (Customer.nudges_opted_out_at is set for them too). That stops
nudges, which WhatsApp refuses anyway, but it is not a STOP to everything,
and they may still be ordering.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Customer, InboundMessage, NudgeSend, SftEvent, SftLead
from app.schemas.inbound import parse_inbound
from app.services import opt_out


async def past_stops(session: AsyncSession) -> dict[str, str]:
    """{last 10 digits: the number as stored} for everyone who said STOP."""
    found: dict[str, str] = {}

    def add(number: str | None) -> None:
        key = opt_out.key(number)
        if key:
            found.setdefault(key, number or "")

    for number, payload in await session.execute(
            select(InboundMessage.whatsapp_number, InboundMessage.payload)):
        try:
            event = parse_inbound(payload or {})
        except Exception:  # noqa: BLE001 - an old, odd payload is just skipped
            continue
        if opt_out.is_stop(event.reply_title) or opt_out.is_stop(event.text):
            add(number)

    for (number,) in await session.execute(
            select(Customer.whatsapp_number).join(NudgeSend, NudgeSend.customer_id == Customer.id)
            .where(NudgeSend.reply == "STOP").distinct()):
        add(number)

    for (number,) in await session.execute(
            select(SftLead.whatsapp_number).join(SftEvent, SftEvent.lead_id == SftLead.id)
            .where(SftEvent.kind == "stage", SftEvent.detail.like("%asked to stop%")).distinct()):
        add(number)
    return found
