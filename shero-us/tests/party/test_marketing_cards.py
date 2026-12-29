"""The Party orders page's marketing cards: the discount the paid orders were
given (everyone), and the Google Ads spend an admin types in per month
(admins only; an executive never sees it nor may change it)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio

from app.admin.deps import require_admin
from app.db.models import AdminUser, PartyOrder
from app.party import config, rules
from tests.party.test_admin import PAGE, _card, _settings_form
from tests.services.test_ad_report import campaign_cards

NOW = datetime.now(timezone.utc)
EVENT = date(2031, 3, 7)
DAYS = "from=2031-03-07&to=2031-03-07"


def login(client, role: str | None) -> None:
    client.app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True, role=role)


@pytest_asyncio.fixture
async def party_orders(session, cfg):
    """Two real paid orders (discounts 100 + 50), a test payment (discount
    400) and an unpaid one (discount 800): only 150 is discount given."""
    for n, (paid, test, discount) in enumerate(((True, False, "100"), (True, False, "50"),
                                                (True, True, "400"), (False, False, "800"))):
        session.add(PartyOrder(
            number=f"PO-DISC-{n}", token=f"disc-token-{n}", whatsapp_number=f"9198765111{n}0",
            event_date=EVENT, discount=Decimal(discount), total=Decimal("1000"),
            paid_at=NOW if paid else None, amount_paid=Decimal("1000") if paid else None,
            test_payment=test, last_activity_at=NOW))
    await session.flush()


async def test_discount_counts_real_paid_orders_only(session, party_orders, client):
    login(client, "executive")
    assert _card(client.get(f"{PAGE}?{DAYS}").text, "Discount given") == rules.show(150)
    # ...and follows the date filter like the other cards.
    page = client.get(f"{PAGE}?from=2031-04-01&to=2031-04-30").text
    assert _card(page, "Discount given") == rules.show(0)


async def test_admin_enters_monthly_spend_and_sees_the_months_the_dates_touch(
        session, cfg, client):
    login(client, "admin")
    for month, amount in (("2031-03", "1,500"), ("2031-04", "700"), ("2031-02", "90")):
        saved = client.post(f"{PAGE}/ad-spend", data={"month": month, "amount": amount})
        assert saved.status_code == 303
    assert (await config.load(session, fresh=True)).ad_spend == {
        "2031-02": Decimal("90"), "2031-03": Decimal("1500"), "2031-04": Decimal("700")}

    page = client.get(f"{PAGE}?{DAYS}").text
    assert "data-party-ad-spend" in page
    assert _card(page, "Ad spend (Google Ads, entered by hand)") == rules.show(1500)
    page = client.get(f"{PAGE}?from=2031-03-20&to=2031-04-02").text
    assert _card(page, "Ad spend (Google Ads, entered by hand)") == rules.show(2200)
    assert _card(client.get(PAGE).text, "Ad spend (Google Ads, entered by hand)") \
        == rules.show(2290)                                    # no dates: every month

    # 0 removes a month; a Settings save keeps the rest.
    client.post(f"{PAGE}/ad-spend", data={"month": "2031-02", "amount": "0"})
    assert "2031-02" not in (await config.load(session, fresh=True)).ad_spend
    assert client.post(f"{PAGE}/settings", data=_settings_form(cfg)).status_code == 303
    assert (await config.load(session, fresh=True)).ad_spend == {
        "2031-03": Decimal("1500"), "2031-04": Decimal("700")}


async def test_a_bad_month_or_amount_is_refused(session, cfg, client):
    login(client, "admin")
    for form in ({"month": "March", "amount": "10"}, {"month": "2031-13", "amount": "10"},
                 {"month": "2031-03", "amount": "-5"}, {"month": "2031-03", "amount": "lots"}):
        assert client.post(f"{PAGE}/ad-spend", data=form).status_code == 303
    assert (await config.load(session, fresh=True)).ad_spend == {}


async def test_an_executive_never_sees_or_changes_spend(session, cfg, party_orders, client):
    await config.save(session, {**cfg.model_dump(), "ad_spend": {"2031-03": "1500"}}, "t@shero")
    login(client, "executive")
    page = client.get(f"{PAGE}?{DAYS}").text
    assert "Discount given" in page
    for hidden in ("data-party-ad-spend", "Ad spend", "Google Ads", rules.show(1500)):
        assert hidden not in page
    assert client.post(f"{PAGE}/ad-spend",
                       data={"month": "2031-03", "amount": "1"}).status_code == 403
    assert (await config.load(session, fresh=True)).ad_spend == {"2031-03": Decimal("1500")}


@pytest.mark.parametrize("role", ["admin", None])
async def test_an_admin_or_an_unsaved_login_sees_spend(session, cfg, client, role):
    login(client, role)
    page = client.get(PAGE).text
    assert "data-party-ad-spend" in page and "none entered for these dates" in page


@pytest.fixture
def meta(monkeypatch):
    """Meta set up for this business, with Meta's answer faked: 40 + 60 on
    Party campaigns, the rest on SMO's and SFT's (never counted here)."""
    from app.core.config import settings
    from app.services import ad_spend
    monkeypatch.setattr(settings, "meta_ads_account_id", "act_111222333")
    monkeypatch.setattr(settings, "meta_ads_token", "test-token-000000")
    monkeypatch.setattr(settings, "meta_ads_campaign_match", "SMO")

    async def fake_fetch(account, params):
        return [{"campaign_name": "Party Order WA-02", "spend": "40.00", "account_currency": "USD"},
                {"campaign_name": "Party Whatsapp -01", "spend": "60.00"},
                {"campaign_name": "SMO -03 WA", "spend": "1000.00"},
                {"campaign_name": "US_SFT_Leads", "spend": "25.00"}]

    monkeypatch.setattr(ad_spend, "_fetch", fake_fetch)
    ad_spend._cache.clear()
    yield ad_spend
    ad_spend._cache.clear()


async def test_admin_sees_meta_spend_on_party_campaigns_only(session, cfg, client, meta):
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}").text
    assert "data-party-meta-spend" in page
    assert _card(page, "Ad spend (Meta, Party campaigns)") == rules.show(Decimal("100.00"))
    assert "Party Order WA-02" in page and "SMO -03 WA" not in page


async def _from_ads(session, rows) -> None:
    """People whose first message came from an ad: (phone, ad id, when)."""
    from app.db.models import Customer
    for phone, ad, when in rows:
        session.add(Customer(whatsapp_number=phone, lead_source="Meta Ad", ad_id=ad, created_at=when))
    await session.flush()


async def test_campaign_cards_count_who_each_party_campaign_brought(session, cfg, party_orders, client,
                                                                    meta, monkeypatch):
    async def ad_map(**_):
        return {"a1": "Party Order WA-02", "a2": "Party Whatsapp -01", "s1": "SMO -03 WA"}
    monkeypatch.setattr(meta, "ad_campaigns", ad_map)
    inside, outside = datetime(2031, 3, 7, 12, tzinfo=timezone.utc), datetime(2031, 3, 9, 12, tzinfo=timezone.utc)
    await _from_ads(session, [
        ("919876511100", "a1", inside),            # the only one with a party order
        ("919000000001", "a1", inside), ("919000000002", "a1", outside),
        ("919000000003", "s1", inside)])           # SMO's ad: never here
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}").text
    cards = campaign_cards(page)
    assert list(cards) == ["Party Whatsapp -01", "Party Order WA-02"]       # largest spend first
    assert cards["Party Order WA-02"][:3] == [rules.show(Decimal("20")), rules.show(Decimal("40")), "2"]
    assert cards["Party Whatsapp -01"][0] == "—" and cards["Party Whatsapp -01"][2] == "0"
    assert "1 of these 2 started a party order" in page
    assert 'href="#meta-campaigns"' not in page.split("data-campaign-cards", 1)[1].split("</section>", 1)[0]
    # All dates: the third person counts too.
    assert campaign_cards(client.get(PAGE).text)["Party Order WA-02"][2] == "3"
    login(client, "executive")
    assert "data-campaign-cards" not in client.get(f"{PAGE}?{DAYS}").text


async def test_no_campaign_cards_when_meta_cannot_be_read(session, cfg, client, meta, monkeypatch):
    async def broken(account, params):
        raise RuntimeError("down")
    monkeypatch.setattr(meta, "_fetch", broken)
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}")
    assert page.status_code == 200 and "data-campaign-cards" not in page.text


async def test_an_executive_never_sees_meta_spend(session, cfg, client, meta):
    login(client, "executive")
    page = client.get(f"{PAGE}?{DAYS}").text
    assert "data-party-meta-spend" not in page and "Party Order WA-02" not in page


async def test_meta_down_shows_a_dash_not_a_wrong_number(session, cfg, client, meta, monkeypatch):
    async def broken(account, params):
        raise RuntimeError("Meta is down")

    monkeypatch.setattr(meta, "_fetch", broken)
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}").text
    assert _card(page, "Ad spend (Meta, Party campaigns)") == "—"
    assert "Meta could not be read just now" in page


async def test_the_dashboard_is_laid_out_as_smo_us(session, cfg, party_orders, client):
    """Owner, 18 Dec 2026: every dashboard arranged like SMO US's. Two real paid
    orders of 1000 (the test payment is in no figure) of 4 leads; 1500 spent."""
    import re
    await config.save(session, {**cfg.model_dump(), "ad_spend": {"2031-03": "1500"}}, "t@shero")

    def rows(page):
        return [re.findall(r'data-us-card="([a-z-]+)"', part.split('data-kpi-row="2"', 1)[0])
                for part in page.split('data-kpi-row="')[1:]]

    login(client, "admin")
    page = client.get(PAGE).text
    assert rows(page) == [["ad-spend", "leads", "cpl", "confirmed", "revenue"],
                          ["cost-per-order", "roas", "conversion", "repeat-rate", "run-rate", "pending", "executive"]]
    assert _card(page, "Cost per order") == rules.show(750)          # 1500 / 2 paid
    assert _card(page, "ROAS") == "1.33×"                             # 2000 / 1500
    # New customer conversion: 2 of 4 leads paid their phone's first party order.
    assert _card(page, "New customer conversion") == "50.0%"
    assert "data-kpi-weeks" in page
    assert page.index("data-kpi-row") < page.index("data-party-waiting") < page.index("data-party-details")
    login(client, "executive")
    page = client.get(PAGE).text
    assert rows(page) == [["leads", "confirmed", "revenue"],
                          ["conversion", "repeat-rate", "run-rate", "pending", "executive"]]
    assert "Ad spend" not in page and ">ROAS<" not in page


def test_party_figures_never_divide_by_nothing():
    from types import SimpleNamespace
    from app.party.admin import performance
    none = performance(0, 0, 0, Decimal(0), None, None)
    assert none["spend"] is none["cpl"] is none["roas"] is none["conversion"] is None
    google = {"total": Decimal("100"), "months": ["Mar 2031"]}
    meta = SimpleNamespace(total=Decimal("50"), error=None)
    both = performance(10, 3, 3, Decimal("600"), google, meta)
    assert (both["spend"], both["cpl"], both["per_order"], both["roas"], both["conversion"]) == \
        (Decimal("150"), Decimal("15.00"), Decimal("50.00"), Decimal("4.00"), 30)
    # Nothing entered and Meta down: unknown, never a made-up 0.
    down = performance(10, 3, 3, Decimal("600"), {"total": Decimal(0), "months": []},
                       SimpleNamespace(total=Decimal(0), error="Meta is down"))
    assert down["spend"] is None and down["roas"] is None


async def test_the_run_rate_card_follows_the_dates(session, cfg, party_orders, client):
    """Owner, 21 Dec 2026: Run rate on the Party dashboard too: revenue in the
    dates / their days (to today) * days in the month. By paid day, All time
    starts at the first paid order (today here): 2000 of real payments in 1 day."""
    from app.services import targets
    login(client, "executive")
    today = datetime.now(cfg.tz).date()
    pace = targets.pace(today, today, 2, Decimal("2000"), {})
    page = client.get(f"{PAGE}?by=paid").text
    assert _card(page, "Run rate") == rules.show(pace.revenue_rate)
    assert f"÷ 1 days × {pace.days_in_month}" in page.split('data-us-card="run-rate"', 1)[1].split("</details>", 1)[0]
    # By event day (the default) these parties are in 2031: no day of them has
    # come, so nothing to count, never a made-up pace.
    assert _card(client.get(PAGE).text, "Run rate") == "—"
    assert _card(client.get(f"{PAGE}?{DAYS}").text, "Run rate") == "—"
