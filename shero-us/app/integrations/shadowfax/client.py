"""Shadowfax's forward-logistics API, for SMO India's second rider partner.

Booked from Mark ready (services/shadowfax_booking.py): a marketplace order is
created with the kitchen as the pickup and the customer as the drop, and the
AWB comes back on it. Cancel booking cancels it. Status changes arrive as
pushes (api/routes/webhooks_shadowfax.py); Check rider asks the tracking API.
https://developer.shadowfax.in/docs/forward-logistics/quickstart

Auth is a static token (`Authorization: Token <token>`) from the Shadowfax 360
portal. Staging and production have separate tokens and base URLs; staging
creates no real pickup. Shadowfax answers a refusal with HTTP 200 and
message "Failure", so the message is checked, not only the status code.
"""

from __future__ import annotations

from decimal import Decimal

import httpx

from app.core import tenants
from app.core.config import settings
from app.core.exceptions import IntegrationError
from app.core.logging import get_logger

log = get_logger(__name__)

TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class ShadowfaxError(IntegrationError):
    def __init__(self, message: str, *, status_code: int | None = None,
                 payload: object | None = None) -> None:
        super().__init__("shadowfax", message, status_code=status_code, payload=payload)


def configured() -> bool:
    """SMO India has a Shadowfax token (Shadowfax does not serve the US)."""
    return tenants.current().key == tenants.DST.key and bool(settings.shadowfax_token.strip())


def staging() -> bool:
    return "staging" in settings.shadowfax_base_url


def _url(path: str) -> str:
    return settings.shadowfax_base_url.rstrip("/") + "/" + path.lstrip("/")


def _plain(value):
    """Decimals (money read from the database) as plain numbers, for JSON."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _refusal(body) -> str:
    """Shadowfax's own words for a refusal, short."""
    if not isinstance(body, dict):
        return str(body)[:300]
    parts = [str(body.get("message") or body.get("responseMsg") or "")]
    errors = body.get("errors")
    if isinstance(errors, dict):
        parts += [f"{k}: {' '.join(map(str, v)) if isinstance(v, list) else v}"
                  for k, v in errors.items()]
    elif errors:
        parts.append(str(errors))
    return " ".join(p for p in parts if p)[:300] or str(body)[:300]


async def request(method: str, path: str, *, json: dict | None = None):
    if not configured():
        raise ShadowfaxError("Shadowfax is not connected: set DST_SHADOWFAX_TOKEN on the server.")
    if settings.is_production and staging():
        # The live site booking on Shadowfax's test system: no rider would come.
        raise ShadowfaxError("Shadowfax points at its staging (test) system on the live site: "
                             "set DST_SHADOWFAX_BASE_URL to https://dale.shadowfax.in/api.")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.request(
                method, _url(path), json=_plain(json),
                headers={"Authorization": f"Token {settings.shadowfax_token.strip()}",
                         "Content-Type": "application/json"})
    except httpx.HTTPError as exc:
        raise ShadowfaxError(f"Shadowfax not reachable: {exc.__class__.__name__}") from exc
    try:
        body = response.json()
    except ValueError:
        body = response.text[:300]
    if response.status_code == 429:
        raise ShadowfaxError("Shadowfax is busy (too many requests); try again in a minute",
                             status_code=429)
    if response.status_code >= 300:
        raise ShadowfaxError(f"Shadowfax answered {response.status_code}: {_refusal(body)}",
                             status_code=response.status_code, payload=body)
    if isinstance(body, dict) and str(body.get("message") or "").lower() == "failure":
        raise ShadowfaxError(_refusal(body), status_code=response.status_code, payload=body)
    return body if isinstance(body, dict) else {}


# --- the calls -------------------------------------------------------------------------------
async def create_order(payload: dict) -> dict:
    """Create a forward order; its `data` (with awb_number) comes back."""
    body = await request("POST", "v3/clients/orders/", json=payload)
    data = body.get("data") or {}
    if not data.get("awb_number"):
        raise ShadowfaxError("no AWB came back: " + _refusal(body), payload=body)
    return data


async def cancel_order(request_id: str, remarks: str = "Cancelled by the kitchen team") -> dict:
    """Cancel by AWB (or client order id). Cancelled orders cannot be reopened."""
    body = await request("POST", "v3/clients/orders/cancel/",
                         json={"request_id": request_id, "cancel_remarks": remarks})
    code = body.get("responseCode")
    if code not in (None, 200, "200"):
        raise ShadowfaxError(_refusal(body), payload=body)
    return body


async def track(awb: str) -> dict:
    """The order's latest status and its tracking events."""
    return await request("GET", f"v4/clients/orders/{awb}/track/")


def tracking(body: dict) -> dict:
    """The parts of a tracking answer the pages show: the latest status, where
    the parcel is, the rider, and every event (newest first) for the Track
    rider page."""
    order = body.get("order_details") or {}
    order = order if isinstance(order, dict) else {}
    events = body.get("tracking_details") or []
    events = [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []
    last = events[-1] if events else {}

    def first(row: dict, *keys) -> str:
        return next((str(row[k]).strip() for k in keys if row.get(k) not in (None, "")), "")

    timeline = [{"at": first(e, "created", "created_at", "timestamp", "update_time", "date",
                             "time") or None,
                 "status": first(e, "status", "status_display", "status_id") or None,
                 "detail": first(e, "remarks") or None,
                 "location": first(e, "location", "current_location") or None}
                for e in events]
    timeline.reverse()
    return {"status": str(order.get("status_display") or order.get("status")
                          or last.get("status") or ""),
            "status_id": str(order.get("status") or last.get("status_id") or ""),
            "location": str(last.get("location") or ""),
            "remarks": str(last.get("remarks") or ""),
            "rider": first(order, "rider_name") or first(last, "rider_name"),
            "rider_contact": first(order, "rider_contact", "rider_phone")
                             or first(last, "rider_contact", "rider_phone"),
            "tracking_url": first(order, "tracking_url", "track_url", "tracking_link"),
            "events": timeline[:40]}
