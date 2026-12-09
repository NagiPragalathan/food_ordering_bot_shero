"""Meta ad spend for the dashboard: read live from the Marketing API.

Each business sets, on its own Settings page, the ad account its campaigns run
in, a token that may read it (ads_read; a system user token never expires),
and which campaigns are its own: the India account carries KOB, SMO India and
Sweets & Snacks side by side, told apart only by campaign name. Empty: the
dashboard shows no spend card.

Meta keeps revising a day's spend for a day or two (late attribution), so the
figure is always Meta's current one, never a stored copy, and a range that
reaches into the last two days says so. Nothing here can break the dashboard:
any failure comes back as an error message on the card, never an exception.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from app.core import tenants
from app.core.config import is_unset, settings
from app.core.logging import get_logger

log = get_logger(__name__)

GRAPH = "https://graph.facebook.com/v21.0"
TIMEOUT = httpx.Timeout(12.0, connect=5.0)
# Days Meta may still revise: a range ending this recently is "still settling".
SETTLING_DAYS = 2
CACHE_SECONDS = 600
MAX_PAGES = 20

_cache: dict[tuple, tuple[float, "Spend"]] = {}


@dataclass
class Spend:
    total: Decimal = Decimal("0")
    currency: str = ""
    # (campaign name, spend), largest first: the campaigns counted.
    campaigns: list[tuple[str, Decimal]] = field(default_factory=list)
    # Spend in the account that no rule claimed, so nobody wonders where it went.
    other: Decimal = Decimal("0")
    settling: bool = False
    error: str | None = None


def configured() -> bool:
    return not is_unset(settings.meta_ads_token) and bool(_account())


def _account() -> str:
    raw = (settings.meta_ads_account_id or "").strip()
    return raw.removeprefix("act_") if raw.removeprefix("act_").isdigit() else ""


def matches(name: str, rules: str | None = None) -> bool:
    """Whether a campaign is this business's: its name holds any of the
    comma-separated words (any case). No words: every campaign counts."""
    words = [w.strip().lower() for w in (rules if rules is not None
                                         else settings.meta_ads_campaign_match or "").split(",")]
    words = [w for w in words if w]
    return not words or any(w in name.lower() for w in words)


def settling(last: date | None, today: date) -> bool:
    return last is None or last >= today - timedelta(days=SETTLING_DAYS - 1)


async def spend(first: date | None, last: date | None, rules: str | None = None) -> Spend | None:
    """This business's spend for the local dates first..last (both included;
    None: all time). None when not set up. `rules` picks the campaigns in
    place of META_ADS_CAMPAIGN_MATCH (SFT's own words, in SMO US's account)."""
    if not configured():
        return None
    account = _account()
    today = datetime.now(ZoneInfo(settings.default_timezone)).date()
    rules = rules if rules is not None else settings.meta_ads_campaign_match
    key = (tenants.current().key, account, rules, first, last)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]

    params: dict[str, str] = {"level": "campaign", "fields": "campaign_name,spend,account_currency",
                              "limit": "500"}
    if first is None and last is None:
        params["date_preset"] = "maximum"
    else:
        params["time_range"] = json.dumps({
            "since": (first or date(2015, 1, 1)).isoformat(),
            "until": min(last or today, today).isoformat()})

    result = Spend(settling=settling(last, today))
    try:
        rows = await _fetch(account, params)
    except Exception as exc:  # the card shows it; the page still loads
        log.warning("ad_spend_failed", account=account, error=str(exc)[:300])
        result.error = str(exc)[:200]
        return result

    for row in rows:
        amount = Decimal(str(row.get("spend") or "0"))
        result.currency = result.currency or row.get("account_currency", "")
        name = row.get("campaign_name") or ""
        if matches(name, rules):
            result.campaigns.append((name, amount))
            result.total += amount
        else:
            result.other += amount
    result.campaigns.sort(key=lambda c: -c[1])
    _cache[key] = (time.monotonic(), result)
    if len(_cache) > 500:
        _cache.clear()
    return result


async def _fetch(account: str, params: dict[str, str]) -> list[dict]:
    # The token goes in a header, never the URL, so it cannot land in a log line.
    headers = {"Authorization": f"Bearer {settings.meta_ads_token}"}
    rows: list[dict] = []
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        after = None
        for _ in range(MAX_PAGES):
            page = {**params, **({"after": after} if after else {})}
            res = await client.get(f"{GRAPH}/act_{account}/insights", params=page, headers=headers)
            body = res.json() if res.content else {}
            if res.status_code != 200 or "error" in body:
                message = (body.get("error") or {}).get("message") or f"HTTP {res.status_code}"
                raise RuntimeError(f"Meta: {message}")
            rows.extend(body.get("data") or [])
            after = (body.get("paging") or {}).get("cursors", {}).get("after") \
                if (body.get("paging") or {}).get("next") else None
            if not after:
                break
    return rows
