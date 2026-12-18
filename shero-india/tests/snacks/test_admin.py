"""Sweet & Snacks' own dashboard: every sidebar tab, one plan's page and its
buttons, delivery updates, the menu, offers, loyalty, settings, the CRM
CSV, and Delete (the bot forgets the number: its next message is a new lead)."""

from __future__ import annotations

import pytest

from app.snacks import config, loyalty, subs
from app.snacks import menu as snack_menu
from tests.snacks.conftest import BOX, NUMBER, say, to_shop
from tests.snacks.test_cycles import subscribed

pytestmark = pytest.mark.asyncio

TABS = ("", "subscriptions", "deliveries", "menu", "offers", "loyalty", "nudges", "kitchens",
        "payouts", "customers", "messages", "settings")


async def test_every_tab_and_its_own_sidebar(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    for tab in TABS:
        page = client.get(f"/dst/admin/snacks?tab={tab}")
        assert page.status_code == 200, (tab, page.text[:2000])
        assert "data-side-nav" in page.text
        for label in ("Subscriptions", "Deliveries", "Menu", "Offers", "Loyalty", "Nudges",
                      "Kitchens", "Payouts", "Customers", "Bot replies", "Settings"):
            assert label in page.text
    one = client.get(f"/dst/admin/snacks?sub={sub.number}")
    assert one.status_code == 200 and f'data-snacks-one="{sub.number}"' in one.text
    assert "SNS-O-2001" in one.text and "Take over the chat" in one.text
    listed = client.get("/dst/admin/snacks?tab=subscriptions&view=active")
    assert sub.number in listed.text
    dash = client.get("/dst/admin/snacks")
    assert "data-snacks-funnel" in dash.text and "Drop-off funnel" in dash.text
    assert client.get("/dst/admin/snacks?sub=SNS-1").status_code == 303


async def test_the_sample_menu_banner_until_saved(session, rec, cfg, client):
    page = client.get("/dst/admin/snacks?tab=menu")
    assert "data-snacks-sample" in page.text and "Mysore Pak" in page.text
    done = client.post("/dst/admin/snacks/menu/product", data={
        "name": "Rava Ladoo", "category": "sweets", "description": "With ghee", "veg": "1",
        "on_menu": "1", "pack_label": ["250g", ""], "pack_price": ["150", ""],
        "pack_ppp": ["90", ""]})
    assert done.status_code == 303
    snack_menu.clear_cache()
    menu = await snack_menu.load(session, fresh=True)
    assert not menu.sample
    made = next(p for p in menu.products if p.name == "Rava Ladoo")
    assert made.packs[0].label == "250g" and made.packs[0].ppp == 90
    page = client.get("/dst/admin/snacks?tab=menu")
    assert "data-snacks-sample" not in page.text and "Rava Ladoo" in page.text
    client.post(f"/dst/admin/snacks/menu/product/{made.id}", data={"action": "hide"})
    menu = await snack_menu.load(session, fresh=True)
    assert not menu.product(made.id).on_menu


async def test_settings_save_and_turn_it_on(session, client):
    done = client.post("/dst/admin/snacks/settings", data={
        "section": "main", "mode": "test", "test_numbers": "9876500001",
        "keywords": "sweet & snacks\nsnack box", "time_slots": "Evening 6-9 PM",
        "monthly_deliveries": "3, 4", "min_box_value": "250", "payment_reminder": "1"})
    assert done.status_code == 303
    cfg = await config.load(session, fresh=True)
    assert cfg.mode == "test" and cfg.test_numbers == ["919876500001"]
    assert cfg.time_slots == ["Evening 6-9 PM"] and cfg.min_box_value == 250
    assert cfg.auto_debit is False
    bad = client.post("/dst/admin/snacks/settings", data={
        "section": "main", "review_days_before": "2", "cutoff_days_before": "5"})
    assert bad.status_code == 303
    assert (await config.load(session, fresh=True)).review_days_before == 5


async def test_a_delivery_update_from_the_deliveries_tab(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    rec.clear()
    done = client.post("/dst/admin/snacks/delivery/SNS-O-2001", data={"status": "out"})
    assert done.status_code == 303
    d = (await subs.deliveries(session, sub))[0]
    assert d.status == "out" and "SNS-O-2001" in rec.bodies()[-1]
    page = client.get("/dst/admin/snacks?tab=deliveries")
    assert "SNS-O-2001" in page.text and "Out for delivery" in page.text


async def test_the_plan_buttons(session, rec, cfg, kitchen, client):
    sub = await to_shop(session, cfg)
    done = client.post(f"/dst/admin/snacks/sub/{sub.number}/action", data={"action": "take"})
    assert done.status_code == 303 and sub.with_team
    client.post(f"/dst/admin/snacks/sub/{sub.number}/action", data={"action": "close"})
    assert sub.closed_at and sub.status == "closed"
    client.post(f"/dst/admin/snacks/sub/{sub.number}/action", data={"action": "reopen"})
    assert sub.closed_at is None and sub.status == "lead"


async def test_offers_and_loyalty(session, client):
    done = client.post("/dst/admin/snacks/offers", data={
        "code": "snack50", "title": "₹50 off", "discount_type": "flat",
        "discount_value": "50", "listed": "1", "is_active": "1"})
    assert done.status_code == 303
    page = client.get("/dst/admin/snacks?tab=offers")
    assert "SNACK50" in page.text
    client.post("/dst/admin/snacks/loyalty", data={"enabled": "1", "name": "Snack Rewards",
                                                    "points_per_currency": "1",
                                                    "point_value": "0.5"})
    policy = await loyalty.policy(session)
    assert policy.enabled and policy.name == "Snack Rewards"


async def test_the_crm_csv(session, rec, cfg, kitchen, client):
    sub = await to_shop(session, cfg)
    client.post(f"/dst/snacks/{sub.token}/box", json={"items": BOX})
    csv = client.get("/dst/admin/snacks/export.csv")
    assert csv.status_code == 200
    head, row = csv.text.splitlines()[:2]
    assert head.startswith("ID,Created,Name,Phone,Entry Source,Order Type,Stage")
    assert sub.number in row and "600001" in row and "Mysore Pak" in row


async def test_delete_forgets_the_number(session, rec, cfg, kitchen, client):
    sub = await to_shop(session, cfg)
    old = sub.id
    page = client.get("/dst/admin/snacks?tab=customers")
    assert "data-snacks-delete" in page.text and NUMBER in page.text
    done = client.post("/dst/admin/snacks/customers/delete", data={"number": NUMBER})
    assert done.status_code == 303
    assert await subs.current(session, NUMBER) is None
    assert await subs.plans_of(session, NUMBER) == []
    # Their next message is a brand-new lead.
    assert await say(session, cfg, "Sweet & Snacks") == "welcome"
    fresh = await subs.current(session, NUMBER)
    assert fresh.id != old and fresh.customer_name is None and fresh.postal_code is None


async def test_delete_keeps_a_really_paid_plan(session, rec, cfg, kitchen, client):
    sub = await subscribed(session, cfg, client)
    for cycle in await subs.cycles(session, sub):
        cycle.test_payment = False
    await session.flush()
    done = client.post("/dst/admin/snacks/customers/delete", data={"number": NUMBER})
    assert done.status_code == 303
    assert await subs.current(session, NUMBER) is not None
