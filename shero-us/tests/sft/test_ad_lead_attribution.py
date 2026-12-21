"""Every ad click is a Meta Ad lead in the CRM (SMO US audit, 1-9 Dec 2026):
a click answered with the welcome menu used to leave no customer, and the
tap that followed made one tagged "WhatsApp". And the dashboard's "All time"
ad spend starts with the bot's first customer, not Meta's lifetime."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from app.db.models import Customer
from app.services import ad_spend
from app.services.customers import get_or_create_customer
from tests.admin.test_marketing_cards import client
from tests.sft.test_unknown_ads import _post

AD = {"source_id": "777", "source_type": "ad", "headline": "Missing South Indian Food?",
      "ctwa_clid": "clid-1"}


async def _customer(session, number="15559990030"):
    return (await session.execute(
        select(Customer).where(Customer.whatsapp_number.like(f"%{number}")))).scalar_one_or_none()


async def test_an_ad_click_answered_with_the_menu_is_a_meta_ad_lead(session, cfg, rec, monkeypatch):
    from app.services import welcome_menu

    result = await _post(session, monkeypatch, action=welcome_menu.SEND, answer=False)
    assert result["reason"] == "welcome menu"
    person = await _customer(session)
    assert person is not None and person.lead_source == "Meta Ad" and person.ad_id == "777"


async def test_a_plain_message_with_the_menu_makes_no_customer(session, cfg, rec, monkeypatch):
    from app.services import welcome_menu

    await _post(session, monkeypatch, action=welcome_menu.SEND, answer=False, referral=None)
    assert await _customer(session) is None


async def test_hi_then_the_ad_text_is_still_the_ads_lead(session):
    person, made = await get_or_create_customer(session, "15559990031")
    assert made and person.lead_source == "WhatsApp"
    again, made = await get_or_create_customer(session, "15559990031", ad_id="777",
                                               referral_payload=AD)
    assert not made and again.lead_source == "Meta Ad" and again.ad_id == "777"
    assert again.referral_payload.get("headline") == AD["headline"]


async def test_a_returning_customer_keeps_their_source(session):
    old = Customer(whatsapp_number="15559990032", lead_source="WhatsApp",
                   created_at=datetime.now(timezone.utc) - timedelta(days=5))
    session.add(old)
    await session.flush()
    again, _ = await get_or_create_customer(session, "15559990032", ad_id="777")
    assert again.lead_source == "WhatsApp" and again.ad_id is None
    first_ad = Customer(whatsapp_number="15559990033", lead_source="Meta Ad", ad_id="111")
    session.add(first_ad)
    await session.flush()
    again, _ = await get_or_create_customer(session, "15559990033", ad_id="777")
    assert again.ad_id == "111"


async def test_all_time_spend_starts_with_the_first_customer(session, monkeypatch):
    asked = []

    async def spend(first, last, rules=None, **_):
        asked.append((first, last))
        return ad_spend.Spend()

    monkeypatch.setattr(ad_spend, "spend", spend)
    session.add(Customer(whatsapp_number="15559990034",
                         created_at=datetime(2026, 11, 27, 12, tzinfo=timezone.utc)))
    await session.flush()
    assert client(session, None).get("/admin/?range=all").status_code == 200
    assert asked and asked[-1][0] == date(2026, 11, 27)


async def test_an_sft_ad_never_becomes_an_ordering_customer(session, cfg, rec, monkeypatch):
    from app.sft import config

    data = (await config.load(session, fresh=True)).model_dump(mode="json")
    data["ad_ids"] = [*data["ad_ids"], "777"]
    await config.save(session, data, "test")
    from app.api.routes.webhooks_gallabox import _keep_ad_lead
    from tests.sft.conftest import event

    await _keep_ad_lead(session, event("Hello!", number="15559990030", ad_id="777", referral=AD))
    assert await _customer(session) is None
    await _keep_ad_lead(session, event("Hello!", number="15559990030", ad_id="778", referral=AD))
    assert (await _customer(session)).ad_id == "778"


async def _tap(session, number="15559990030"):
    """The tap on Gallabox's bot menu that reaches this bot: no ad in it."""
    from app.services.conversation.engine import handle_event
    from tests.sft.conftest import event

    await handle_event(session, event(button="Single Meal Order", title="Single Meal Order",
                                      number=number))
    return await _customer(session, number)


async def test_an_ad_click_answered_by_gallabox_s_bot_is_still_the_ad_s_lead(
        session, cfg, rec, monkeypatch):
    """Gallabox's own bot answered the click; the bot first heard of the chat
    at the tap on that bot's menu (SMO US, 1-9 Dec 2026: 54 such leads were
    tagged "WhatsApp"). The click is kept, and the tap's customer is the ad's,
    a lead for Meta too."""
    from app.db.models import CapiEvent
    from app.services import capi

    monkeypatch.setattr(capi, "enabled", lambda: True)
    result = await _post(session, monkeypatch, action="", answer=False, referral=AD)
    assert result["reason"] == "no trigger keyword"
    assert await _customer(session) is None
    monkeypatch.undo()
    monkeypatch.setattr(capi, "enabled", lambda: True)
    person = await _tap(session)
    assert person.lead_source == "Meta Ad" and person.ad_id == "777"
    assert person.referral_payload.get("headline") == AD["headline"]
    leads = (await session.execute(select(CapiEvent).where(
        CapiEvent.event_id == f"lead:{person.id}"))).scalars().all()
    assert len(leads) == 1 and leads[0].ctwa_clid == "clid-1"


async def test_a_tap_without_a_kept_click_stays_whatsapp(session, cfg, rec):
    person = await _tap(session, "15559990035")
    assert person.lead_source == "WhatsApp" and person.ad_id is None


async def test_a_click_kept_over_a_day_ago_is_not_the_lead_s(session, cfg, rec, monkeypatch):
    from app.db.models.conversation import InboundMessage

    await _post(session, monkeypatch, action="", answer=False)
    monkeypatch.undo()
    kept = (await session.execute(select(InboundMessage).where(
        InboundMessage.provider_message_id == "w-ad"))).scalar_one()
    kept.created_at = datetime.now(timezone.utc) - timedelta(days=2)
    await session.flush()
    person = await _tap(session)
    assert person.lead_source == "WhatsApp" and person.ad_id is None


def test_reports_count_meta_s_day():
    """SMO US counts in US Eastern (owner, 18 Dec 2026: "change the dashboard
    time zone to EST"): a lead at 04:38 UTC on 10 Dec is 23:38 on 9 Dec
    there. SFT stays on Meta's day (Ads Manager's Pacific)."""
    from app.admin.routes.customers import _local
    from app.core.config import settings

    assert settings.report_timezone == "America/New_York"
    assert settings.sft_timezone == "America/Los_Angeles"
    assert _local(datetime(2026, 12, 10, 4, 38)) == "09 Dec, 23:38"
