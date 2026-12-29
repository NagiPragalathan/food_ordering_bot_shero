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
from datetime import date, datetime, timedelta, timezone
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


# What Ads Manager shows as a WhatsApp campaign's results, and a lead form's.
CONVERSATIONS = "onsite_conversion.messaging_conversation_started_7d"
# Instant-form leads only. "lead", "onsite_conversion.lead_grouped" and the
# "*_add_meta_leads" counts also hold the Lead events our own bot sends Meta for
# WhatsApp chats (SMO -03 WA, Nov-Dec 2026: 680 of them, with no form at all).
FORM_LEADS = ("leadgen_grouped",)
# A failed ad list is tried again after this long, so no page waits on it twice.
AD_MAP_RETRY_SECONDS = 600
AD_STATUSES = ["ACTIVE", "PAUSED", "DELETED", "ARCHIVED", "CAMPAIGN_PAUSED", "ADSET_PAUSED",
               "DISAPPROVED", "WITH_ISSUES", "IN_PROCESS", "PENDING_REVIEW", "PREAPPROVED",
               "PENDING_BILLING_INFO"]
AD_MAP_SECONDS = 3600
# The last ad list Meta gave, kept on the server's disk (data/, the database's
# volume) so a restart or a Meta refusal ("User request limit reached", 17 Dec
# 2026) reuses it instead of counting every ad lead as "ad not known".
AD_MAP_DIR = "data/cache"
# Set when the ad list could be read neither from Meta nor from disk, so a
# page can say the campaign split is unavailable instead of showing a wrong one.
_ad_map_missing: dict[tuple, bool] = {}


def _ad_map_file(key: tuple):
    from pathlib import Path
    return Path(AD_MAP_DIR) / f"meta_{key[0]}_{key[1]}_{key[2]}.json"


def _save_ad_map(key: tuple, found: dict[str, str]) -> None:
    try:
        path = _ad_map_file(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(found), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:            # a read-only disk (Vercel): keep going in memory
        log.warning("ad_map_save_failed", error=repr(exc)[:200])


def _load_ad_map(key: tuple) -> dict[str, str]:
    try:
        data = json.loads(_ad_map_file(key).read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def ad_map_missing() -> bool:
    """True when this business's ad list could not be read (Meta and disk both failed)."""
    if not configured():
        return False
    return _ad_map_missing.get(("ad_map", tenants.current().key, _account()), False)


@dataclass
class Campaign:
    """One campaign as Meta reports it for the dates."""
    name: str
    spend: Decimal = Decimal("0")
    # Chats started with the ad (Meta counts within 7 days of the click; one
    # person can start several), and lead-form leads.
    conversations: int = 0
    form_leads: int = 0


@dataclass
class AdSet:
    """One ad set as Meta reports it for the dates."""
    id: str
    name: str
    campaign: str
    spend: Decimal = Decimal("0")
    impressions: int = 0
    reach: int = 0
    link_clicks: int = 0
    conversations: int = 0
    form_leads: int = 0


@dataclass
class Spend:
    total: Decimal = Decimal("0")
    currency: str = ""
    # (campaign name, spend), largest first: the campaigns counted.
    campaigns: list[tuple[str, Decimal]] = field(default_factory=list)
    # The same campaigns with Meta's results, largest spend first.
    rows: list[Campaign] = field(default_factory=list)
    # Spend in the account that no rule claimed, so nobody wonders where it went.
    other: Decimal = Decimal("0")
    settling: bool = False
    error: str | None = None
    # When Meta was asked (UTC): the figure is Meta's as of then.
    as_of: datetime | None = None
    # The first day counted (None: Meta's whole lifetime), so "All time" can
    # say where it starts.
    since: date | None = None


def _action(row: dict, *kinds: str) -> int:
    total = 0
    for action in row.get("actions") or []:
        if action.get("action_type") in kinds:
            try:
                total += int(float(action.get("value") or 0))
            except (TypeError, ValueError):
                pass
    return total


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


async def spend(first: date | None, last: date | None, rules: str | None = None, *,
                fresh: bool = False) -> Spend | None:
    """This business's spend for the local dates first..last (both included;
    None: all time). None when not set up. `rules` picks the campaigns in
    place of META_ADS_CAMPAIGN_MATCH (SFT's own words, in SMO US's account).
    `fresh` asks Meta again instead of using the 10-minute copy."""
    if not configured():
        return None
    account = _account()
    today = datetime.now(ZoneInfo(settings.report_timezone)).date()
    rules = rules if rules is not None else settings.meta_ads_campaign_match
    key = (tenants.current().key, account, rules, first, last)
    hit = _cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]

    params: dict[str, str] = {"level": "campaign",
                              "fields": "campaign_name,spend,account_currency,actions",
                              "limit": "500"}
    if first is None and last is None:
        params["date_preset"] = "maximum"
    else:
        params["time_range"] = json.dumps({
            "since": (first or date(2015, 1, 1)).isoformat(),
            "until": min(last or today, today).isoformat()})

    result = Spend(settling=settling(last, today), as_of=datetime.now(timezone.utc), since=first)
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
            result.rows.append(Campaign(name=name, spend=amount,
                                        conversations=_action(row, CONVERSATIONS),
                                        form_leads=_action(row, *FORM_LEADS)))
            result.total += amount
        else:
            result.other += amount
    result.campaigns.sort(key=lambda c: -c[1])
    result.rows.sort(key=lambda c: -c.spend)
    _cache[key] = (time.monotonic(), result)
    if len(_cache) > 500:
        _cache.clear()
    return result


async def daily(first: date, last: date, rules: str | None = None, *,
                fresh: bool = False) -> dict[date, Decimal] | None:
    """This business's spend for each day first..last (Meta's days, its ad
    account's timezone), for the Dashboard's day-wise table. One ask, the
    campaigns per day (time_increment=1), cached as spend() is. None: not set
    up, or Meta could not be read (the table then shows no spend)."""
    if not configured() or last < first:
        return None
    account = _account()
    today = datetime.now(ZoneInfo(settings.report_timezone)).date()
    rules = rules if rules is not None else settings.meta_ads_campaign_match
    key = ("daily", tenants.current().key, account, rules, first, last)
    hit = _cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    params = {"level": "campaign", "fields": "campaign_name,spend", "time_increment": "1",
              "limit": "500",
              "time_range": json.dumps({"since": first.isoformat(),
                                        "until": min(last, today).isoformat()})}
    try:
        rows = await _fetch(account, params)
    except Exception as exc:  # the table goes without spend; the page still loads
        log.warning("ad_spend_daily_failed", account=account, error=str(exc)[:300])
        return None
    out: dict[date, Decimal] = {}
    for row in rows:
        if not matches(row.get("campaign_name") or "", rules):
            continue
        try:
            day = date.fromisoformat(row.get("date_start") or "")
        except ValueError:
            continue
        out[day] = out.get(day, Decimal("0")) + Decimal(str(row.get("spend") or "0"))
    _cache[key] = (time.monotonic(), out)
    return out


async def adsets(first: date | None, last: date | None, rules: str | None = None, *,
                 fresh: bool = False) -> list[AdSet] | None:
    """The ad sets of this business's campaigns for the dates, largest spend
    first, cached as spend() is. None: not set up, or Meta could not be read
    (the page then says so; the campaigns above still show)."""
    if not configured():
        return None
    account = _account()
    today = datetime.now(ZoneInfo(settings.report_timezone)).date()
    rules = rules if rules is not None else settings.meta_ads_campaign_match
    key = ("adsets", tenants.current().key, account, rules, first, last)
    hit = _cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]  # type: ignore[return-value]
    params = {"level": "adset", "limit": "500",
              "fields": "campaign_name,adset_id,adset_name,spend,impressions,reach,inline_link_clicks,actions"}
    if first is None and last is None:
        params["date_preset"] = "maximum"
    else:
        params["time_range"] = json.dumps({"since": (first or date(2015, 1, 1)).isoformat(),
                                           "until": min(last or today, today).isoformat()})
    try:
        rows = await _fetch(account, params)
        found = [AdSet(id=str(r.get("adset_id") or ""), name=r.get("adset_name") or "",
                       campaign=r.get("campaign_name") or "", spend=Decimal(str(r.get("spend") or "0")),
                       impressions=int(r.get("impressions") or 0), reach=int(r.get("reach") or 0),
                       link_clicks=int(r.get("inline_link_clicks") or 0),
                       conversations=_action(r, CONVERSATIONS), form_leads=_action(r, *FORM_LEADS))
                 for r in rows if r.get("adset_id") and matches(r.get("campaign_name") or "", rules)]
    except Exception as exc:  # the ad sets are left out; the page still loads
        log.warning("ad_sets_failed", account=account, error=str(exc)[:300])
        return None
    found.sort(key=lambda a: -a.spend)
    _cache[key] = (time.monotonic(), found)  # type: ignore[assignment]
    return found


async def adset_days(first: date | None, last: date | None, rules: str | None = None, *,
                     fresh: bool = False) -> dict[str, list[date]] | None:
    """ad set id -> the days (Meta's) it spent on in the dates, in order: the
    timeline of when each ran. Cached as spend() is. None: not set up, or
    Meta could not be read (the timeline is then left out)."""
    if not configured():
        return None
    account = _account()
    today = datetime.now(ZoneInfo(settings.report_timezone)).date()
    rules = rules if rules is not None else settings.meta_ads_campaign_match
    key = ("adset_days", tenants.current().key, account, rules, first, last)
    hit = _cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]  # type: ignore[return-value]
    params = {"level": "adset", "fields": "campaign_name,adset_id,spend", "time_increment": "1", "limit": "500"}
    if first is None and last is None:
        params["date_preset"] = "maximum"
    else:
        params["time_range"] = json.dumps({"since": (first or date(2015, 1, 1)).isoformat(),
                                           "until": min(last or today, today).isoformat()})
    days: dict[str, set[date]] = {}
    try:
        for r in await _fetch(account, params):
            if (r.get("adset_id") and r.get("date_start") and Decimal(str(r.get("spend") or "0")) > 0
                    and matches(r.get("campaign_name") or "", rules)):
                days.setdefault(str(r["adset_id"]), set()).add(date.fromisoformat(r["date_start"]))
    except Exception as exc:  # no timeline; the rest of the page still loads
        log.warning("adset_days_failed", account=account, error=str(exc)[:300])
        return None
    found = {k: sorted(v) for k, v in days.items()}
    _cache[key] = (time.monotonic(), found)  # type: ignore[assignment]
    return found


async def ad_adsets() -> dict[str, str]:
    """Every ad in the account as its ad set's id: kept with ad_campaigns()'s
    list (one ask of Meta gives both). Empty when it is not known."""
    if not configured():
        return {}
    await ad_campaigns()
    key = ("adset_map", tenants.current().key, _account())
    hit = _cache.get(key)
    return hit[1] if hit and hit[1] else _load_ad_map(key)  # type: ignore[return-value]


async def ad_campaigns(*, fresh: bool = False) -> dict[str, str]:
    """Every ad that ever ran in the account, as its campaign's name, so a
    lead's ad (the ad id its first message carried) finds its campaign. Read
    from the account's ads list (every status), kept for an hour. Empty when
    not set up or Meta cannot be read (the leads then show as "ad not found");
    a failure is remembered for 10 minutes, so a page never waits on it again."""
    if not configured():
        return {}
    account = _account()
    # Kept in the same cache as the spend, so clearing one clears both.
    key = ("ad_map", tenants.current().key, account)
    hit = _cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < AD_MAP_SECONDS:
        return hit[1]
    try:
        rows = await _fetch_ads(account)
    except Exception as exc:
        log.warning("ad_map_failed", account=account, error=repr(exc)[:300])
        # The last good list: this process's, else the one kept on disk.
        kept = (hit[1] if hit and hit[1] else None) or _load_ad_map(key)
        _ad_map_missing[key] = not kept
        _cache[key] = (time.monotonic() - AD_MAP_SECONDS + AD_MAP_RETRY_SECONDS, kept)  # type: ignore[assignment]
        return kept
    found = {str(r["id"]): (r.get("campaign") or {}).get("name") or ""
             for r in rows if r.get("id")}
    _cache[key] = (time.monotonic(), found)  # type: ignore[assignment]
    _ad_map_missing[key] = False
    sets = {str(r["id"]): str((r.get("adset") or {}).get("id") or "")
            for r in rows if r.get("id") and (r.get("adset") or {}).get("id")}
    sets_key = ("adset_map", *key[1:])
    _cache[sets_key] = (time.monotonic(), sets)  # type: ignore[assignment]
    if found:
        _save_ad_map(key, found)
    if sets:
        _save_ad_map(sets_key, sets)
    return found


async def _fetch(account: str, params: dict[str, str]) -> list[dict]:
    return await _get(account, "insights", params)


async def _fetch_ads(account: str) -> list[dict]:
    """Every ad in the account with its campaign's name and ad set (any status)."""
    return await _get(account, "ads", {
        "fields": "id,campaign{name},adset{id}", "limit": "500",
        "filtering": json.dumps([{"field": "effective_status", "operator": "IN",
                                  "value": AD_STATUSES}])}, pages=60)


async def _get(account: str, edge: str, params: dict[str, str], pages: int = MAX_PAGES) -> list[dict]:
    # The token goes in a header, never the URL, so it cannot land in a log line.
    headers = {"Authorization": f"Bearer {settings.meta_ads_token}"}
    rows: list[dict] = []
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        after = None
        for _ in range(pages):
            page = {**params, **({"after": after} if after else {})}
            res = await client.get(f"{GRAPH}/act_{account}/{edge}", params=page, headers=headers)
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
