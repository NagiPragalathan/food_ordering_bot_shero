"""Ad clicks on the shared number that neither bot recognised.

An SFT ad starts the journey when its id is listed, or its wording or the
message carries a keyword, or its headline or text has one of the ad words
(matching.from_listed_ad). A food ad's prefilled text ("ORDER FOOD") starts
the ordering bot. A click that is neither - a new ad with new wording - gets
the general welcome menu and used to leave no trace on the SFT side, so the
lead looked lost (production, 3 Dec: seven people).

Such a click is now kept, by ad, and the SFT pages ask the team once whose
the ad is:

  * SFT's: the ad id is listed, and everyone who clicked it becomes a lead
    (as Upload CSV adds one: the first follow-up goes with the next nudge run).
  * Not SFT's: the ad id is remembered as the ordering bot's and never asked
    about again.

The clicks live inside SFT's own settings (SftConfig.unknown_ads), so nothing
else has to be migrated and every settings save carries them along.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.schemas.inbound import InboundEvent
from app.sft import config, imports, leads, matching
from app.sft.config import SftConfig

log = get_logger(__name__)

MAX_ADS = 40
MAX_PEOPLE = 300


def unclaimed(event: InboundEvent, cfg: SftConfig) -> bool:
    """An ad click whose ad nobody has placed yet."""
    return bool(event.referral and event.ad_id and event.whatsapp_number) \
        and event.ad_id not in cfg.ad_ids and event.ad_id not in cfg.other_ad_ids


async def note(session: AsyncSession, event: InboundEvent) -> None:
    """Called by the Gallabox webhook when the ordering bot had nothing for a
    message either (it sent the general welcome menu, or left the chat to the
    team): if that message was an ad click on the shared number, keep it."""
    if not (event.referral and event.ad_id):
        return
    try:
        cfg = await config.load(session)
        if not cfg.is_on or cfg.channel_id or not cfg.answers(event.whatsapp_number) \
                or not unclaimed(event, cfg):
            return
        if await leads.get(session, event.whatsapp_number) is not None:
            return
    except Exception:
        log.exception("sft_ad_click_not_recorded", ad_id=event.ad_id)
        return
    await record(session, event)


async def record(session: AsyncSession, event: InboundEvent) -> None:
    """Keep this click for the team. Never in the way of the ordering bot: a
    failure here is logged and the message carries on."""
    try:
        async with session.begin_nested():
            cfg = await config.load(session, fresh=True)
            if not unclaimed(event, cfg):
                return
            data = cfg.model_dump(mode="json")
            ads = data["unknown_ads"]
            referral = event.referral or {}
            ad = ads.get(event.ad_id)
            if ad is None:
                if len(ads) >= MAX_ADS:
                    log.warning("sft_ad_clicks_full", ad_id=event.ad_id)
                    return
                ad = ads[event.ad_id] = {
                    "headline": str(referral.get("headline") or "")[:120],
                    "body": str(referral.get("body") or "")[:300],
                    "url": str(referral.get("source_url") or referral.get("sourceUrl") or "")[:200],
                    "people": {},
                }
                log.warning("sft_unknown_ad_seen", ad_id=event.ad_id, headline=ad["headline"])
            people = ad["people"]
            number = leads.digits(event.whatsapp_number)
            if number in people or len(people) >= MAX_PEOPLE:
                return
            people[number] = {"name": (event.contact_name or "").strip()[:120],
                              "at": leads.now().isoformat()}
            ad["last"] = people[number]["at"]
            await config.save(session, data, "ad click")
    except Exception:
        log.exception("sft_ad_click_not_recorded", ad_id=event.ad_id)


def pending(cfg: SftConfig) -> list[dict]:
    """The ads waiting for the team's answer, newest click first."""
    waiting = []
    for ad_id, ad in cfg.unknown_ads.items():
        if ad_id in cfg.ad_ids or ad_id in cfg.other_ad_ids:
            continue
        people = ad.get("people") or {}
        waiting.append({"ad_id": ad_id, "headline": ad.get("headline") or "",
                        "body": ad.get("body") or "", "url": ad.get("url") or "",
                        "people": len(people), "last": ad.get("last") or ""})
    return sorted(waiting, key=lambda a: a["last"], reverse=True)


async def decide(session: AsyncSession, ad_id: str, *, sft: bool, by: str) -> int:
    """The team's answer for one ad. Returns how many leads were added."""
    cfg = await config.load(session, fresh=True)
    data = cfg.model_dump(mode="json")
    ad = data["unknown_ads"].pop(ad_id, None) or {}
    key = "ad_ids" if sft else "other_ad_ids"
    data[key] = [*data[key], ad_id]
    saved = await config.save(session, data, by)
    log.info("sft_ad_decided", ad_id=ad_id, sft=sft, by=by, people=len(ad.get("people") or {}))
    if not sft:
        return 0
    detail = (ad.get("headline") or f"ad {ad_id}")[:200]
    rows = [(line, {"whatsapp": number, "name": person.get("name") or "",
                    "source_detail": detail})
            for line, (number, person) in enumerate((ad.get("people") or {}).items(), start=1)]
    if not rows:
        return 0
    report = await imports.import_leads(session, saved, rows, country_code="",
                                        filename=f"ad {ad_id}", by=by,
                                        source=matching.META_AD, ad_id=ad_id)
    return report.added
