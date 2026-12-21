"""Which WhatsApp messages are SFT's, and that the ordering bot keeps the rest."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.sft import ad_clicks, config, leads, router
from app.sft import content as c
from tests.sft.conftest import NUMBER, event

SFT_CHANNEL = "6b0a1c2d3e4f5a6b7c8d9e0f"
US_CHANNEL = "6a2fee09a806dc48e9e4eef7"


async def test_off_takes_nothing(session, rec):
    await config.save(session, {"mode": "off"}, "t")
    assert await router.route(session, event("SFT")) is None
    assert rec.sent == [] and await leads.get(session, NUMBER) is None


async def test_nothing_saved_means_off(session, rec):
    assert await router.route(session, event("SFT")) is None


async def test_on_the_shared_number_only_sft_messages_are_taken(session, cfg, rec):
    assert await router.route(session, event("hi")) is None              # the ordering bot's
    assert await router.route(session, event("order food")) is None
    taken = await router.route(session, event("SFT"))
    assert taken["status"] == "ok" and "sft" in taken["reason"]


async def test_the_name_and_question_are_taken_without_the_keyword(session, cfg, rec):
    await router.route(session, event("SFT"))
    assert (await router.route(session, event("Priya")))["status"] == "ok"
    lead = await leads.get(session, NUMBER)
    assert lead.name == "Priya"


async def test_an_sft_button_is_taken(session, cfg, rec):
    await router.route(session, event("SFT"))
    await router.route(session, event("Priya"))
    taken = await router.route(session, event(button=c.B_SKILLS, title="Improve my skills"))
    assert taken["status"] == "ok"


async def test_a_follow_up_quick_reply_is_taken_for_a_lead(session, cfg, rec):
    await router.route(session, event("SFT"))
    assert (await router.route(session, event("Enroll now")))["status"] == "ok"
    # ...but not from someone SFT has never talked to.
    assert await router.route(session, event("Enroll now", number="15559990000")) is None


@pytest.mark.parametrize("label", ["Know More", "See SFT Journey", "JOIN SFT",
                                   "I HAVE A QUESTION", "ENROLL NOW"])
async def test_a_campaign_button_tap_is_sfts_even_from_someone_new(session, cfg, rec, label):
    # The team sends SFT templates as Gallabox campaigns on the shared number; a
    # tap comes back as the button's label, from people SFT may never have met.
    # (Production: two "See SFT Journey" / "JOIN SFT" taps reached the ordering bot.)
    taken = await router.route(session, event(button=label, title="", number="15559990001"))
    assert taken is not None and taken["status"] == "ok"
    assert await leads.get(session, "15559990001") is not None


async def test_a_campaign_tap_from_a_long_quiet_lead_is_sfts(session, cfg, rec):
    await router.route(session, event("SFT"))
    lead = await leads.get(session, NUMBER)
    lead.last_outbound_at = leads.now() - timedelta(days=90)
    assert (await router.route(session, event(button="See SFT Journey")))["status"] == "ok"


async def test_a_not_interested_tap_from_someone_new_is_recorded_not_welcomed(session, cfg, rec):
    await router.route(session, event(button="Not Interested", number="15559990002"))
    lead = await leads.get(session, "15559990002")
    assert lead.stage == c.LOST and lead.opted_out
    assert lead.name is None and "your name" not in " ".join(str(b) for _, b, _ in rec.sent)


async def test_typed_campaign_words_from_a_stranger_stay_with_the_ordering_bot(session, cfg, rec):
    assert await router.route(session, event("know more", number="15559990003")) is None


async def test_the_keyword_in_a_buttons_label_counts(session, cfg, rec):
    taken = await router.route(session, event(button="Tell me about Shero Food Training",
                                              number="15559990004"))
    assert taken is not None


async def test_a_lead_gone_quiet_is_the_ordering_bots_again(session, cfg, rec):
    await router.route(session, event("SFT"))
    lead = await leads.get(session, NUMBER)
    lead.last_outbound_at = leads.now() - timedelta(days=router.TYPED_DAYS, hours=1)
    assert await router.route(session, event("Priya")) is None


async def test_a_typed_reply_days_after_a_follow_up_is_still_sfts(session, cfg, rec, monkeypatch):
    # Production: a lead typed two replies five hours after the follow-up
    # template, and the ordering bot answered them.
    from app.core.config import settings
    from app.services import reply_triggers as rt

    monkeypatch.setattr(settings, "bot_reply_trigger", rt.KEYWORDS)     # as on live
    monkeypatch.setattr(settings, "bot_trigger_keywords",
                        rt.dump([rt.Trigger("Order Food", rt.CONTAINS, rt.WHATSAPP)]))
    await router.route(session, event("SFT"))
    await router.route(session, event("Priya"))
    lead = await leads.get(session, NUMBER)
    lead.step = c.IDLE
    lead.last_outbound_at = leads.now() - timedelta(days=3)
    # The ordering bot's own words stay its own.
    assert await router.route(session, event("order food")) is None
    assert await router.route(session, event("I want to order food")) is None
    assert (await router.route(session, event("is it online")))["status"] == "ok"


@pytest.mark.parametrize("change", ["lost", "stopped", "paid", "food_customer"])
async def test_typed_words_sft_leaves_alone(session, cfg, rec, change):
    from app.db.models import Customer

    await router.route(session, event("SFT"))
    await router.route(session, event("Priya"))
    lead = await leads.get(session, NUMBER)
    lead.step = c.IDLE
    lead.last_outbound_at = leads.now() - timedelta(days=3)
    if change == "lost":
        lead.stage = c.LOST
    elif change == "stopped":
        lead.opted_out = True
    elif change == "paid":
        lead.stage = c.ENROLLED
    else:
        # The ordering bot has talked with them since SFT last wrote.
        session.add(Customer(whatsapp_number=NUMBER, last_seen_at=leads.now()))
        await session.flush()
    assert await router.route(session, event("two idlis please")) is None


async def test_test_mode_takes_only_the_test_numbers(session, rec):
    await config.save(session, {"mode": "test", "test_numbers": "15551230001"}, "t")
    assert (await router.route(session, event("SFT")))["status"] == "ok"
    assert await router.route(session, event("SFT", number="15557778888")) is None


async def test_an_sft_ad_starts_the_journey(session, rec):
    await config.save(session, {"mode": "live", "ad_ids": "1202"}, "t")
    taken = await router.route(session, event("Hi!", ad_id="1202", referral={"source_id": "1202"}))
    assert taken["status"] == "ok"


async def test_with_the_team_the_lead_is_not_handed_to_the_ordering_bot(session, cfg, rec):
    await router.route(session, event("SFT"))
    await router.route(session, event("Priya"))
    await router.route(session, event("Can I pay in two parts?"))
    rec.clear()
    taken = await router.route(session, event("hello"))
    assert taken == {"status": "ok", "reason": "sft: with team"} and rec.sent == []


# --- SFT's own number ---------------------------------------------------------------------
@pytest.fixture
def numbers(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "gallabox_channel_id", US_CHANNEL)


async def test_its_own_number_takes_every_message(session, numbers, rec):
    cfg = await config.save(session, {"mode": "live", "channel_id": SFT_CHANNEL}, "t")
    taken = await router.route(session, event("hello", channel_id=SFT_CHANNEL))
    assert taken["status"] == "ok"
    lead = await leads.get(session, NUMBER)
    assert lead.channel_id == SFT_CHANNEL and cfg.channel_id == SFT_CHANNEL


async def test_with_its_own_number_the_shared_one_is_left_alone(session, numbers, rec):
    await config.save(session, {"mode": "live", "channel_id": SFT_CHANNEL}, "t")
    assert await router.route(session, event("SFT", channel_id=US_CHANNEL)) is None


async def test_its_own_number_in_test_mode_ignores_strangers(session, numbers, rec):
    await config.save(session, {"mode": "test", "channel_id": SFT_CHANNEL,
                                "test_numbers": "15550000009"}, "t")
    taken = await router.route(session, event("hello", channel_id=SFT_CHANNEL))
    assert taken == {"status": "ignored", "reason": "sft test mode"} and rec.sent == []


async def test_replies_go_out_on_sfts_own_channel(session, numbers, monkeypatch):
    from app.integrations.gallabox import client

    seen = []

    class Spy:
        async def send_text(self, to, body, name=None):
            seen.append(client.channel_id())

    from app.integrations.gallabox.sender import use_sender

    await config.save(session, {"mode": "live", "channel_id": SFT_CHANNEL}, "t")
    with use_sender(Spy()):
        await router.route(session, event("hello", channel_id=SFT_CHANNEL))
    assert seen == [SFT_CHANNEL]
    assert client.channel_id() == US_CHANNEL                 # back to Shero US's afterwards


# --- through the webhook -----------------------------------------------------------------
async def _webhook(session, monkeypatch, text: str, number: str = NUMBER) -> tuple[dict, list]:
    from app.api.routes import webhooks_gallabox

    handled = []

    async def food_bot(session, event, **_):
        handled.append(event)
        return True

    monkeypatch.setattr(webhooks_gallabox, "handle_event", food_bot)
    monkeypatch.setattr(webhooks_gallabox, "verify_gallabox_token", lambda t: True)
    body = {"id": "w1", "contact": {"name": "Asha"},
            "whatsapp": {"from": number, "type": "text", "text": {"body": text}}}

    class FakeRequest:
        headers: dict = {}

        async def json(self):
            return body

    result = await webhooks_gallabox.gallabox_webhook(
        FakeRequest(), session=session, authorization="t", x_gallabox_token=None,
        x_webhook_secret=None, token=None)
    return result, handled


async def test_the_webhook_gives_sft_its_messages_and_the_bot_the_rest(session, cfg, rec,
                                                                    monkeypatch):
    result, food = await _webhook(session, monkeypatch, "SFT")
    assert result["status"] == "ok" and "sft" in result["reason"] and food == []
    # Another customer ordering food: the ordering bot's, as always.
    result, food = await _webhook(session, monkeypatch, "I want to order lunch",
                                  number="15559876543")
    assert len(food) == 1


async def test_a_food_keyword_mid_journey_still_reaches_the_ordering_bot(session, cfg, rec,
                                                                       monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "bot_reply_trigger", "keywords")
    monkeypatch.setattr(settings, "bot_trigger_keywords",
                        '[{"keyword": "order food", "match": "contains"}]')
    await router.route(session, event("SFT"))
    await router.route(session, event("Priya"))
    assert await router.route(session, event("I want to order food")) is None
    assert (await router.route(session, event("what does it cost?")))["status"] == "ok"


async def test_the_webhook_is_unchanged_while_sft_is_off(session, rec, monkeypatch):
    result, food = await _webhook(session, monkeypatch, "SFT")
    assert len(food) == 1 and rec.sent == []


# --- ads nobody listed ---------------------------------------------------------------------
SFT_AD = {"source_id": "52585792889603", "source_type": "ad",
          "headline": "Turn Your Cooking Into a Food Business!",
          "body": "Love cooking? Learn recipes, food safety, permits and packaging through "
                  "Shero's online course."}
FOOD_AD = {"source_id": "52574285341403", "source_type": "ad",
           "headline": "Missing South Indian Food?",
           "body": "Shero brings authentic South Indian home food to Maryland."}
ODD_AD = {"source_id": "777", "source_type": "ad", "headline": "Chat with us",
          "body": "Something new from Shero."}
AD_TEXT = "Hello! Can I get more info on this?"


def ad(referral: dict, text: str = AD_TEXT, **kw):
    return event(text, ad_id=referral["source_id"], referral=referral, **kw)


async def test_an_unlisted_ad_about_the_course_starts_the_journey(session, cfg, rec):
    # Production, 3 Dec: seven people clicked this ad. Its prefilled text has no
    # keyword and nobody had listed its id, so the ordering bot answered them.
    taken = await router.route(session, ad(SFT_AD))
    assert taken is not None and taken["status"] == "ok"
    lead = await leads.get(session, NUMBER)
    assert lead is not None and lead.source == "Meta Ad" and lead.ad_id == SFT_AD["source_id"]


async def test_a_listed_ad_is_never_asked_about(session, rec):
    await config.save(session, {"mode": "live", "other_ad_ids": FOOD_AD["source_id"]}, "t")
    await ad_clicks.note(session, ad(FOOD_AD, "Do you deliver to Hagerstown?"))
    assert ad_clicks.pending(await config.load(session, fresh=True)) == []


async def test_nothing_is_kept_while_sft_is_off(session, rec):
    await ad_clicks.note(session, ad(ODD_AD))
    assert ad_clicks.pending(await config.load(session, fresh=True)) == []


async def test_an_ad_click_neither_bot_knows_is_kept_for_the_team(session, cfg, rec):
    assert await router.route(session, ad(ODD_AD, name="Meg")) is None     # not SFT's
    for _ in range(2):                                                     # counted once
        await ad_clicks.note(session, ad(ODD_AD, name="Meg"))
    await ad_clicks.note(session, ad(ODD_AD, number="15559990010", name="Ang"))
    [waiting] = ad_clicks.pending(await config.load(session, fresh=True))
    assert waiting["ad_id"] == "777" and waiting["headline"] == "Chat with us"
    assert waiting["people"] == 2 and rec.sent == []


async def test_saying_the_ad_is_sfts_adds_everyone_who_clicked_it(session, cfg, rec):
    await ad_clicks.note(session, ad(ODD_AD, name="Meg"))
    await ad_clicks.note(session, ad(ODD_AD, number="15559990010", name="Ang"))
    added = await ad_clicks.decide(session, "777", sft=True, by="team@shero")
    assert added == 2
    saved = await config.load(session, fresh=True)
    assert "777" in saved.ad_ids and ad_clicks.pending(saved) == []
    lead = await leads.get(session, "15559990010")
    assert lead.name == "Ang" and lead.source == "Meta Ad" and lead.ad_id == "777"
    # The next click on that ad goes straight to SFT.
    taken = await router.route(session, ad(ODD_AD, number="15559990011"))
    assert taken is not None and taken["status"] == "ok"


async def test_saying_the_ad_is_not_sfts_stops_the_question(session, cfg, rec):
    await ad_clicks.note(session, ad(ODD_AD))
    assert await ad_clicks.decide(session, "777", sft=False, by="team@shero") == 0
    saved = await config.load(session, fresh=True)
    assert "777" in saved.other_ad_ids and "777" not in saved.ad_ids
    assert ad_clicks.pending(saved) == [] and await leads.get(session, NUMBER) is None
    await ad_clicks.note(session, ad(ODD_AD, number="15559990012"))
    assert ad_clicks.pending(await config.load(session, fresh=True)) == []


async def test_saving_other_settings_keeps_the_waiting_ad_clicks(session, cfg, rec):
    await ad_clicks.note(session, ad(ODD_AD))
    fresh = await config.load(session, fresh=True)
    await config.save(session, {**fresh.model_dump(mode="json"), "ask_name": False}, "t")
    assert len(ad_clicks.pending(await config.load(session, fresh=True))) == 1
