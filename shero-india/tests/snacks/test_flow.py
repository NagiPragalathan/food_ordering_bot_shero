"""Sweet & Snacks on WhatsApp: the flow image's steps 1-6, support, STOP,
one-time and gift orders, and when the bot answers at all."""

from __future__ import annotations

import pytest

from app.snacks import config, router, subs
from app.snacks import content as c
from tests.snacks.conftest import NUMBER, event, say, to_shop

pytestmark = pytest.mark.asyncio


async def test_signup_up_to_the_shop_link(session, rec, cfg, kitchen):
    assert await say(session, cfg, "Sweet & Snacks") == "welcome"
    assert rec.buttons() == ["Start Subscription", "One-Time Order", "Talk to Support"]

    assert await say(session, cfg, button="sns:sub", title="Start Subscription") == "ask_name"
    assert await say(session, cfg, "Priya Raman") == "ask_pin"
    assert "PIN" in rec.last()[1]
    assert await say(session, cfg, "600 001") == "location"
    assert rec.buttons() == ["Yes, Continue", "Change PIN Code"]

    assert await say(session, cfg, button="sns:loc_yes", title="Yes, Continue") == "duration"
    assert rec.rows() == ["sns:plan:fortnightly", "sns:plan:monthly", "sns:plan:one"]
    assert await say(session, cfg, button="sns:plan:fortnightly", title="Every 15 Days") \
        == "box_pref"
    assert rec.rows() == ["sns:box:saved", "sns:box:choose", "sns:box:saved_edit"]
    assert await say(session, cfg, button="sns:box:saved_edit", title="Saved") == "browse"
    rows = rec.rows()
    assert rows[-1] == "sns:cat:all" and "sns:cat:sweets" in rows and "sns:cat:savoury" in rows

    assert await say(session, cfg, button="sns:cat:sweets", title="Sweets") == "shop_link"
    url, label = rec.links()[-1]
    sub = await subs.current(session, NUMBER)
    assert url == f"https://bot.example/dst/snacks/{sub.token}?go=sweets"
    assert label == c.OPEN_SHOP

    # The CRM fields of each step.
    assert sub.customer_name == "Priya Raman" and sub.postal_code == "600001"
    assert sub.serviceable is True and sub.outlet_name == "Shero Anna Nagar"
    assert (sub.kind, sub.plan, sub.deliveries_per_cycle, sub.weeks) == \
        ("subscription", "fortnightly", 2, [1, 3])
    assert sub.box_mode == "saved_edit" and sub.stage == c.BROWSE
    assert sub.number == "SNS-10001" and sub.status == "lead"
    assert "sweets" in (sub.interests or {}).get("categories", [])


async def test_a_pin_no_kitchen_serves(session, rec, cfg, kitchen):
    await say(session, cfg, "Sweet & Snacks")
    await say(session, cfg, button="sns:sub", title="Start Subscription")
    await say(session, cfg, "Priya")
    assert await say(session, cfg, "110001") == "not_served"
    assert rec.buttons() == ["Change PIN Code", "Talk to Support"]
    sub = await subs.current(session, NUMBER)
    assert sub.serviceable is False and sub.outlet_id is None
    assert await say(session, cfg, button="sns:loc_change", title="Change PIN Code") == "ask_pin"
    assert await say(session, cfg, "600002") == "location"


async def test_a_one_time_order_and_gifts(session, rec, cfg, kitchen):
    await say(session, cfg, "snack box")
    await say(session, cfg, button="sns:one", title="One-Time Order")
    await say(session, cfg, "Arun")
    await say(session, cfg, "600001")
    assert await say(session, cfg, button="sns:loc_yes", title="Yes, Continue") == "one_time_menu"
    assert rec.rows() == [r.id for r in c.ONE_TIME_ROWS]
    assert await say(session, cfg, button="sns:gifts", title="Gifts") == "gifts"
    assert rec.rows() == [r.id for r in c.GIFT_ROWS]
    assert await say(session, cfg, button="sns:corporate", title="Corporate Gifting") \
        == "bulk_ask"
    assert await say(session, cfg, "50 boxes for our office on 20 Jan") == "bulk"
    sub = await subs.current(session, NUMBER)
    assert sub.kind == "one_time" and sub.needs_team


async def test_support_hands_the_chat_to_the_team(session, rec, cfg, kitchen):
    await say(session, cfg, "Sweet & Snacks")
    assert await say(session, cfg, button="sns:support", title="Talk to Support") == "team"
    sub = await subs.current(session, NUMBER)
    assert sub.needs_team and sub.with_team
    assert "handover" in rec.kinds()
    # The bot stays quiet while the team has the chat...
    assert await say(session, cfg, "hello?") == "with_team"
    # ...until they start again themselves.
    assert await say(session, cfg, "Sweet & Snacks") == "welcome"


async def test_stop_means_no_offers(session, rec, cfg, kitchen):
    await to_shop(session, cfg)
    assert await say(session, cfg, "STOP") == "stopped"
    sub = await subs.current(session, NUMBER)
    assert sub.opted_out and not sub.consent


async def test_the_router_answers_only_when_on_and_asked(session, rec, kitchen):
    # Off: nobody.
    assert await router.route(session, event("Sweet & Snacks")) is None
    # Test mode: only the test numbers.
    await config.save(session, {"mode": "test", "test_numbers": [NUMBER]}, "t")
    assert await router.route(session, event("Sweet & Snacks", number="919800000999")) is None
    done = await router.route(session, event("Sweet & Snacks"))
    assert done == {"status": "ok", "reason": "snacks: welcome"}
    # Another flow's button is never Sweet & Snacks'.
    assert await router.route(session, event(button="party:start", title="Start")) is None
    # The asked pass (before Party Orders) takes only its own words and buttons.
    assert await router.route(session, event("hello"), asked=True) is None
    # Typing a name when asked for one goes to Sweet & Snacks.
    await router.route(session, event(button="sns:sub", title="Start Subscription"))
    done = await router.route(session, event("Meena"))
    assert done["reason"] == "snacks: ask_pin"


async def test_the_same_message_twice_is_answered_once(session, rec, cfg, kitchen):
    ev = event("Sweet & Snacks")
    assert (await router.route(session, ev))["status"] == "ok"
    assert (await router.route(session, ev))["reason"] == "snacks: duplicate"


async def test_a_subscriber_gets_the_manage_menu(session, rec, cfg, kitchen):
    sub = await to_shop(session, cfg)
    sub.status = "active"
    await session.flush()
    assert await say(session, cfg, "Sweet & Snacks") == "manage"
    assert rec.rows() == [r.id for r in c.MANAGE_ROWS]
    assert await say(session, cfg, button="sns:m:pause", title="Pause") == "pause_ask"
    assert rec.buttons() == ["Yes, Pause", "Keep My Plan"]
    assert await say(session, cfg, button="sns:keep_plan", title="Keep My Plan") == "kept"
    assert (await subs.current(session, NUMBER)).status == "active"
