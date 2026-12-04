"""An ad click neither bot recognised is shown on the SFT pages until the team
says whose the ad is, so nobody who clicked an ad is out of sight."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db.models import SftLead
from app.sft import ad_clicks, config
from tests.sft.conftest import event
from tests.sft.test_admin import admin  # noqa: F401  (the signed-in admin client)

AD = {"source_id": "777", "source_type": "ad", "headline": "Chat with us today",
      "body": "Something new from Shero.", "source_url": "https://fb.me/abc"}


@pytest.fixture
async def clicks(session, cfg, rec):
    for number, name in (("15559990020", "Meg"), ("15559990021", "Ang On")):
        await ad_clicks.note(session, event("Hello! Can I get more info on this?", number=number,
                                          name=name, ad_id="777", referral=AD))


@pytest.mark.parametrize("tab", ["overview", "leads", "replies"])
def test_every_sft_page_asks_about_the_ad(admin, clicks, tab):  # noqa: F811
    page = admin.get(f"/admin/sft?tab={tab}").text
    assert "data-sft-unknown-ad" in page and "Chat with us today" in page
    assert "2 people clicked an ad" in page


def test_no_question_when_every_ad_is_known(admin):  # noqa: F811
    assert "data-sft-unknown-ad" not in admin.get("/admin/sft?tab=leads").text


async def test_yes_lists_the_ad_and_the_people_appear_in_leads(admin, clicks, session):  # noqa: F811
    done = admin.post("/admin/sft/ad", data={"ad_id": "777", "action": "sft", "tab": "leads"})
    assert done.status_code == 303 and "tab=leads" in done.headers["location"]
    page = admin.get("/admin/sft?tab=leads").text
    assert "data-sft-unknown-ad" not in page and "Meg" in page and "Ang On" in page
    names = set((await session.execute(select(SftLead.name))).scalars())
    assert {"Meg", "Ang On"} <= names
    assert "777" in (await config.load(session, fresh=True)).ad_ids
    # Pressed twice (two team members): nothing is added twice.
    admin.post("/admin/sft/ad", data={"ad_id": "777", "action": "sft", "tab": "leads"})
    assert len((await session.execute(select(SftLead.id))).scalars().all()) == 2


async def test_no_keeps_them_with_the_ordering_bot(admin, clicks, session):  # noqa: F811
    admin.post("/admin/sft/ad", data={"ad_id": "777", "action": "other", "tab": "overview"})
    assert "data-sft-unknown-ad" not in admin.get("/admin/sft?tab=overview").text
    assert (await session.execute(select(SftLead.id))).scalars().all() == []
    saved = await config.load(session, fresh=True)
    assert saved.other_ad_ids == ["777"]
    # ...and it can be undone from Bot replies.
    assert 'name="other_ad_ids"' in admin.get("/admin/sft?tab=replies").text


async def _post(session, monkeypatch, *, action: str, answer: bool, referral: dict | None = AD):
    """One message through the Gallabox webhook, the ordering bot deciding
    `action` for it (the welcome menu, or nothing)."""
    from app.api.routes import webhooks_gallabox
    from app.services import reply_triggers, welcome_menu

    async def decide(session, event):
        return reply_triggers.Decision(answer, "test", action=action)

    async def menu(session, number):
        return True

    async def food_bot(session, event, **_):
        return True

    monkeypatch.setattr(reply_triggers, "decide", decide)
    monkeypatch.setattr(welcome_menu, "send", menu)
    monkeypatch.setattr(webhooks_gallabox, "handle_event", food_bot)
    monkeypatch.setattr(webhooks_gallabox, "verify_gallabox_token", lambda t: True)
    whatsapp = {"from": "15559990030", "type": "text",
                "text": {"body": "Hello! Can I get more info on this?"}}
    if referral:
        whatsapp["referral"] = referral
    body = {"id": "w-ad", "contact": {"name": "Caroline"}, "whatsapp": whatsapp}

    class FakeRequest:
        headers: dict = {}

        async def json(self):
            return body

    return await webhooks_gallabox.gallabox_webhook(
        FakeRequest(), session=session, authorization="t", x_gallabox_token=None,
        x_webhook_secret=None, token=None)


async def test_an_ad_click_that_gets_the_welcome_menu_is_kept(session, cfg, rec, monkeypatch):
    from app.services import welcome_menu

    result = await _post(session, monkeypatch, action=welcome_menu.SEND, answer=False)
    assert result["reason"] == "welcome menu"            # the customer sees what they did before
    [waiting] = ad_clicks.pending(await config.load(session, fresh=True))
    assert waiting["ad_id"] == "777" and waiting["people"] == 1


async def test_an_ad_click_left_to_the_team_is_kept(session, cfg, rec, monkeypatch):
    await _post(session, monkeypatch, action="", answer=False)
    assert len(ad_clicks.pending(await config.load(session, fresh=True))) == 1


async def test_an_ad_click_the_ordering_bot_answers_is_not_asked_about(session, cfg, rec,
                                                                     monkeypatch):
    await _post(session, monkeypatch, action="", answer=True)
    assert ad_clicks.pending(await config.load(session, fresh=True)) == []


async def test_a_plain_message_is_never_kept(session, cfg, rec, monkeypatch):
    from app.services import welcome_menu

    await _post(session, monkeypatch, action=welcome_menu.SEND, answer=False, referral=None)
    assert ad_clicks.pending(await config.load(session, fresh=True)) == []
