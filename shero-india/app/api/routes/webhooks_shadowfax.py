"""Shadowfax status pushes, the one URL on the Shadowfax 360 portal:

    https://india.shero.in/dst/webhooks/shadowfax

(Integrations -> Webhooks -> Add New Webhook: Integration Type "FWD
Marketplace", Authorisation Present = Yes, Token Number =
DST_SHADOWFAX_WEBHOOK_TOKEN.) It is under SMO India's prefix, so SMO India's
settings and database answer it.

Party orders (client order id PO-...) are updated here (app/party/shadowfax.py).
Every other push is for SMO India's food ordering, which Shero-US still serves,
so it is passed on unchanged - body and token - to DST_SHADOWFAX_FORWARD_URL
(https://smo.shero.us/dst/webhooks/shadowfax).

Shadowfax's docs do not say how the token is sent, so it is accepted as
`Authorization: <token>`, `Token <token>` or `Bearer <token>`, or an
`X-Token`/`token` header. A push without it is refused before anything is
read. Shadowfax does not retry, so every accepted push answers 200.
"""

from __future__ import annotations

import hmac

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import get_session
from app.party import shadowfax as party_shadowfax

log = get_logger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])

FORWARD_TIMEOUT = httpx.Timeout(8.0, connect=3.0)   # Shadowfax waits 10 s
# Set on a push this service passes on: one that comes back is never sent again.
FORWARDED = "x-shero-forwarded"


def presented_token(request: Request) -> str:
    for header in ("authorization", "x-token", "token"):
        value = (request.headers.get(header) or "").strip()
        if value:
            scheme, _, rest = value.partition(" ")
            return rest.strip() if scheme.lower() in ("token", "bearer") and rest else value
    return ""


async def forward(body: bytes, token: str, *, again: bool = False) -> str:
    url = settings.shadowfax_forward_url.strip()
    if not url:
        return "not a party order (no forward URL set)"
    if again:
        log.error("shadowfax_forward_loop", reason="a forwarded push came back")
        return "not forwarded (it was already forwarded once)"
    if not url.lower().startswith("https://"):
        # The token goes with it: never over plain http.
        log.error("shadowfax_forward_refused", reason="forward URL is not https")
        return "not forwarded (the forward URL must be https)"
    try:
        async with httpx.AsyncClient(timeout=FORWARD_TIMEOUT, follow_redirects=False) as client:
            answer = await client.post(url, content=body, headers={
                "Authorization": f"Token {token}", "Content-Type": "application/json",
                FORWARDED: "1"})
    except httpx.HTTPError as exc:
        log.error("shadowfax_forward_failed", error=exc.__class__.__name__)
        return "forward failed"
    if not answer.is_success:
        # Shadowfax does not retry: this update is lost for SMO India.
        log.error("shadowfax_forward_refused", status=answer.status_code)
    return f"forwarded ({answer.status_code})"


@router.post("/shadowfax", name="shadowfax_webhook", status_code=status.HTTP_200_OK)
async def shadowfax_webhook(request: Request,
                            session: AsyncSession = Depends(get_session)) -> dict:
    expected = settings.shadowfax_webhook_token.strip()
    if not expected:
        log.warning("shadowfax_webhook_refused", reason="no webhook token set here")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Shadowfax is not set up here")
    token = presented_token(request)
    if not hmac.compare_digest(token.encode(), expected.encode()):
        log.warning("shadowfax_webhook_rejected", reason="bad token")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad token")
    body = await request.body()
    try:
        push = await request.json()
    except ValueError:
        return {"status": "ignored", "reason": "not JSON"}
    if not isinstance(push, dict):
        return {"status": "ignored", "reason": "not an object"}
    ref = str(push.get("client_order_id") or push.get("order_id") or "")
    if party_shadowfax.is_party(ref):
        outcome = await party_shadowfax.apply_push(session, push)
    else:
        outcome = await forward(body, token, again=bool(request.headers.get(FORWARDED)))
    log.info("shadowfax_webhook_received", outcome=outcome, ref=ref,
             status_id=str(push.get("status_id") or ""))
    return {"status": outcome}
