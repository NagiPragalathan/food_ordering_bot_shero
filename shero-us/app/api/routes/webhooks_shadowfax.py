"""Shadowfax status pushes for SMO India's Shadowfax bookings.

Registered on the Shadowfax 360 portal (Integrations -> Webhooks -> Add New
Webhook, Integration Type "FWD Marketplace"), with Authorisation Present = Yes
and its Token Number = DST_SHADOWFAX_WEBHOOK_TOKEN. The URL is under SMO India's
prefix, so its own settings and database answer it:

    https://<domain>/dst/webhooks/shadowfax

Shadowfax's push body is a template set per client, and its docs do not say
how the token is sent, so it is accepted as `Authorization: <token>`,
`Token <token>` or `Bearer <token>`, or an `X-Token`/`token` header. A push
without it is refused before anything is read. Shadowfax does not retry, so
every accepted push answers 200, even one that matches no booking.
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import get_session, session_scope
from app.services import shadowfax_booking

log = get_logger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def presented_token(request: Request) -> str:
    for header in ("authorization", "x-token", "token"):
        value = (request.headers.get(header) or "").strip()
        if value:
            scheme, _, rest = value.partition(" ")
            return rest.strip() if scheme.lower() in ("token", "bearer") and rest else value
    return ""


@router.post("/shadowfax", name="shadowfax_webhook", status_code=status.HTTP_200_OK)
async def shadowfax_webhook(request: Request,
                            session: AsyncSession = Depends(get_session)) -> dict:
    expected = settings.shadowfax_webhook_token.strip()
    if not shadowfax_booking.enabled() or not expected:
        log.warning("shadowfax_webhook_refused", reason="Shadowfax is not set up here")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Shadowfax is not set up here")
    if not hmac.compare_digest(presented_token(request).encode(), expected.encode()):
        log.warning("shadowfax_webhook_rejected", reason="bad token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad token")
    try:
        payload = await request.json()
    except ValueError:
        return {"status": "ignored", "reason": "not JSON"}
    if not isinstance(payload, dict):
        return {"status": "ignored", "reason": "not an object"}
    outcome = await shadowfax_booking.apply_push(session, payload)
    if outcome == shadowfax_booking.NO_BOOKING:
        # One Shadowfax account, one webhook URL: a business on this one's
        # WhatsApp number with the same token (S&S India on SMO India's) has
        # its bookings in its own database.
        here = tenants.current()
        for guest in tenants.enabled():
            if guest.channel_of != here.key:
                continue
            with tenants.use(guest):
                if settings.shadowfax_webhook_token.strip() != expected:
                    continue
                async with session_scope() as own:
                    outcome = await shadowfax_booking.apply_push(own, payload)
            if outcome != shadowfax_booking.NO_BOOKING:
                break
    log.info("shadowfax_webhook_received", outcome=outcome,
             awb=str(payload.get("awb_number") or ""), status_id=str(payload.get("status_id") or ""))
    return {"status": outcome}
