"""Party Orders India's keywords, for SMO India.

SMO India (this bot, /dst) and Party Orders India (india.shero.in, its own
server) share one WhatsApp number, and both see every message. SMO India
answers every message except what it leaves to another bot, so it must know
what starts a party order there. The owner sets those keywords, each with
its match, on Party Orders India's Settings page (21 Dec 2026); they are read
from india.shero.in/dst/party/keywords.json, at most every REFRESH_SECONDS.

That list is empty unless Party Orders India is Live. When it cannot be
reached, the last list read is used, or none: SMO India then leaves only
"party" words to it, as before (welcome_menu.Menu.other_bots_option).

SMO US's own Party Orders runs in this bot, ahead of the ordering bot
(app/party/router.py), so there is nothing to read for it.
"""

from __future__ import annotations

import time

import httpx

from app.core import tenants
from app.core.logging import get_logger
from app.services import reply_triggers as rt

log = get_logger(__name__)

URL = "https://india.shero.in/dst/party/keywords.json"
REFRESH_SECONDS = 300
TIMEOUT_SECONDS = 3
# What the chat is left to, as a welcome menu pick (welcome_menu.left_to_gallabox).
LABEL = "Party Order"

_cache: tenants.PerTenant[dict] = tenants.PerTenant(lambda: {"at": None, "triggers": []})


def url() -> str:
    """Where this business's party keywords are: SMO India only."""
    here = tenants.current()
    return "" if here.is_default or here.channel_of else URL


async def _fetch(address: str) -> list[rt.Trigger]:
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
        answer = await client.get(address, headers={"Accept": "application/json"})
        answer.raise_for_status()
        data = answer.json()
    if not isinstance(data, dict) or not data.get("live"):
        return []
    found = []
    for row in data.get("keywords") or []:
        if not isinstance(row, dict):
            continue
        keyword = rt.clean_keyword(str(row.get("keyword") or ""))
        match = str(row.get("match") or rt.CONTAINS)
        if rt.normalise(keyword) and match in rt.MATCHES:
            found.append(rt.Trigger(keyword, match))
    return found[:rt.MAX_KEYWORDS]


async def current() -> list[rt.Trigger]:
    """The keywords, read again when REFRESH_SECONDS have passed. A failed
    read is tried again only after REFRESH_SECONDS too, so a server that is
    down costs one short wait every few minutes, not one per message."""
    address = url()
    if not address:
        return []
    box = _cache.get()
    if box["at"] is not None and time.monotonic() - box["at"] < REFRESH_SECONDS:
        return box["triggers"]
    box["at"] = time.monotonic()
    try:
        box["triggers"] = await _fetch(address)
    except Exception as exc:  # noqa: BLE001 - a bad read never stops SMO India answering
        log.warning("party_keywords_unreadable", error=str(exc)[:200],
                    kind=type(exc).__name__, kept=len(box["triggers"]))
    return box["triggers"]


async def matching(message: str) -> rt.Trigger | None:
    """The Party Orders keyword this typed message matches, if any."""
    if not rt.normalise(message):
        return None
    return next((t for t in await current() if rt.matches(t, message)), None)


def forget() -> None:
    """Read the list again on the next message, for every business (tests)."""
    _cache.clear()
