"""Runtime settings: environment floor, database overrides.

The admin Settings page writes here, so the client can connect Zoho and change
the business rules without a redeploy. The service keys (Gallabox, Stripe,
Uber Direct, Meta, Google Maps) are read from .env only.

Resolution order is database -> environment. On save, the values are applied
straight onto the live `settings` singleton, so every integration client picks
them up without a restart, and any cached OAuth token for a changed service is
dropped.

Secrets are encrypted at rest with Fernet. The key comes from
SETTINGS_ENCRYPTION_KEY; without it, secrets are refused rather than written
in plaintext - a database dump should never hand over the Stripe key.

Multi-instance note: an override saved on one instance reaches the others when
the `refresh_settings` job runs (every minute), not instantly.
"""

from __future__ import annotations

import base64
import hashlib
import time

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import build_settings, current_settings, is_unset, settings
from app.core.logging import get_logger
from app.db.models import AppSetting

log = get_logger(__name__)

# Keys the admin Settings page may write, grouped for the UI. `secret=True`
# values are encrypted at rest and never rendered back to the browser.
#
# The service keys (Gallabox, Stripe, Uber Direct, Meta, Google Maps) are not
# here: they live in .env only. Zoho stays because Connect Zoho saves its
# refresh token from the page.
SETTING_GROUPS: dict[str, list[tuple[str, str, bool]]] = {
    "Zoho CRM": [
        ("ZOHO_CLIENT_ID", "Client ID", False),
        ("ZOHO_CLIENT_SECRET", "Client Secret", True),
        ("ZOHO_REFRESH_TOKEN", "Refresh Token", True),
        ("ZOHO_DATA_CENTER", "Data Centre (com / in / eu / au / jp / ca)", False),
        ("ZOHO_ORDERS_MODULE", "Orders Module API Name", False),
        ("ZOHO_ORDER_ITEMS_MODULE", "Order Items Module API Name", False),
        ("ZOHO_ORG_ID", "Org ID (recorded by Connect Zoho)", False),
    ],
    # Meta Conversions API (services/capi.py): which ad clicks became leads,
    # orders and purchases. Each business its own ad account.
    "Meta Conversions API": [
        ("META_CAPI_WABA_ID", "WhatsApp Business Account ID (the account the ads message)", False),
        ("META_CAPI_TOKEN", "Access token (a system user token that may send events)", True),
        ("META_CAPI_DATASET_ID", "Dataset ID (leave empty: found from the account)", False),
        ("META_CAPI_TEST_CODE", "Test event code (only while testing; empty when live)", False),
    ],
    # Meta ad spend on the dashboard (services/ad_spend.py), read live.
    "Meta ad spend": [
        ("META_ADS_ACCOUNT_ID", "Ad account ID (the number after act_)", False),
        ("META_ADS_TOKEN", "Access token that may read the account (ads_read)", True),
        ("META_ADS_CAMPAIGN_MATCH",
         "This business's campaigns: words in their names, comma-separated "
         "(e.g. SMO, Sweets; empty = every campaign in the account)", False),
    ],
    "Business rules": [
        ("TAX_PERCENT", "Tax percent applied to the dish subtotal", False),
        ("PAYMENT_LINK_TTL_MINUTES", "Payment link expiry (minutes, min 30)", False),
        ("PAYMENT_REMINDER_MINUTES", "Unpaid reminder after (minutes)", False),
        ("FEEDBACK_DELAY_MINUTES", "Feedback request after delivery (minutes)", False),
        ("UBER_DISPATCH_HOURS_BEFORE",
         "When to book the Uber courier: hours before the delivery slot (e.g. 1, 2, 3)", False),
        ("DELIVERY_MAX_MILES",
         "Maximum delivery distance: miles from the kitchen, straight line "
         "(10 at most - Uber's limit)", False),
        ("OWN_DELIVERY_FEE",
         "Delivery charge: a flat amount per order (0 = free delivery)", False),
        ("FREE_DELIVERY_ABOVE",
         "Free delivery when the dishes come to at least this much (0 = never)", False),
        ("OWN_DELIVERY_MAX_KM",
         "Maximum delivery distance: km from the kitchen, straight line", False),
        # Pre-ordering lead time: how far ahead an order must be placed. A
        # business taking orders for now counts minutes to the door (DST
        # India); one cooking to order counts hours to the first slot (Shero US).
        ("SLOT_MIN_LEAD_HOURS",
         "Pre-ordering lead time: hours from ordering to the earliest delivery slot "
         "(24 = order a day ahead)", False),
        ("INSTANT_LEAD_MINUTES",
         "Pre-ordering lead time: minutes from ordering to the door, cooking and riding "
         "(60 = 1 hour)", False),
        ("PREORDER_CUISINES",
         "Menu tabs cooked to order: an order with one of their dishes needs the "
         "hours of notice above and is not offered Now (tab names, comma-separated, "
         "e.g. Sweets & Snacks)", False),
        # Set delivery times (app/services/slots.py): a cart with one of these
        # tabs' dishes - mixed with others or not - is offered only them.
        ("FIXED_SLOT_CUISINES",
         "Menu tabs delivered at set times only: an order with one of their dishes "
         "is offered only the set delivery times below, never Now (tab names, "
         "comma-separated, e.g. Sweets & Snacks)", False),
        ("FIXED_SLOTS",
         "Set delivery times for those tabs: start-end on the 24-hour clock, "
         "comma-separated, e.g. 11:00-13:00, 17:00-19:00 (empty = they use the "
         "usual delivery slots)", False),
        ("PUBLIC_BASE_URL", "Public API URL", False),
        ("PAY_REDIRECT_BASE_URL", "Pay redirect URL", False),
        ("GALLABOX_LEAD_AGENTS",
         "New leads: Gallabox agents an unassigned chat goes to when a customer writes - "
         "their emails, comma-separated; several share the leads (empty = off)", False),
        ("GALLABOX_HANDOVER_TO",
         "Talk to us: who gets the chat in Gallabox - an agent's email, or a team's name "
         "(empty = it stays Unassigned)", False),
    ],
}

# Saved from their own forms (Bot replies, the Order alerts card), not the
# Settings page's generic fields.
OTHER_EDITABLE: list[tuple[str, str, bool]] = [
    ("BOT_REPLY_MODE", "Who the bot replies to (all / allowlist)", False),
    ("BOT_ALLOWED_NUMBERS", "Whitelisted WhatsApp numbers", False),
    ("BOT_REPLY_TRIGGER", "Reply to any message, or only to trigger keywords", False),
    ("BOT_TRIGGER_KEYWORDS", "Trigger keywords", False),
    ("BOT_WELCOME_MENU", "Welcome menu for a new chat", False),
    ("ASK_CUSTOMER_EMAIL", "Ask new customers for their email (on / off)", False),
    ("TEST_PAYMENTS", "Test payments for the bot's test numbers (on / off)", False),
    ("ORDER_ALERT_NUMBERS", "WhatsApp numbers told about every paid order", False),
    # The Orders page's Book riders automatically switches (SMO India).
    ("SHIPROCKET_AUTO_BOOK", "Book a Shiprocket rider when the food is ready (on / off)", False),
    ("SHADOWFAX_AUTO_BOOK", "Book a Shadowfax rider when the food is ready (on / off)", False),
    # The Settings page's Monthly targets card (services/targets.py).
    ("DASHBOARD_TARGETS", "Monthly targets: orders delivered and revenue", False),
    ("SFT_TARGETS", "SFT monthly targets: enrolments and revenue", False),
    # The Settings page's KPI targets card (services/kpi_rates.py).
    ("KPI_TARGETS", "KPI targets: new customer conversion % and repeat rate %", False),
    # The Dashboard's "Arrange cards" (admin/routes/dashboard.py kpi_order_save).
    ("DASHBOARD_KPI_ORDER", "Dashboard KPI cards order", False),
    # Made by the Settings page's Integration API card (a new random key).
    ("INTEGRATION_API_KEY", "Read-only integration API key", True),
    # Pasted on SFT's Settings page (Shero Training course platform card).
    ("SFT_PLATFORM_WEBHOOK_SECRET", "Shero Training course platform webhook secret", True),
    # SFT's Settings page (Meta ad spend card): SFT's campaigns in SMO US's ad account.
    ("META_ADS_SFT_CAMPAIGN_MATCH",
     "SFT's campaigns: words in their names, comma-separated", False),
    # The Settings page's Shero POS card (SMO India; app/pos/).
    ("POS_SYNC", "Shero POS runs the menu, stores and orders (on / off)", False),
    ("POS_BASE_URL", "Shero POS address ({pos})", False),
    ("POS_API_TOKEN", "Shero POS x-api-token", True),
    ("POS_TEST_ORDERS", "Send test-payment orders to the POS (on / off)", False),
    ("POS_KITCHEN_SYNC", "Kitchens open and close with their Shero POS store (on / off)", False),
    # The Kitchens page's "Use POS kitchens only" switch (SMO India).
    ("POS_KITCHENS_ONLY", "Only the kitchens the Shero POS has sent take orders (on / off)", False),
    # The Settings page's Status webhook card (services/ops_webhooks.py).
    ("OPS_WEBHOOK_URL", "Status webhook address", False),
    ("OPS_WEBHOOK_SECRET", "Status webhook signing secret", True),
]

# Shown only to the business that delivers that way (DELIVERY_PROVIDER).
UBER_ONLY = {"UBER_DISPATCH_HOURS_BEFORE", "DELIVERY_MAX_MILES"}
OWN_DELIVERY_ONLY = {"OWN_DELIVERY_FEE", "FREE_DELIVERY_ABOVE", "OWN_DELIVERY_MAX_KM"}
# Shown only to a business that takes orders for now (INSTANT_ORDERS), and
# only to one that does not: each sees its own pre-ordering lead time.
INSTANT_ONLY = {"INSTANT_LEAD_MINUTES", "PREORDER_CUISINES",
                "FIXED_SLOT_CUISINES", "FIXED_SLOTS"}
SLOTS_ONLY = {"SLOT_MIN_LEAD_HOURS"}


def setting_groups() -> dict[str, list[tuple[str, str, bool]]]:
    """SETTING_GROUPS as the current business's Settings page shows them:
    the Uber fields for Uber delivery, the own-delivery ones for its own staff,
    and the pre-ordering lead time in minutes where orders are taken for now,
    in hours where they are not."""
    hidden = set(OWN_DELIVERY_ONLY if settings.delivery_provider == "uber" else UBER_ONLY)
    if (settings.delivery_provider == "own" and settings.shiprocket_email.strip()
            and settings.shiprocket_password):
        # Shiprocket connected: the customer pays its live rider price, not a flat one.
        hidden.add("OWN_DELIVERY_FEE")
    if not settings.instant_orders:
        hidden |= INSTANT_ONLY
    elif not settings.preorder_cuisines.strip():
        # The hours apply here only to tabs cooked to order: shown once one is named.
        hidden |= SLOTS_ONLY
    return {title: [f for f in fields if f[0] not in hidden]
            for title, fields in SETTING_GROUPS.items()}


EDITABLE_KEYS: dict[str, tuple[str, bool]] = {
    key: (label, secret)
    for fields in [*SETTING_GROUPS.values(), OTHER_EDITABLE]
    for key, label, secret in fields
}

# Changing any of these invalidates a cached OAuth token.
TOKEN_INVALIDATORS = {
    "ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN",
    "ZOHO_DATA_CENTER",
}


# Number settings the page checks before saving: (lowest, highest).
NUMBER_RANGES: dict[str, tuple[float, float]] = {
    # At least half an hour, so the courier has time to reach the kitchen;
    # at most 12, as Uber will not hold a booking much longer.
    "UBER_DISPATCH_HOURS_BEFORE": (0.5, 12),
    # Uber Direct delivers 10 miles from the pickup at most, measured in a
    # straight line, so a kitchen may reach less than that, never more.
    "DELIVERY_MAX_MILES": (1, 10),
    # The business's own riders: as far as it chooses, within reason.
    "OWN_DELIVERY_MAX_KM": (1, 100),
    "OWN_DELIVERY_FEE": (0, 100000),
    "FREE_DELIVERY_ABOVE": (0, 1000000),
    # Long enough to cook and ride; four hours is no longer "now".
    "INSTANT_LEAD_MINUTES": (10, 240),
    # At least an hour to cook; at most a week, as slots are offered for the
    # days after the earliest one.
    "SLOT_MIN_LEAD_HOURS": (1, 168),
}
# Saved into whole-number settings (the order page says "24 hours' notice").
WHOLE_NUMBERS = {"INSTANT_LEAD_MINUTES", "SLOT_MIN_LEAD_HOURS"}


class SettingValueError(ValueError):
    """A value the page refuses (not a number, or out of range)."""


def check_value(key: str, value: str) -> None:
    """Raise SettingValueError when `value` is not allowed for `key`."""
    if key == "FIXED_SLOTS":
        from app.services.slots import parse_windows
        try:
            parse_windows(value)
        except ValueError as exc:
            raise SettingValueError(f"Set delivery times: {exc}") from None
        return
    if key not in NUMBER_RANGES or not (value or "").strip():
        return
    low, high = NUMBER_RANGES[key]
    label = EDITABLE_KEYS[key][0].split(":")[0]
    try:
        number = float(value)
    except ValueError:
        raise SettingValueError(f"{label} must be a number.") from None
    if not low <= number <= high:
        raise SettingValueError(f"{label} must be between {low:g} and {high:g}.")
    if key in WHOLE_NUMBERS and not number.is_integer():
        raise SettingValueError(f"{label} must be a whole number.")


class SecretsUnavailable(RuntimeError):
    """SETTINGS_ENCRYPTION_KEY is missing, so secrets cannot be stored."""


def _fernet() -> Fernet:
    raw = settings.settings_encryption_key
    if is_unset(raw):
        raise SecretsUnavailable(
            "SETTINGS_ENCRYPTION_KEY is not set, so secret settings cannot be "
            "saved. Generate one with: python -c "
            '"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
        )
    # Accept either a proper Fernet key or any passphrase, derived to 32 bytes.
    try:
        return Fernet(raw.encode())
    except (ValueError, TypeError):
        digest = hashlib.sha256(raw.encode()).digest()
        return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value: str) -> str | None:
    """Return the plaintext, or None if it cannot be decrypted.

    A key rotation leaves old rows unreadable; returning None means the
    environment value is used instead of crashing the service.
    """
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, SecretsUnavailable, ValueError):
        return None


# --- reading -----------------------------------------------------------------
async def load_overrides(session: AsyncSession) -> dict[str, str]:
    """Every stored override, decrypted, keyed by setting name."""
    result = await session.execute(select(AppSetting))
    overrides: dict[str, str] = {}

    for row in result.scalars():
        if row.value is None:
            continue
        value = decrypt(row.value) if row.is_secret else row.value
        if value is None:
            log.warning("setting_undecryptable", key=row.key)
            continue
        overrides[row.key] = value
    return overrides


# Rows of app_settings that are a module's own settings, read by that module,
# not overrides of an environment variable (tests/test_settings_noise.py
# checks every module's key is here).
MODULE_SETTINGS = frozenset({"SFT_CONFIG", "NUDGE_RULES", "NUDGE_ZOHO_SETUP",
                             "LOYALTY_PROGRAM", "PARTNER_SPLIT", "POS_CONFIG",
                             "PARTY_CONFIG"})


async def apply_overrides(session: AsyncSession) -> int:
    """Copy stored overrides onto the live settings singleton.

    Mutating the singleton is deliberate: every integration client already
    reads from it, so one write reaches all of them without threading a
    session through the whole call graph.
    """
    overrides = await load_overrides(session)
    applied = 0

    # An override that was applied earlier but is gone now (cleared by
    # another process, say a script's disconnect) falls back to the
    # environment, so the minute-ly refresh really does drop a token.
    applied_keys = _applied.get()
    for key in applied_keys - set(overrides):
        _restore_default(key)
    applied_keys.clear()

    for key, value in overrides.items():
        field = key.lower()
        # A value saved for a key the page no longer edits (the service keys
        # moved to .env only) is ignored, so .env is the one place to look.
        if key in MODULE_SETTINGS:
            continue
        if key not in EDITABLE_KEYS:
            _warn_once("setting_not_editable_ignored", key)
            continue
        if not hasattr(settings, field):
            _warn_once("setting_unknown_key", key)
            continue
        try:
            coerced = _coerce(field, value)
        except (TypeError, ValueError):
            log.warning("setting_bad_value", key=key)
            continue
        object.__setattr__(current_settings(), field, coerced)
        applied_keys.add(key)
        applied += 1

    # Once when it changes, not every minute.
    signature = (tenants.current().key, frozenset(applied_keys))
    if applied and signature not in _logged_applied:
        _logged_applied.add(signature)
        log.info("settings_overrides_applied", count=applied)
    return applied


_warned: set[tuple[str, str]] = set()
_logged_applied: set = set()


def _warn_once(event: str, key: str) -> None:
    """The refresh runs every minute: one warning per key per process."""
    if (event, key) in _warned:
        return
    _warned.add((event, key))
    log.warning(event, key=key)


# Per business: each has its own saved settings, in its own database.
_applied: tenants.PerTenant[set[str]] = tenants.PerTenant(set)   # keys applied here
_refreshed_at: dict[str, float] = {}   # time.monotonic() of the last apply_overrides
REFRESH_SECONDS = 60


async def refresh_if_stale(max_age: float = REFRESH_SECONDS) -> None:
    """Re-apply saved settings if this process last did so over `max_age` ago.

    For serverless hosts (see app.main). Never raises: a database hiccup
    leaves the settings already in memory in place and is logged.
    """
    key = tenants.current().key
    if time.monotonic() - _refreshed_at.get(key, 0.0) < max_age:
        return
    _refreshed_at[key] = time.monotonic()
    from app.db.session import session_scope     # late: session imports settings

    try:
        async with session_scope() as session:
            await apply_overrides(session)
    except Exception as exc:  # noqa: BLE001 - keep serving with what we have
        log.error("settings_refresh_failed", error=str(exc))


def _restore_default(key: str) -> None:
    """Put the environment's value back on the live settings, right away.

    Without this a cleared override lingers in memory until a restart, and
    "Disconnect Zoho" would keep using the forgotten refresh token.
    """
    field = key.lower()
    if not hasattr(settings, field):
        return
    fresh = build_settings(tenants.current())   # re-reads .env and the environment
    object.__setattr__(current_settings(), field, getattr(fresh, field))
    _applied.get().discard(key)


def _coerce(field: str, value: str):
    """Cast a stored string to the type the settings field declares."""
    current = getattr(settings, field)
    if isinstance(current, bool):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(current, int):
        return int(value)
    if isinstance(current, float):
        return float(value)
    return value


# --- writing -----------------------------------------------------------------
async def save(session: AsyncSession, key: str, value: str, *,
               updated_by: str | None = None) -> None:
    """Store one override. Blank clears it, falling back to the environment."""
    if key not in EDITABLE_KEYS:
        raise ValueError(f"{key} is not an editable setting")

    _, is_secret = EDITABLE_KEYS[key]
    value = (value or "").strip()

    result = await session.execute(select(AppSetting).where(AppSetting.key == key))
    row = result.scalar_one_or_none()

    if not value:
        if row is not None:
            await session.delete(row)
            log.info("setting_cleared", key=key, updated_by=updated_by)
        _restore_default(key)
        return

    stored = encrypt(value) if is_secret else value
    if row is None:
        session.add(AppSetting(key=key, value=stored, is_secret=is_secret,
                               updated_by=updated_by))
    else:
        row.value = stored
        row.is_secret = is_secret
        row.updated_by = updated_by

    log.info("setting_saved", key=key, updated_by=updated_by)


async def save_many(session: AsyncSession, values: dict[str, str], *,
                    updated_by: str | None = None,
                    allow_blank: set[str] | None = None) -> list[str]:
    """Save a form's worth of settings. Returns the keys that changed.

    `allow_blank` names keys whose blank value means "clear this", which is
    how disconnecting an integration erases its stored token. Everything else
    keeps the safe default described below.
    """
    clearable = allow_blank or set()
    changed: list[str] = []

    for key, value in values.items():
        check_value(key, value)
    for key, value in values.items():
        if key not in EDITABLE_KEYS:
            continue
        # A blank secret field means "leave it alone", not "clear it" - the
        # form never renders an existing secret back to the browser, so an
        # untouched field arrives empty on every save.
        _, is_secret = EDITABLE_KEYS[key]
        if is_secret and not (value or "").strip() and key not in clearable:
            continue
        # "Clear it" must reach the database even when this process never
        # loaded the override (a script, or a server before startup finished):
        # the in-memory value is blank then, which is not the same thing.
        if key not in clearable and _same(_current_value(key), value):
            continue
        await save(session, key, value, updated_by=updated_by)
        changed.append(key)

    await session.flush()
    await apply_overrides(session)
    _invalidate_tokens(changed)
    return changed


def _current_value(key: str):
    return getattr(settings, key.lower(), "")


def shown(value) -> str:
    """A setting as the page shows it: a whole-number float without its
    ".0" (24, not 24.0)."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _same(current, value: str | None) -> bool:
    """The form sends back what the setting already is (24 for 24.0 too)."""
    return shown(current) == (value or "").strip()


def _invalidate_tokens(changed: list[str]) -> None:
    """Drop cached OAuth tokens for any service whose credentials changed."""
    if not TOKEN_INVALIDATORS.intersection(changed):
        return
    from app.integrations.uber.oauth import invalidate_token as drop_uber
    from app.integrations.zoho.oauth import invalidate_token as drop_zoho

    drop_zoho()
    drop_uber()
    log.info("oauth_tokens_invalidated", reason="credentials changed")


async def stored_keys(session: AsyncSession) -> set[str]:
    """Keys that have a database override, for showing 'set' in the UI."""
    result = await session.execute(select(AppSetting.key))
    return set(result.scalars())
