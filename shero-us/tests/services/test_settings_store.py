"""Admin settings: encryption at rest, environment fallback, live override."""

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.models import AppSetting
from app.services.settings_store import (
    EDITABLE_KEYS,
    SETTING_GROUPS,
    SecretsUnavailable,
    apply_overrides,
    decrypt,
    encrypt,
    load_overrides,
    save,
    save_many,
    stored_keys,
)

# A valid Fernet key, for tests only.
TEST_KEY = "dGVzdC1rZXktZm9yLXVuaXQtdGVzdHMtMzIteWVzLWs="


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch):
    monkeypatch.setattr(settings, "settings_encryption_key", TEST_KEY)


# --- encryption --------------------------------------------------------------
def test_round_trip():
    token = encrypt("sk_live_supersecret")
    assert token != "sk_live_supersecret"
    assert decrypt(token) == "sk_live_supersecret"


def test_ciphertext_differs_each_time():
    """Fernet includes a random IV, so equal secrets look different at rest."""
    assert encrypt("same") != encrypt("same")


def test_decrypt_returns_none_after_a_key_rotation(monkeypatch):
    """An unreadable value must fall back to the environment, not crash."""
    token = encrypt("secret")
    monkeypatch.setattr(settings, "settings_encryption_key",
                        "b3RoZXIta2V5LWZvci11bml0LXRlc3RzLTMyLXllcw==")
    assert decrypt(token) is None


def test_a_passphrase_is_accepted_and_derived():
    """Not everyone will paste a real Fernet key; derive one rather than fail."""
    from app.core.config import settings as live

    original = live.settings_encryption_key
    try:
        live.settings_encryption_key = "just-a-passphrase"
        assert decrypt(encrypt("value")) == "value"
    finally:
        live.settings_encryption_key = original


def test_secrets_are_refused_without_a_key(monkeypatch):
    monkeypatch.setattr(settings, "settings_encryption_key", "")
    with pytest.raises(SecretsUnavailable):
        encrypt("secret")


# --- storage -----------------------------------------------------------------
async def test_secret_is_encrypted_in_the_table(session):
    await save(session, "ZOHO_CLIENT_SECRET", "sk_test_abc123", updated_by="me")
    await session.flush()

    row = await session.scalar(
        select(AppSetting).where(AppSetting.key == "ZOHO_CLIENT_SECRET"))
    assert row.is_secret is True
    assert "sk_test_abc123" not in (row.value or ""), "stored in the clear"
    assert decrypt(row.value) == "sk_test_abc123"


async def test_non_secret_is_stored_readable(session):
    await save(session, "ZOHO_DATA_CENTER", "in")
    await session.flush()

    row = await session.scalar(
        select(AppSetting).where(AppSetting.key == "ZOHO_DATA_CENTER"))
    assert row.is_secret is False
    assert row.value == "in"


async def test_blank_value_clears_the_override(session):
    await save(session, "ZOHO_DATA_CENTER", "in")
    await session.flush()
    await save(session, "ZOHO_DATA_CENTER", "")
    await session.flush()

    assert await stored_keys(session) == set()


async def test_unknown_key_is_refused(session):
    with pytest.raises(ValueError, match="not an editable setting"):
        await save(session, "DATABASE_URL", "postgres://somewhere-else")


async def test_load_overrides_decrypts(session):
    await save(session, "ZOHO_CLIENT_SECRET", "sk_test_xyz")
    await save(session, "ZOHO_DATA_CENTER", "eu")
    await session.flush()

    overrides = await load_overrides(session)
    assert overrides["ZOHO_CLIENT_SECRET"] == "sk_test_xyz"
    assert overrides["ZOHO_DATA_CENTER"] == "eu"


# --- applying ----------------------------------------------------------------
async def test_overrides_take_effect_on_the_live_settings(session, monkeypatch):
    monkeypatch.setattr(settings, "zoho_data_center", "com")
    await save(session, "ZOHO_DATA_CENTER", "in")
    await session.flush()

    applied = await apply_overrides(session)
    assert applied == 1
    assert settings.zoho_data_center == "in"
    # The derived host must follow, or every Zoho call would hit the wrong DC.
    assert settings.zoho_api_url == "https://www.zohoapis.in"


async def test_numeric_settings_are_coerced(session, monkeypatch):
    monkeypatch.setattr(settings, "payment_reminder_minutes", 15)
    await save(session, "PAYMENT_REMINDER_MINUTES", "20")
    await session.flush()
    await apply_overrides(session)

    assert settings.payment_reminder_minutes == 20
    assert isinstance(settings.payment_reminder_minutes, int)


async def test_blank_secret_in_a_form_keeps_the_existing_value(session):
    """The form never renders a secret back, so blank means 'unchanged'."""
    await save(session, "ZOHO_CLIENT_SECRET", "sk_test_original")
    await session.flush()

    changed = await save_many(session, {"ZOHO_CLIENT_SECRET": ""}, updated_by="me")
    assert changed == []

    overrides = await load_overrides(session)
    assert overrides["ZOHO_CLIENT_SECRET"] == "sk_test_original"


async def test_save_many_reports_only_real_changes(session, monkeypatch):
    monkeypatch.setattr(settings, "zoho_data_center", "com")
    monkeypatch.setattr(settings, "zoho_orders_module", "Orders")

    changed = await save_many(session, {
        "ZOHO_DATA_CENTER": "in",       # changed
        "ZOHO_ORDERS_MODULE": "Orders",  # same as current
    })
    assert changed == ["ZOHO_DATA_CENTER"]


# --- clearing: "Disconnect Zoho" must really disconnect ----------------------
@pytest.fixture
def env_token_blank(monkeypatch):
    """The environment holds no Zoho token, as on the test machine."""
    from app.services import settings_store

    monkeypatch.setenv("ZOHO_REFRESH_TOKEN", "")
    monkeypatch.setattr(settings, "zoho_refresh_token", "")
    settings_store._applied.clear()
    yield
    settings_store._applied.clear()


async def test_clearing_a_token_takes_effect_in_memory_at_once(session, env_token_blank):
    """Otherwise the server keeps using the forgotten token until a restart."""
    await save(session, "ZOHO_REFRESH_TOKEN", "1000.tok")
    await session.flush()
    await apply_overrides(session)
    assert settings.zoho_refresh_token == "1000.tok"

    await save(session, "ZOHO_REFRESH_TOKEN", "")
    assert settings.zoho_refresh_token == ""


async def test_a_clearable_blank_clears_even_where_the_override_was_never_loaded(
        session, env_token_blank):
    """A script that disconnects starts with the environment's blank in memory."""
    await save(session, "ZOHO_REFRESH_TOKEN", "1000.tok")
    await session.flush()
    settings.zoho_refresh_token = ""     # never applied here

    changed = await save_many(session, {"ZOHO_REFRESH_TOKEN": ""},
                              allow_blank={"ZOHO_REFRESH_TOKEN"})
    assert changed == ["ZOHO_REFRESH_TOKEN"]
    assert await stored_keys(session) == set()


async def test_the_periodic_refresh_drops_an_override_removed_elsewhere(
        session, env_token_blank):
    await save(session, "ZOHO_REFRESH_TOKEN", "1000.tok")
    await session.flush()
    await apply_overrides(session)
    assert settings.zoho_refresh_token == "1000.tok"

    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == "ZOHO_REFRESH_TOKEN"))).scalar_one()
    await session.delete(row)                       # as another process would
    await session.flush()

    await apply_overrides(session)
    assert settings.zoho_refresh_token == ""


# --- the editable surface ----------------------------------------------------
def test_every_grouped_field_is_editable():
    """Editable: the Settings form's fields, plus those saved from their own
    pages (Bot replies)."""
    from app.services.settings_store import OTHER_EDITABLE

    grouped = {key for fields in SETTING_GROUPS.values() for key, _, _ in fields}
    others = {key for key, _, _ in OTHER_EDITABLE}
    assert grouped | others == set(EDITABLE_KEYS)
    assert others == {"BOT_REPLY_MODE", "BOT_ALLOWED_NUMBERS",
                      "BOT_REPLY_TRIGGER", "BOT_TRIGGER_KEYWORDS", "BOT_WELCOME_MENU",
                      "ORDER_ALERT_NUMBERS", "ASK_CUSTOMER_EMAIL", "TEST_PAYMENTS",
                      "DASHBOARD_TARGETS",               # Settings' Monthly targets card
                      "SFT_TARGETS",                     # SFT Settings' Monthly targets card
                      "KPI_TARGETS",                     # Settings' KPI targets card
                      "DASHBOARD_KPI_ORDER",             # the Dashboard's Arrange cards
                      "INTEGRATION_API_KEY",             # the Integration API card
                      "SFT_PLATFORM_WEBHOOK_SECRET",     # SFT Settings' course platform card
                      "META_ADS_SFT_CAMPAIGN_MATCH",     # SFT Settings' Meta ad spend card
                      # SMO India Settings' Shero POS card
                      "POS_SYNC", "POS_BASE_URL", "POS_API_TOKEN",
                      "POS_TEST_ORDERS", "POS_KITCHEN_SYNC",
                      "POS_KITCHENS_ONLY",               # SMO India Kitchens page's switch
                      # the Status webhook card
                      "OPS_WEBHOOK_URL", "OPS_WEBHOOK_SECRET",
                      # the Orders page's Book riders automatically switches
                      "SHIPROCKET_AUTO_BOOK", "SHADOWFAX_AUTO_BOOK"}


def test_every_editable_key_is_a_real_setting():
    """A typo here would silently do nothing when saved."""
    unknown = [key for key in EDITABLE_KEYS if not hasattr(settings, key.lower())]
    assert unknown == []


def test_credentials_are_marked_secret():
    for key in ("ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN"):
        assert EDITABLE_KEYS[key][1] is True, f"{key} should be stored encrypted"


def test_service_keys_are_read_from_env_only():
    """Gallabox, Stripe, Uber, Meta and Maps keys are not on the Settings page."""
    for key in ("GALLABOX_API_KEY", "GALLABOX_WEBHOOK_TOKEN", "STRIPE_SECRET_KEY",
                "STRIPE_WEBHOOK_SECRET", "UBER_CLIENT_SECRET", "META_SYSTEM_USER_TOKEN",
                "GOOGLE_MAPS_API_KEY", "GOOGLE_MAPS_BROWSER_KEY"):
        assert key not in EDITABLE_KEYS


async def test_an_old_saved_service_key_is_ignored(session, monkeypatch):
    """A value saved before the key moved to .env must not override .env."""
    from app.db.models import AppSetting
    from app.services.settings_store import apply_overrides

    monkeypatch.setattr(settings, "stripe_currency", "usd")
    session.add(AppSetting(key="STRIPE_CURRENCY", value="eur", is_secret=False))
    await session.flush()

    await apply_overrides(session)
    assert settings.stripe_currency == "usd"


def test_database_url_is_not_editable_from_the_browser():
    """Repointing the database from a web form is not a thing we allow."""
    assert "DATABASE_URL" not in EDITABLE_KEYS
    assert "ADMIN_SESSION_SECRET" not in EDITABLE_KEYS
    assert "SETTINGS_ENCRYPTION_KEY" not in EDITABLE_KEYS


@pytest.mark.parametrize("value, ok", [("1", True), ("2.5", True), ("12", True),
                                       ("0", False), ("13", False), ("two", False)])
def test_the_uber_hours_must_be_sensible(value, ok):
    from app.services.settings_store import SettingValueError, check_value

    if ok:
        check_value("UBER_DISPATCH_HOURS_BEFORE", value)
    else:
        with pytest.raises(SettingValueError):
            check_value("UBER_DISPATCH_HOURS_BEFORE", value)
