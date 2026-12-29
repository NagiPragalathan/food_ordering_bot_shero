"""Google Ads on Party Orders' dashboard: connected on the Settings tab, read
live from Google (admins only), and the hand-typed spend when it fails."""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy import select

from app.core import tenants
from app.core.config import settings_for
from app.db.models import AppSetting, PartyOrder
from app.party import config, rules
from app.services import google_ads
from tests.party.test_admin import PAGE, _card
from tests.party.test_marketing_cards import login

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SERVICE = json.dumps({
    "type": "service_account", "client_email": "ads@shero.iam.gserviceaccount.com",
    "token_uri": "https://evil.example/token",
    "private_key": KEY.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()})
USER = json.dumps({"type": "authorized_user", "client_id": "id", "client_secret": "cs",
                   "refresh_token": "rt"})
SEARCH = "https://googleads.googleapis.com/v26/customers/1234567890/googleAds:searchStream"
FIELDS = ("google_ads_customer_id", "google_ads_login_customer_id",
          "google_ads_campaign_match", "google_ads_credentials_json")


def row(name, micros, clicks=0, impressions=100, conversions=0, currency="INR",
        day="2031-03-05"):
    # As Google's REST answers: 64-bit numbers are strings.
    return {"campaign": {"name": name}, "customer": {"currencyCode": currency},
            "segments": {"date": day},
            "metrics": {"costMicros": str(micros), "clicks": str(clicks),
                        "impressions": str(impressions), "conversions": conversions}}


@pytest.fixture
def own(monkeypatch):
    """India's settings, with Google Ads not connected."""
    own = settings_for(tenants.DST)
    monkeypatch.setattr(own, "settings_encryption_key", "test key")
    for name in FIELDS:
        monkeypatch.setattr(own, name, "")
    google_ads.clear_cache()
    yield own
    google_ads.clear_cache()


@pytest.fixture
def connected(own):
    own.google_ads_customer_id = "123-456-7890"
    own.google_ads_credentials_json = USER
    return own


@pytest.fixture
def google():
    with respx.mock(assert_all_called=False, using="httpx") as mock:
        mock.post(google_ads.TOKEN_URL).respond(json={"access_token": "at", "expires_in": 3600})
        mock.route(host="testserver").pass_through()     # the page's own test client
        yield mock


def asked(google) -> list[httpx.Request]:
    """What was sent to Google."""
    return [c.request for c in google.calls if c.request.url.host != "testserver"]


async def _orders(session):
    """Two leads started on 5 March 2031, one of them paid 6000."""
    for n, paid in enumerate((True, False)):
        session.add(PartyOrder(
            number=f"PO-GADS-{n}", token=f"gads-{n}", whatsapp_number=f"9198765222{n}0",
            created_at=datetime(2031, 3, 5, 6, tzinfo=timezone.utc), total=Decimal("6000"),
            paid_at=datetime(2031, 3, 6, tzinfo=timezone.utc) if paid else None,
            amount_paid=Decimal("6000") if paid else None,
            last_activity_at=datetime(2031, 3, 6, tzinfo=timezone.utc)))
    await session.flush()


@pytest.fixture
def in_2031(monkeypatch):
    """`today` for the report only: the dates below are not in the future."""
    real = google_ads.report

    async def report(first, last, today):
        return await real(first, last, date(2031, 4, 1))
    monkeypatch.setattr(google_ads, "report", report)


DAYS = "from=2031-03-01&to=2031-03-31"


async def test_live_cards_and_campaigns(session, cfg, client, connected, google, in_2031):
    connected.google_ads_campaign_match = "party, catering"
    await _orders(session)
    search = google.post(SEARCH).respond(json=[
        {"results": [row("Party Chennai", 1_000_000_000, 40, 2000, 3),
                     row("Kitchen partners", 700_000_000, 9)]},
        {"results": [row("CATERING leads", 500_000_000, 10), row("Party old", 0, 0, 0)]}])
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}").text

    assert _card(page, "Ad spend") == rules.show(1500)
    assert _card(page, "CPL") == rules.show(750)
    assert _card(page, "Cost per order") == rules.show(1500)
    assert _card(page, "ROAS") == "4.00x"
    assert "Party Chennai" in page and "CATERING leads" in page
    assert "Kitchen partners" not in page and "Party old" not in page
    assert rules.show(700) in page                      # said to be left out
    assert "Google Ads, live" in page and "entered by hand" not in page

    sent = search.calls.last.request
    assert sent.headers["authorization"] == "Bearer at"
    assert "login-customer-id" not in sent.headers
    assert "BETWEEN '2031-03-01' AND '2031-03-31'" in json.loads(sent.content)["query"]
    client.get(f"{PAGE}?{DAYS}")
    assert search.call_count == 1                       # kept for ten minutes


async def test_an_executive_sees_nothing_and_google_is_not_asked(
        session, cfg, client, connected, google):
    search = google.post(SEARCH).respond(json=[])
    login(client, "executive")
    assert "Google Ads" not in client.get(PAGE).text
    assert "Google Ads" not in client.get(f"{PAGE}?tab=settings").text
    assert client.post(f"{PAGE}/google-ads", data={"disconnect": "1"}).status_code == 403
    assert not search.called


async def test_a_failure_shows_the_hand_typed_spend_and_why(
        session, cfg, client, connected, google, in_2031):
    await config.save(session, {**cfg.model_dump(), "ad_spend": {"2031-03": "9000"}}, "t@shero")
    google.post(SEARCH).respond(403, json=[{"error": {"message": "denied", "details": [
        {"errors": [{"errorCode": {"authorizationError":
                                   "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION"},
                     "message": "x"}]}]}}])
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}").text
    assert _card(page, "Ad spend") == rules.show(9000)
    assert "Google Ads, entered by hand" in page
    assert "data-party-google-ads-error" in page and "only Test access" in page


async def test_another_currency_is_never_shown_as_rupees(
        session, cfg, client, connected, google, in_2031):
    await _orders(session)
    google.post(SEARCH).respond(json=[{"results": [row("Party", 20_000_000, currency="USD")]}])
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}").text
    assert _card(page, "Ad spend") == "USD 20.00"
    assert _card(page, "ROAS") == "—"


async def test_connecting_with_a_service_account(session, cfg, client, own, google):
    search = google.post(SEARCH).respond(json=[{"results": [row("Party", 1_000_000)]}])
    login(client, "admin")
    form = {"customer_id": "123-456-7890", "login_customer_id": "999-888-7777",
            "campaign_match": "party", "credentials": SERVICE}
    assert client.post(f"{PAGE}/google-ads", data=form).status_code == 303
    assert own.google_ads_customer_id == "1234567890"
    assert search.calls.last.request.headers["login-customer-id"] == "9998887777"

    # The sign-in is signed with the key, and goes to Google whatever the file says.
    token = next(r for r in asked(google) if str(r.url) == google_ads.TOKEN_URL)
    head, body, signature = parse_qs(token.content.decode())["assertion"][0].split(".")

    def raw(text):
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    KEY.public_key().verify(raw(signature), f"{head}.{body}".encode(), padding.PKCS1v15(),
                            hashes.SHA256())
    assert json.loads(raw(body))["iss"] == "ads@shero.iam.gserviceaccount.com"

    # Encrypted at rest, never rendered, and kept when the box is left empty.
    stored = await session.scalar(select(AppSetting).where(
        AppSetting.key == "GOOGLE_ADS_CREDENTIALS_JSON"))
    assert stored.is_secret and "private_key" not in stored.value
    page = client.get(f"{PAGE}?tab=settings").text
    assert "PRIVATE KEY" not in page and "Disconnect" in page
    client.post(f"{PAGE}/google-ads", data={**form, "credentials": "", "campaign_match": ""})
    assert own.google_ads_credentials_json == SERVICE and own.google_ads_campaign_match == ""

    client.post(f"{PAGE}/google-ads", data={"disconnect": "1"})
    assert not own.google_ads_customer_id and not own.google_ads_credentials_json


async def test_the_save_is_committed_before_google_is_asked(
        session, cfg, client, own, google, monkeypatch):
    """SQLite has one writer: an open save would hold up every other write
    for as long as Google takes to answer."""
    order, commit = [], session.commit

    async def committed():
        await commit()
        order.append("commit")

    def answer(request):
        order.append("google")
        return httpx.Response(200, json=[{"results": [row("Party", 1_000_000)]}])
    monkeypatch.setattr(session, "commit", committed)
    google.post(google_ads.TOKEN_URL).mock(side_effect=lambda request: (
        order.append("google"), httpx.Response(200, json={"access_token": "at"}))[1])
    google.post(SEARCH).mock(side_effect=answer)
    login(client, "admin")
    client.post(f"{PAGE}/google-ads", data={"customer_id": "1234567890", "credentials": USER})
    assert order == ["commit", "google", "google"]


async def test_disconnecting_asks_first(session, cfg, client, connected, google):
    login(client, "admin")
    page = client.get(f"{PAGE}?tab=settings").text
    before, dialog = page.split('<dialog id="google-ads-disconnect"')
    assert 'name="disconnect"' not in before
    assert 'name="disconnect"' in dialog.split("</dialog>")[0]


@pytest.mark.parametrize("form", [
    {"customer_id": "12345", "credentials": USER},
    {"customer_id": "1234567890", "login_customer_id": "abc", "credentials": USER},
    {"customer_id": "1234567890", "credentials": ""},
    {"customer_id": "1234567890", "credentials": "not json"},
    {"customer_id": "1234567890", "credentials": '{"type": "service_account"}'},
])
async def test_a_bad_form_saves_nothing(session, cfg, client, own, google, form):
    login(client, "admin")
    assert client.post(f"{PAGE}/google-ads", data=form).status_code == 303
    assert not own.google_ads_customer_id and not asked(google)


async def test_no_encryption_key_saves_nothing(session, cfg, client, own, google):
    own.settings_encryption_key = ""
    login(client, "admin")
    client.post(f"{PAGE}/google-ads", data={"customer_id": "1234567890", "credentials": USER})
    assert not own.google_ads_customer_id
    assert await session.scalar(select(AppSetting).where(
        AppSetting.key == "GOOGLE_ADS_CUSTOMER_ID")) is None


async def test_dates_to_come_and_a_network_failure(own, connected, google):
    with tenants.use(tenants.DST):
        ahead = await google_ads.report(date(2031, 5, 1), None, date(2031, 4, 1))
        assert ahead.spend == 0 and not asked(google)
        google.post(SEARCH).mock(side_effect=httpx.ConnectTimeout("secret detail"))
        failed = await google_ads.report(None, None, date(2031, 4, 1))
    assert failed.error and "secret" not in failed.error


async def test_a_campaigns_days_add_up_and_the_day_wise_table_shows_them(
        session, cfg, client, connected, google, in_2031):
    """Google answers one row a day: the campaign is one row, each day its own."""
    await _orders(session)
    google.post(SEARCH).respond(json=[{"results": [
        row("Party Chennai", 1_000_000_000, 40, day="2031-03-05"),
        row("Party Chennai", 500_000_000, 10, day="2031-03-08")]}])
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}").text
    assert _card(page, "Ad spend") == rules.show(1500)
    campaigns = page.split("data-party-google-campaigns", 1)[1].split("</section>", 1)[0]
    assert campaigns.count("Party Chennai") == 1 and rules.show(1500) in campaigns
    fifth = page.split('data-day-row="2031-03-05"', 1)[1].split("</tr>", 1)[0]
    assert rules.show(1000) in fifth and rules.show(500) in fifth      # spend, and CPL of 2 leads
    assert rules.show(500) in page.split('data-day-row="2031-03-08"', 1)[1].split("</tr>", 1)[0]


async def test_uploaded_people_are_leads_but_not_in_the_cpl(
        session, cfg, client, connected, google, in_2031):
    await _orders(session)
    session.add(PartyOrder(
        number="PO-GADS-UP", token="gads-up", whatsapp_number="919876522290", source="Upload: May",
        created_at=datetime(2031, 3, 5, 6, tzinfo=timezone.utc),
        last_activity_at=datetime(2031, 3, 6, tzinfo=timezone.utc)))
    await session.flush()
    google.post(SEARCH).respond(json=[{"results": [row("Party", 1_500_000_000)]}])
    login(client, "admin")
    page = client.get(f"{PAGE}?{DAYS}").text
    assert _card(page, "Total leads") == "3"
    assert _card(page, "CPL") == rules.show(750)               # 1500 / 2, not / 3
