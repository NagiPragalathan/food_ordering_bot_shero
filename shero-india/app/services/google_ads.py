"""Google Ads spend for Party Orders' dashboard: read live from the Google Ads
API (REST), which is the same source Google's Ads MCP server reads.

An admin sets, on Party Orders' Settings tab (or in .env), the ad account's
customer ID, the manager account's when access comes through one, which
campaigns are Party Orders' own (words in their names; empty: every campaign),
and the credentials: the JSON of a service account that was given access to the
ad account, or of a signed-in user (gcloud's application default credentials,
which the MCP server uses). Google dropped developer tokens in September 2026:
what counts is the API access level of the Google Cloud project the
credentials belong to, and a real ad account needs Explorer access or more.

Google keeps revising recent days, so the figure is always Google's current
one (kept CACHE_SECONDS), never a stored copy. Only a search is ever sent:
nothing here can change a campaign. Nothing here can break the dashboard
either: a failure comes back as an error message on the card.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from app.core import tenants
from app.core.config import is_unset, settings
from app.core.logging import get_logger

log = get_logger(__name__)

API = "https://googleads.googleapis.com"
# Always Google's own address: never the one written in the pasted JSON.
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/adwords"
TIMEOUT = httpx.Timeout(12.0, connect=5.0)
CACHE_SECONDS = 600
# A failure is kept a minute, so a broken connection does not slow every page.
ERROR_CACHE_SECONDS = 60
# How far back "all dates" goes: Google keeps daily figures about three years.
MAX_DAYS = 3 * 365

_cache: dict[tuple, tuple[float, "Report"]] = {}
_tokens: dict[str, tuple[float, str]] = {}


class GoogleAdsError(RuntimeError):
    """What went wrong, in words the Settings tab can show."""


@dataclass
class Campaign:
    name: str
    spend: Decimal = Decimal("0")
    impressions: int = 0
    clicks: int = 0
    conversions: float = 0.0


@dataclass
class Report:
    first: date
    last: date
    currency: str = ""
    # The campaigns counted, largest spend first.
    campaigns: list[Campaign] = field(default_factory=list)
    # Spend in the account that the campaign words left out.
    other: Decimal = Decimal("0")
    # The counted campaigns' spend on each day (the ad account's own days).
    by_day: dict[date, Decimal] = field(default_factory=dict)
    error: str | None = None

    @property
    def spend(self) -> Decimal:
        return sum((c.spend for c in self.campaigns), Decimal("0"))

    @property
    def clicks(self) -> int:
        return sum(c.clicks for c in self.campaigns)

    @property
    def impressions(self) -> int:
        return sum(c.impressions for c in self.campaigns)

    @property
    def conversions(self) -> float:
        return sum(c.conversions for c in self.campaigns)


# --- what is set -------------------------------------------------------------
def customer_id(raw: str) -> str:
    """"123-456-7890" -> "1234567890"; "" when it is not a customer ID."""
    digits = re.sub(r"[\s-]", "", raw or "")
    return digits if re.fullmatch(r"[0-9]{10}", digits) else ""


def configured() -> bool:
    return bool(customer_id(settings.google_ads_customer_id)) \
        and not is_unset(settings.google_ads_credentials_json)


def credentials(raw: str) -> dict:
    """The pasted JSON, checked. Raises GoogleAdsError saying what is missing."""
    try:
        found = json.loads(raw)
    except ValueError:
        raise GoogleAdsError("The credentials are not valid JSON. Paste the whole file.") from None
    kind = found.get("type") if isinstance(found, dict) else None
    needed = {"service_account": ("client_email", "private_key"),
              "authorized_user": ("client_id", "client_secret", "refresh_token")}.get(kind)
    if needed is None:
        raise GoogleAdsError("The credentials must be a service account key or a signed-in "
                             "user's credentials (\"type\": \"service_account\" or "
                             "\"authorized_user\").")
    missing = [name for name in needed if not found.get(name)]
    if missing:
        raise GoogleAdsError(f"The credentials have no {', '.join(missing)}.")
    return found


def matches(name: str) -> bool:
    """Whether a campaign is Party Orders': its name holds any of the
    comma-separated words (any case). No words: every campaign counts."""
    words = [w.strip().lower() for w in (settings.google_ads_campaign_match or "").split(",")]
    words = [w for w in words if w]
    return not words or any(w in name.lower() for w in words)


def clear_cache() -> None:
    _cache.clear()
    _tokens.clear()


# --- reading -----------------------------------------------------------------
async def report(first: date | None, last: date | None, today: date) -> Report | None:
    """The spend for first..last (both included, in the ad account's own time
    zone; None: as far back as MAX_DAYS, up to today). None when not set up."""
    if not configured():
        return None
    last = min(last or today, today)
    first = max(first or date.min, today - timedelta(days=MAX_DAYS))
    result = Report(first=first, last=last)
    if first > last:                    # dates that have not come yet
        return result
    account = customer_id(settings.google_ads_customer_id)
    manager = customer_id(settings.google_ads_login_customer_id)
    raw = settings.google_ads_credentials_json
    key = (tenants.current().key, account, manager, settings.google_ads_campaign_match,
           hashlib.sha256(raw.encode()).hexdigest(), first, last)
    hit = _cache.get(key)
    if hit and time.monotonic() < hit[0]:
        return hit[1]

    try:
        rows = await _search(account, manager, raw, (
            "SELECT campaign.id, campaign.name, customer.currency_code, segments.date, "
            "metrics.cost_micros, metrics.impressions, metrics.clicks, metrics.conversions FROM campaign "
            f"WHERE segments.date BETWEEN '{first.isoformat()}' AND '{last.isoformat()}'"))
        # One row per campaign and day.
        found: dict[str, Campaign] = {}
        for row in rows:
            metrics, about = row.get("metrics") or {}, row.get("campaign") or {}
            name = about.get("name") or ""
            campaign = found.setdefault(str(about.get("id") or name), Campaign(name=name))
            spend = Decimal(str(metrics.get("costMicros") or 0)) / 1_000_000
            campaign.spend += spend
            campaign.impressions += int(metrics.get("impressions") or 0)
            campaign.clicks += int(metrics.get("clicks") or 0)
            campaign.conversions += float(metrics.get("conversions") or 0)
            result.currency = result.currency or (row.get("customer") or {}).get(
                "currencyCode", "")
            on = (row.get("segments") or {}).get("date")
            if on and spend and matches(name):
                on = date.fromisoformat(on)
                result.by_day[on] = result.by_day.get(on, Decimal("0")) + spend
        for campaign in found.values():
            if not campaign.spend and not campaign.impressions:
                continue                # did not run in these dates
            if matches(campaign.name):
                result.campaigns.append(campaign)
            else:
                result.other += campaign.spend
        result.campaigns.sort(key=lambda c: -c.spend)
    except Exception as exc:  # noqa: BLE001 - the card shows it; the page still loads
        log.warning("google_ads_failed", account=account, error=str(exc)[:300])
        result = Report(first=first, last=last, error=(
            str(exc) if isinstance(exc, GoogleAdsError)
            else "Google Ads did not answer. It is tried again in a minute.")[:300])
    if len(_cache) > 500:
        _cache.clear()
    _cache[key] = (time.monotonic() + (ERROR_CACHE_SECONDS if result.error else CACHE_SECONDS),
                   result)
    return result


async def _search(account: str, manager: str, raw: str, query: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        headers = {"Authorization": f"Bearer {await _access_token(client, raw)}"}
        if manager:
            headers["login-customer-id"] = manager
        res = await client.post(
            f"{API}/{settings.google_ads_api_version}/customers/{account}/googleAds:searchStream",
            json={"query": query}, headers=headers)
    body = _json(res)
    if res.status_code != 200:
        if res.status_code == 401:
            _tokens.clear()
        raise GoogleAdsError(_problem(body, res.status_code))
    return [row for batch in (body if isinstance(body, list) else [body])
            for row in batch.get("results") or []]


async def _access_token(client: httpx.AsyncClient, raw: str) -> str:
    key = hashlib.sha256(raw.encode()).hexdigest()
    hit = _tokens.get(key)
    if hit and time.monotonic() < hit[0]:
        return hit[1]
    found = credentials(raw)
    if found["type"] == "service_account":
        form = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": _assertion(found)}
    else:
        form = {"grant_type": "refresh_token", "client_id": found["client_id"],
                "client_secret": found["client_secret"],
                "refresh_token": found["refresh_token"]}
    res = await client.post(TOKEN_URL, data=form)
    body = _json(res)
    if res.status_code != 200 or not body.get("access_token"):
        reason = body.get("error_description") or body.get("error") or f"HTTP {res.status_code}"
        raise GoogleAdsError(f"Google refused the sign-in: {reason}")
    _tokens[key] = (time.monotonic() + max(0, int(body.get("expires_in") or 3600) - 120),
                    body["access_token"])
    return body["access_token"]


def _assertion(found: dict) -> str:
    """The signed request a service account trades for an access token."""
    def part(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    now = int(time.time())
    signed = part(b'{"alg":"RS256","typ":"JWT"}') + b"." + part(json.dumps({
        "iss": found["client_email"], "scope": SCOPE, "aud": TOKEN_URL,
        "iat": now, "exp": now + 3600}).encode())
    try:
        key = serialization.load_pem_private_key(found["private_key"].encode(), password=None)
        signature = key.sign(signed, padding.PKCS1v15(), hashes.SHA256())
    except (ValueError, TypeError, AttributeError):
        raise GoogleAdsError("The service account's private key cannot be read. "
                             "Paste the whole key file.") from None
    return (signed + b"." + part(signature)).decode()


def _json(res: httpx.Response):
    try:
        return res.json()
    except ValueError:
        return {}


# Google's error codes the person connecting can act on.
HINTS = {
    "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION":
        "The Google Cloud project has only Test access to the Google Ads API. Ask for Explorer "
        "or Basic access on the project's Google Ads API page.",
    "USER_PERMISSION_DENIED":
        "These credentials have no access to this ad account. Add their email in Google Ads "
        "under Admin > Access and security, or fill in the manager account's ID.",
    "CUSTOMER_NOT_FOUND": "Google Ads knows no account with this customer ID.",
    "CUSTOMER_NOT_ENABLED": "This ad account is not active in Google Ads.",
    "REQUESTED_METRICS_FOR_MANAGER":
        "This is a manager account's ID. Enter the ad account's own ID, and this one as the "
        "manager account.",
}


def _problem(body, status: int) -> str:
    if isinstance(body, list):          # searchStream answers with a list
        body = body[0] if body else {}
    error = body.get("error") if isinstance(body, dict) else None
    error = error if isinstance(error, dict) else {}
    message = error.get("message") or f"HTTP {status}"
    for detail in error.get("details") or []:
        for item in detail.get("errors") or []:
            for code in (item.get("errorCode") or {}).values():
                if code in HINTS:
                    return HINTS[code]
            message = item.get("message") or message
    return f"Google Ads: {message}"
