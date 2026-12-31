"""Typed application settings.

Everything the service needs comes from the environment (see `.env.example`).
Nothing is hardcoded: credentials, base URLs and business rules are all here so
a deployment can be re-pointed (test -> live Stripe, zoho.com -> zoho.in)
without touching code.

There is one settings object per business (app/core/tenants.py): Shero US
reads the plain variables, DST India the DST_ ones. `settings` below is
whichever business is being served, so code reads `settings.x` the same way
for both.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, computed_field
from pydantic_settings import (BaseSettings, DotEnvSettingsSource, EnvSettingsSource,
                               SettingsConfigDict)

Environment = Literal["development", "staging", "production"]
SourceMode = Literal["local", "remote"]
# How a customer browses: a link to the web storefront, or WhatsApp lists.
OrderMode = Literal["web", "chat"]
DistanceMode = Literal["haversine", "google_matrix"]

# Zoho runs region-isolated stacks; the OAuth and API hosts must match the data
# centre the client's org actually lives in, otherwise every call 401s.
ZOHO_HOSTS: dict[str, tuple[str, str]] = {
    "com": ("https://accounts.zoho.com", "https://www.zohoapis.com"),
    "in": ("https://accounts.zoho.in", "https://www.zohoapis.in"),
    "eu": ("https://accounts.zoho.eu", "https://www.zohoapis.eu"),
    "au": ("https://accounts.zoho.com.au", "https://www.zohoapis.com.au"),
    "jp": ("https://accounts.zoho.jp", "https://www.zohoapis.jp"),
    "ca": ("https://accounts.zohocloud.ca", "https://www.zohoapis.ca"),
}


def is_unset(value: str | None) -> bool:
    """True when a setting is blank or is obviously a placeholder.

    python-dotenv keeps everything after `=` as the value, so a line like
    `KEY=    # [REQUIRED] paste it here` silently sets KEY to that comment.
    Without this check the readiness probe would report a completely
    unconfigured deployment as ready.
    """
    text = (value or "").strip()
    if not text:
        return True
    # A comment that leaked in as a value.
    if text.startswith("#"):
        return True
    # Common placeholder spellings left behind in a copied template.
    lowered = text.lower()
    return lowered in {
        "changeme", "change-me", "todo", "tbd", "xxx", "none", "null",
        "your-key-here", "<your-key>", "placeholder",
    }


class Settings(BaseSettings):
    """Shero US's settings, and the shape of every business's (DstSettings)."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    # --- The business (app/core/tenants.py) ----------------------------------
    business_name: str = "Shero US"
    # Money, places and phone numbers in this business's own terms.
    currency: str = "USD"
    currency_symbol: str = "$"
    country_code: str = "US"
    # Put in front of a 10-digit number typed without its country code.
    phone_country_code: str = "1"
    # What the admin pages and customers read distances in. Stored as km.
    distance_unit: Literal["mi", "km"] = "mi"
    postal_code_label: str = "ZIP code"
    postal_code_digits: int = Field(default=5, ge=3, le=10)
    # A new kitchen's timezone until its map pin says otherwise.
    default_timezone: str = "America/New_York"
    # The day reports, dashboards and exports count by: US Eastern (owner,
    # 18 Dec 2026: "SMO US: change the dashboard time zone to EST"), the same
    # days as orders (order_timezone). Meta's ad spend stays on the ad
    # account's own days (Pacific), so a day's spend and leads can differ by
    # the 3 hours at its edges.
    report_timezone: str = "America/New_York"
    # Shero Food Training keeps counting on Meta's day (the ad account's,
    # Pacific): its leads and spend line up with Ads Manager.
    sft_timezone: str = "America/Los_Angeles"
    # How orders and revenue are counted (services/metrics.py): "delivered" =
    # a real paid order that was delivered, on its delivery day (its slot) in
    # order_timezone, as the shero.us website's Order Management counts it;
    # "paid" = on the day it was paid, in report_timezone. Leads always count
    # in report_timezone.
    order_basis: Literal["paid", "delivered"] = "delivered"
    order_timezone: str = "America/New_York"
    # The day revenue counts on: "order" = with the orders, on order_basis;
    # "delivered" = always on the day the order was delivered.
    revenue_basis: Literal["order", "delivered"] = "order"
    # Who takes the payment, and who carries the food.
    payment_provider: Literal["stripe", "razorpay"] = "stripe"
    delivery_provider: Literal["uber", "own"] = "uber"
    # WhatsApp template names are unique across a Gallabox account, so a second
    # business's copy of the same message is named with a prefix ("dst_").
    template_prefix: str = ""
    # Order numbers: SHO-261116-K4T9P. Each business numbers its own orders, so
    # the prefix tells the team (and Razorpay or Stripe) whose order it is.
    order_number_prefix: str = Field(default="SHO", pattern=r"^[A-Z]{2,5}$")

    # --- Application ---------------------------------------------------------
    app_env: Environment = "development"
    log_level: str = "INFO"
    enable_scheduler: bool = True
    public_base_url: str = "http://localhost:8000"
    pay_redirect_base_url: str = "http://localhost:8000"
    # Google Tag Manager on the customer pages (services/gtm.py): one or more
    # container ids, comma-separated; blank = off.
    gtm_id: str = "GTM-MT6FFJZV,GTM-N6T2SV8Q"

    # --- Database ------------------------------------------------------------
    # Any Postgres URL works (postgres://, postgresql://, ?sslmode=require as
    # Neon/Vercel give it); app/db/url.py turns it into the asyncpg form.
    database_url: str = "postgresql+asyncpg://shero:shero@localhost:5432/shero_bot"

    # --- Hosting on Vercel (docs/vercel-hosting.md) ---------------------------
    # Set to "1" by Vercel itself. Serverless: no in-process scheduler (Vercel
    # Cron calls /cron/*), no connection pool kept between requests, files
    # written only under /tmp.
    vercel: str = ""
    # Vercel sends it as "Authorization: Bearer <CRON_SECRET>" on every cron
    # call; /cron/* refuses any other caller, and refuses everyone when unset.
    cron_secret: str = ""
    # Set by Vercel when a Blob store is connected. With it, dish photos are
    # stored in Vercel Blob instead of on disk (services/media.py).
    blob_read_write_token: str = ""
    # Where dish photos are written when Blob is not used. Default data/media;
    # /tmp/shero-media on Vercel.
    media_dir: str = ""

    # --- Gallabox ------------------------------------------------------------
    gallabox_api_key: str = ""
    gallabox_api_secret: str = ""
    gallabox_channel_id: str = ""
    # Only needed to create/inspect message templates, not to send messages.
    gallabox_account_id: str = ""
    gallabox_base_url: str = "https://server.gallabox.com/devapi"
    gallabox_webhook_token: str = ""
    # "Talk to us": who gets the chat in Gallabox - an agent's email or a
    # team's name (integrations/gallabox/client.py handover_to_agent).
    # Empty: nobody; the chat stays in Unassigned, the team bell still rings.
    gallabox_handover_to: str = ""
    # New leads: the agents an unassigned Gallabox chat goes to when a customer
    # writes (emails, comma-separated; several share them out, fewest open
    # chats first). Empty: off (owner, 18 Dec 2026: SMO US to SHF - US).
    gallabox_lead_agents: str = ""
    # The kitchen partner's order alert lists each dish with its PPP (what
    # Shero pays for it) and the PPP total. Off: the dishes only (SMO India,
    # owner, 18 Dec 2026).
    kitchen_alert_ppp: bool = True
    # The business's own WhatsApp number, digits with country code
    # (e.g. 14438011011). Powers the "Open WhatsApp" button after a web
    # order; left empty, the page simply does not show it.
    whatsapp_business_number: str = ""

    # --- Ops API (outlet staff marking orders) -------------------------------
    ops_api_key: str = ""
    # The status webhook (services/ops_webhooks.py): where each order event is
    # posted, and the secret its X-Shero-Signature is made with. Each business
    # its own (DST_ for DST India), set on the Settings page. Empty: nothing sent.
    ops_webhook_url: str = ""
    ops_webhook_secret: str = ""

    # --- Integration API (read-only: catalogue and orders) --------------------
    # Each business its own (DST_INTEGRATION_API_KEY for DST India), made on its
    # admin Settings page. Empty: /api/v1 answers 503 and gives nothing out.
    integration_api_key: str = ""
    # The read-only MCP connector at /mcp (app/connector.py): "name:token"
    # pairs, comma separated, one per person (tokens 24+ characters). Shero
    # US's .env only; empty: /mcp is off.
    mcp_tokens: str = ""
    # The connector's kob_* tools read KOB CRM through its read-only door
    # (KOB backend: /api/connector, claudeConnector.middleware.ts) with this
    # key, the same value as KOB's CLAUDE_CONNECTOR_API_KEY. Shero US's .env
    # only; empty: the kob_* tools answer that KOB is not connected.
    kob_connector_url: str = "https://kob.shero.website"
    kob_connector_key: str = ""
    # The shero.us website's read-only Orders API (Supabase edge function
    # orders-api): website, SMO and party orders as its Order Management
    # counts them (services/website_orders.py). Key shk_... with scope
    # orders:read, issued by Shero tech. Shero US's .env only; empty: no
    # website card, and the connector's website tools say it is not set.
    shero_orders_api_url: str = "https://usnoqrmjmsdtvdrftgyl.supabase.co/functions/v1/orders-api"
    shero_orders_api_key: str = ""

    # --- Browser push for the team's notifications (app/services/push.py) ---
    # The VAPID key pair (base64url, as push.generate_keys() prints them) and
    # who to contact (mailto:...). This server's .env only; empty: push is off.
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = ""

    # --- Meta Conversions API for Click-to-WhatsApp ads (app/services/capi.py) ---
    # Each business its own ad account (DST_ for SMO India), set on its admin
    # Settings page: the WhatsApp Business Account the ads message, and a token
    # that may send events for it. Empty: nothing is recorded or sent. The
    # dataset id is looked up from the account when left empty. A test code
    # (Events Manager > Test events) sends events to that tab only.
    meta_capi_waba_id: str = ""
    meta_capi_token: str = ""
    meta_capi_dataset_id: str = ""
    meta_capi_test_code: str = ""

    # --- Meta ad spend on the dashboard (app/services/ad_spend.py) -----------
    # Each business its own, on its Settings page: the ad account its campaigns
    # run in, a token that may read it (ads_read), and the words that mark its
    # campaigns (comma-separated, any case; empty: all of the account's).
    meta_ads_account_id: str = ""
    meta_ads_token: str = ""
    meta_ads_campaign_match: str = ""
    # Monthly targets for the Dashboard's Target vs achievement card, saved
    # from the Settings page's Monthly targets card (services/targets.py):
    # JSON {"2026-12": {"orders": 100, "revenue": "5000"}}.
    dashboard_targets: str = ""
    # The same for Shero Food Training: enrolments and revenue (SFT Settings).
    sft_targets: str = ""
    # Standing targets for new customer conversion % and repeat rate %, per
    # dashboard (services/kpi_rates.py, Settings page's KPI targets card):
    # JSON {"smo": {"conversion": "5", "repeat": "30"}}. Blank: the review's.
    kpi_targets: str = ""
    # The Dashboard's KPI cards in the team's order (card keys, comma-separated),
    # arranged on the Dashboard by an admin (services/performance.kpi_order).
    dashboard_kpi_order: str = ""
    # Shero Food Training's own campaigns in SMO US's ad account (set on SFT's
    # Settings page). Empty: SFT shows no spend, as every campaign in the
    # account would otherwise count as SFT's.
    meta_ads_sft_campaign_match: str = ""

    # --- Shero Training course platform (Shero Food Training, Shero US) -------
    # The secret its payment webhook checks (x-webhook-secret), from Shero.
    # Pasted on SFT's Settings page; empty: no course accounts are made.
    sft_platform_webhook_secret: str = ""

    # --- Admin dashboard -----------------------------------------------------
    admin_session_secret: str = ""
    admin_session_hours: int = 12
    # Sign in on another app instead (app/admin/shared_login.py). S&S India
    # sets SNS_SHARED_LOGIN_URL=/dst/admin/login: Party Orders India's login,
    # which owns the accounts, and SNS_SHARED_LOGIN_SECRET to the same value
    # as that app's SHARED_LOGIN_SECRET. Both set: its pages take that sign-in
    # and no other. Unset (Shero US, SMO India): its own logins, as before.
    shared_login_url: str = ""
    shared_login_secret: str = ""
    # Fernet key encrypting secrets saved through the Settings page.
    settings_encryption_key: str = ""
    # Bootstrap login, used once to create the first admin user.
    admin_bootstrap_email: str = ""
    admin_bootstrap_password: str = ""

    # --- Meta ----------------------------------------------------------------
    meta_graph_version: str = "v21.0"
    meta_catalog_id: str = ""
    meta_system_user_token: str = ""
    # The WhatsApp Business Account id, for scripts/submit_templates.py --via-meta.
    meta_waba_id: str = ""
    meta_catalog_cache_ttl_seconds: int = 900

    # --- Zoho ----------------------------------------------------------------
    zoho_client_id: str = ""
    zoho_client_secret: str = ""
    zoho_refresh_token: str = ""
    zoho_data_center: str = "com"
    zoho_orders_module: str = "Orders"
    # The Orders module's display field, which holds the order number: "Name"
    # unless the module was created by hand with another (setup script warns).
    zoho_orders_name_field: str = "Name"
    # The bot's line-items module (one record per dish on a paid order).
    zoho_order_items_module: str = "Order_Items"
    # Which Zoho org the bot is connected to, recorded by Connect Zoho. Record
    # ids belong to one org; connecting another drops the saved links.
    zoho_org_id: str = ""
    # Zoho is this business's CRM, so the readiness check wants its keys.
    # DST India's CRM is its own; Zoho there is optional.
    zoho_required: bool = True
    # Only a dish with a price above zero can be ordered. Off for Shero US,
    # which has always sold every dish switched on; on for DST India, whose
    # menu comes from the ERP, where a dish can have no Mrp.
    price_required: bool = False

    # --- Uber Direct ---------------------------------------------------------
    uber_customer_id: str = ""
    uber_client_id: str = ""
    uber_client_secret: str = ""
    uber_scope: str = "eats.deliveries"
    uber_auth_url: str = "https://auth.uber.com/oauth/v2/token"
    uber_api_base_url: str = "https://api.uber.com"
    # Book the courier this long before the delivery slot starts, so they
    # can collect from the kitchen and arrive inside the slot.
    uber_dispatch_hours_before: float = Field(default=2.0, gt=0)

    # --- Stripe --------------------------------------------------------------
    stripe_secret_key: str = ""
    stripe_publishable_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_currency: str = "usd"
    payment_link_ttl_minutes: int = 30
    payment_reminder_minutes: int = 15

    # --- Razorpay (payment_provider=razorpay) ---------------------------------
    # Dashboard -> Account & Settings -> API Keys. rzp_test_... then rzp_live_...
    # Left blank, checkout is mocked like Stripe's: a test page, no charge.
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    # Dashboard -> Webhooks: the secret set on our endpoint (event payment_link.paid).
    razorpay_webhook_secret: str = ""
    razorpay_base_url: str = "https://api.razorpay.com/v1"

    # --- Own delivery staff (delivery_provider=own) ---------------------------
    # The business's own riders carry the food, so the charge is its own: a
    # flat fee, free from a dish total upwards (0 = never free), within a
    # straight-line distance of the kitchen.
    own_delivery_fee: float = Field(default=0.0, ge=0)
    free_delivery_above: float = Field(default=0.0, ge=0)
    own_delivery_max_km: float = Field(default=10.0, gt=0, le=100)

    # --- Shiprocket (riders for own delivery, booked from "Mark ready") ---------
    # An API user from Shiprocket > Settings > API Users (its email and the
    # password set there). Empty: no Mark ready button, the own riders deliver.
    # DST_SHIPROCKET_EMAIL / DST_SHIPROCKET_PASSWORD (services/shiprocket_booking.py).
    shiprocket_email: str = ""
    shiprocket_password: str = ""
    shiprocket_base_url: str = "https://apiv2.shiprocket.in/v1/external"
    # The parcel Shiprocket is told about: one food order, in kg.
    shiprocket_weight_kg: float = Field(default=1.0, gt=0, le=20)
    # Book a Shiprocket rider by itself when the food is ready (the kitchen's POS
    # Food ready, the Ops API, a plain Mark ready). Off (owner, 19 Dec 2026: "a
    # button to switch on and off ... book manually"): Food ready only records it
    # and tells the customer; the team books with its button, or books outside.
    shiprocket_auto_book: bool = True

    # --- Shadowfax (a second rider partner beside Shiprocket, SMO India only) ---
    # The API token from the Shadowfax 360 portal (shadowfax360.in > Integrations >
    # Authentication tokens). Empty: no "Mark ready: Shadowfax" button.
    # DST_SHADOWFAX_TOKEN (services/shadowfax_booking.py). The base URL is the
    # STAGING one until production is set on purpose: staging books no real pickup.
    shadowfax_token: str = ""
    shadowfax_base_url: str = "https://dale.staging.shadowfax.in/api"
    # The "Token Number" entered on the portal's webhook form: every status push
    # must carry it (api/routes/webhooks_shadowfax.py). Empty: pushes are refused.
    shadowfax_webhook_token: str = ""
    # marketplace: picked up from the kitchen's own address (no Shadowfax warehouse).
    shadowfax_order_type: Literal["marketplace", "hyperlocal"] = "marketplace"
    # As shiprocket_auto_book, for Shadowfax.
    shadowfax_auto_book: bool = True

    # --- DST India's own CRM (its Lead Pipeline & Tracker) ---------------------
    # The CRM's ordering-bot endpoint (services/dst_crm.py): its address, e.g.
    # https://dst.shero.website, and the shared key (ORDERING_BOT_TOKEN on the
    # CRM's server). Empty: nothing is sent. DST_CRM_API_URL / _TOKEN.
    crm_api_url: str = ""
    crm_api_token: str = ""

    # --- Optional customer messages ------------------------------------
    # Both are in the original spec but switched off at the client's
    # request. The templates stay approved on the WABA either way, so
    # turning one back on is this flag and nothing else - no resubmission.
    # Off means the *message* is skipped, not the step: an unpaid order
    # still expires, and an order still moves through the kitchen stages.
    send_payment_reminder: bool = False
    # The customer's WhatsApp at Food Ready, Food Dispatched and Order
    # Delivered (with the invoice): on, at the client's request
    # (services/order_updates.py). False skips the messages, not the stages.
    send_delivery_updates: bool = True
    # "Your order is being prepared", right after the payment confirmation.
    # DST India's (on by default there); Shero US's kitchens cook a day ahead.
    send_preparing_message: bool = False

    # --- Who the bot answers ---------------------------------------------
    # Set ONLY on the admin Bot replies page (stored in the database), never
    # from .env: the alias below is a name no environment uses, so a stray
    # BOT_ALLOWED_NUMBERS line cannot restrict the bot. Nothing saved means
    # the bot replies to everyone. See services/allowlist.py.
    bot_reply_mode: str = Field(default="", validation_alias="ADMIN_PAGE_ONLY_BOT_REPLY_MODE")
    # Whitelisted WhatsApp numbers, "number|name,...".
    bot_allowed_numbers: str = Field(default="",
                                     validation_alias="ADMIN_PAGE_ONLY_BOT_ALLOWED_NUMBERS")
    # Reply to any message ("any", the default) or only start on a trigger
    # keyword ("keywords"), and the keywords as JSON. Admin page only, like
    # the two above. See services/reply_triggers.py.
    bot_reply_trigger: str = Field(default="", validation_alias="ADMIN_PAGE_ONLY_BOT_REPLY_TRIGGER")
    bot_trigger_keywords: str = Field(default="",
                                      validation_alias="ADMIN_PAGE_ONLY_BOT_TRIGGER_KEYWORDS")
    # The welcome menu sent to a new chat in keyword mode (on/off, text and
    # buttons) as JSON. Admin page only. See services/welcome_menu.py.
    bot_welcome_menu: str = Field(default="", validation_alias="ADMIN_PAGE_ONLY_BOT_WELCOME_MENU")
    # Ask a new customer for their email after their name: "on" (also when
    # nothing is saved), "optional" (asked, with a Skip button) or "off".
    # Bot replies page only, like the above.
    # See services/conversation/handlers/onboarding.py.
    ask_customer_email: str = Field(default="",
                                    validation_alias="ADMIN_PAGE_ONLY_ASK_CUSTOMER_EMAIL")
    # Test payments: "on" lets the bot's test numbers (Bot replies list) skip
    # the payment gateway - Pay Now opens the test page that marks the order
    # paid, nobody is charged. Everyone else still pays. Settings page only.
    test_payments: str = Field(default="", validation_alias="ADMIN_PAGE_ONLY_TEST_PAYMENTS")

    # --- Shero POS (SMO India only; app/pos/) ----------------------------
    # "on": the POS runs the menu, stock, prices, stores and hours, and paid
    # orders go to it (app/pos/live.py, outbound.py). Anything else: our own
    # database only, as before. Settings page only.
    pos_sync: str = Field(default="", validation_alias="ADMIN_PAGE_ONLY_POS_SYNC")
    # The POS's base URL ({pos}) and the x-api-token it gave us, for the calls
    # we make to it. .env or the Settings page.
    pos_base_url: str = ""
    pos_api_token: str = ""
    # "on": orders paid with a test payment are sent to the POS too, marked TEST.
    pos_test_orders: str = Field(default="", validation_alias="ADMIN_PAGE_ONLY_POS_TEST_ORDERS")
    # "on": a store opened or closed on the POS switches its kitchen on or off
    # here too, as the Kitchens page's switch does (app/pos/live.follow_store).
    # Works with POS mode off: our menu and prices stay ours. Settings page only.
    pos_kitchen_sync: str = Field(default="",
                                  validation_alias="ADMIN_PAGE_ONLY_POS_KITCHEN_SYNC")
    # "on": customers are matched only to the kitchens the Shero POS has sent
    # (and not closed), and the Kitchens page lists only those. Kitchens page only.
    pos_kitchens_only: str = Field(default="",
                                   validation_alias="ADMIN_PAGE_ONLY_POS_KITCHENS_ONLY")

    # --- Team alerts -----------------------------------------------------
    # WhatsApp numbers told about every paid order, "number|name,...". Set on
    # the admin Settings page (Order alerts) only. See services/order_alerts.py.
    order_alert_numbers: str = Field(default="",
                                     validation_alias="ADMIN_PAGE_ONLY_ORDER_ALERT_NUMBERS")

    # --- Geo -----------------------------------------------------------------
    google_maps_api_key: str = ""
    # A second key for the map drawn in the customer's browser. Anything a
    # page loads is public, so this one should be restricted in Google Cloud
    # to HTTP referrers (your domain) and the Maps JavaScript API only. The
    # server key above stays private. Empty: the page draws an OpenStreetMap
    # map instead, while addresses still come from Google via the server.
    google_maps_browser_key: str = ""
    distance_mode: DistanceMode = "haversine"
    geocoder_country: str = "US"

    # --- Client backend adapters ---------------------------------------------
    order_mode: OrderMode = "web"
    # Once the customer's details are in (and when a returning customer
    # starts again): Shero US greets them with Order Now (its website) and
    # Continue on WhatsApp; DST India goes straight to the menu, which is
    # what Continue on WhatsApp opens (onboarding.show_main_menu).
    straight_to_menu: bool = False
    # Shero US: "Veg or Non-veg?" before the menu (handlers/menu.show_cuisines).
    # Veg opens the menu as usual; Non-veg is sent to NONVEG_ORDER_URL, the
    # website's own page for it. Off for DST India.
    ask_veg_first: bool = True
    nonveg_order_url: str = "https://www.shero.us/pickup"
    outlet_source: SourceMode = "local"
    slot_source: SourceMode = "local"
    client_backend_base_url: str = ""
    client_backend_api_key: str = ""

    # --- Business rules ------------------------------------------------------
    # There is no stand-in delivery fee: a customer pays Uber's own quote, or
    # does not order (services/pricing.py).
    tax_percent: float = Field(default=0.0, ge=0, le=100)
    default_delivery_radius_km: float = Field(default=10.0, gt=0)
    # The furthest any kitchen delivers, in straight-line miles, whatever its
    # own radius says: Uber Direct's limit on this account (it refused an
    # address 23.71 miles out with "Max Radius: 10.00 miles"). It can be set
    # lower, never higher than 10, and never switched off.
    delivery_max_miles: float = Field(default=10.0, gt=0, le=10)
    slot_hold_minutes: int = 30
    # The earliest delivery slot offered starts this long after ordering:
    # home-style food is cooked to order, so the kitchen needs the day.
    slot_min_lead_hours: float = Field(default=24.0, ge=0)
    # Orders for now, as on any food delivery app: the delivery window under
    # way when the food would arrive is offered as "Now", along with every
    # later window, and the lead time is instant_lead_minutes (cooking and
    # riding) instead of SLOT_MIN_LEAD_HOURS. DST India's own riders; Shero
    # US books Uber ahead, so it stays on its day's notice.
    instant_orders: bool = False
    instant_lead_minutes: int = Field(default=45, ge=10, le=240)
    # Menu tabs cooked to order even where orders are taken for now (names or
    # slugs, comma-separated, e.g. "Sweets & Snacks"): a cart holding one of
    # their dishes follows SLOT_MIN_LEAD_HOURS and is not offered "Now".
    preorder_cuisines: str = ""
    # Menu tabs delivered at set times only (names or slugs, comma-separated):
    # a cart holding one of their dishes is offered only the FIXED_SLOTS
    # windows, e.g. "11:00-13:00, 17:00-19:00" (kitchen local time). With
    # FIXED_SLOTS empty nothing changes for any cart (app/services/slots.py).
    fixed_slot_cuisines: str = "sweets-snacks"
    fixed_slots: str = ""
    # The kitchen's new-order alert goes out at this hour (kitchen local
    # time) on the delivery day - never later than the Uber booking.
    kitchen_alert_hour: float = Field(default=7.0, ge=0, lt=24)
    feedback_delay_minutes: int = 30

    # --- Derived -------------------------------------------------------------
    @computed_field  # type: ignore[prop-decorator]
    @property
    def zoho_accounts_url(self) -> str:
        return ZOHO_HOSTS.get(self.zoho_data_center, ZOHO_HOSTS["com"])[0]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def zoho_api_url(self) -> str:
        return ZOHO_HOSTS.get(self.zoho_data_center, ZOHO_HOSTS["com"])[1]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def asks_customer_email(self) -> bool:
        """Whether the bot asks new customers for their email (Bot replies page)."""
        return self.ask_customer_email.strip().lower() != "off"

    @property
    def email_skippable(self) -> bool:
        """Asked with a Skip button (Bot replies page: "optional")."""
        return self.ask_customer_email.strip().lower() == "optional"

    @property
    def email_required(self) -> bool:
        """Asked, and no menu until a valid email is given."""
        return self.asks_customer_email and not self.email_skippable

    @property
    def test_payments_on(self) -> bool:
        """The bot's test numbers skip the payment gateway (Settings page)."""
        return self.test_payments.strip().lower() == "on"

    @property
    def pos_sync_on(self) -> bool:
        """The Shero POS runs SMO India's menu, stores and orders (Settings page)."""
        return self.pos_sync.strip().lower() == "on"

    @property
    def pos_test_orders_on(self) -> bool:
        return self.pos_test_orders.strip().lower() == "on"

    @property
    def pos_kitchen_sync_on(self) -> bool:
        """Kitchens open and close with their POS store (Settings page)."""
        return self.pos_kitchen_sync.strip().lower() == "on"

    @property
    def pos_kitchens_only_on(self) -> bool:
        """Only the kitchens the Shero POS has sent take orders (Kitchens page)."""
        return self.pos_kitchens_only.strip().lower() == "on"

    @property
    def meta_graph_url(self) -> str:
        return f"https://graph.facebook.com/{self.meta_graph_version}"

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def is_serverless(self) -> bool:
        """Running as a Vercel Function rather than a long-lived server."""
        return self.vercel.strip() == "1"

    def missing_credentials(self) -> list[str]:
        """Names of credentials that are still blank or obviously unfilled.

        Used by the /health/readiness probe and by `scripts/check_config.py` so
        a half-configured deployment fails loudly instead of at 3am on a live
        customer's payment.
        """
        required = {
            "GALLABOX_API_KEY": self.gallabox_api_key,
            "GALLABOX_API_SECRET": self.gallabox_api_secret,
            "GALLABOX_CHANNEL_ID": self.gallabox_channel_id,
            "GALLABOX_WEBHOOK_TOKEN": self.gallabox_webhook_token,
            # META_CATALOG_ID / META_SYSTEM_USER_TOKEN are optional: the menu
            # is served from this database, not the Meta catalogue.
            "OPS_API_KEY": self.ops_api_key,
            "ADMIN_SESSION_SECRET": self.admin_session_secret,
            "SETTINGS_ENCRYPTION_KEY": self.settings_encryption_key,
        }
        # Each business needs the keys of the services it actually uses.
        if self.zoho_required:
            required |= {"ZOHO_CLIENT_ID": self.zoho_client_id,
                         "ZOHO_CLIENT_SECRET": self.zoho_client_secret,
                         "ZOHO_REFRESH_TOKEN": self.zoho_refresh_token}
        if self.delivery_provider == "uber":
            required |= {"UBER_CUSTOMER_ID": self.uber_customer_id,
                         "UBER_CLIENT_ID": self.uber_client_id,
                         "UBER_CLIENT_SECRET": self.uber_client_secret}
        if self.payment_provider == "stripe":
            required |= {"STRIPE_SECRET_KEY": self.stripe_secret_key,
                         "STRIPE_WEBHOOK_SECRET": self.stripe_webhook_secret}
        else:
            required |= {"RAZORPAY_KEY_ID": self.razorpay_key_id,
                         "RAZORPAY_KEY_SECRET": self.razorpay_key_secret,
                         "RAZORPAY_WEBHOOK_SECRET": self.razorpay_webhook_secret}
        return sorted(name for name, value in required.items() if is_unset(value))


class _OwnDotEnv(DotEnvSettingsSource):
    """The .env file, prefixed variables only.

    pydantic-settings also hands over any .env line it did not match to a
    field, by its bare name - so GALLABOX_CHANNEL_ID (Shero US's number) would
    become DST India's channel. Only the matched, DST_-prefixed values are
    kept here."""

    def __call__(self):
        return EnvSettingsSource.__call__(self)


# Set only on a business's own admin pages: <PREFIX>ADMIN_PAGE_ONLY_<NAME> in
# .env, so a plain BOT_REPLY_MODE line never reaches them. Name -> default.
ADMIN_PAGE_ONLY: dict[str, str] = {
    # The bot answers nobody on an Indian number until it is switched on from
    # its Bot replies page: the number already runs a Gallabox bot flow, and
    # two bots answering one customer is worse than one.
    "bot_reply_mode": "allowlist", "bot_allowed_numbers": "", "bot_reply_trigger": "",
    "bot_trigger_keywords": "", "bot_welcome_menu": "", "ask_customer_email": "",
    "test_payments": "", "order_alert_numbers": "",
    "pos_sync": "", "pos_test_orders": "", "pos_kitchen_sync": "", "pos_kitchens_only": "",
}


class IndiaSettings(Settings):
    """An Indian business's settings (SMO India, S&S India): its own prefixed
    variables in .env, India's defaults below, and - for what the businesses
    share - Shero US's values.

    Its own (never taken from Shero US): the database, the WhatsApp channel and
    number, payments, delivery, Zoho, templates, money and address terms,
    business rules and everything set on its admin pages. Shared unless its own
    variable says otherwise: SHARED_FIELDS - the Gallabox account, admin
    sign-in, hosting and Google Maps.
    """

    business_name: str = "DST India"
    currency: str = "INR"
    currency_symbol: str = "₹"
    country_code: str = "IN"
    geocoder_country: str = "IN"
    phone_country_code: str = "91"
    distance_unit: Literal["mi", "km"] = "km"
    postal_code_label: str = "PIN code"
    postal_code_digits: int = Field(default=6, ge=3, le=10)
    default_timezone: str = "Asia/Kolkata"
    report_timezone: str = "Asia/Kolkata"
    # SMO India keeps counting orders on the day paid; its revenue is earned
    # on delivery (owner, 31 Dec 2026: "revenue supposed to show based on the
    # delivered date").
    order_basis: Literal["paid", "delivered"] = "paid"
    order_timezone: str = "Asia/Kolkata"
    revenue_basis: Literal["order", "delivered"] = "delivered"
    # Kitchen partners see the dishes, not the PPP (owner, 18 Dec 2026).
    kitchen_alert_ppp: bool = False
    payment_provider: Literal["stripe", "razorpay"] = "razorpay"
    delivery_provider: Literal["uber", "own"] = "own"
    template_prefix: str = "dst_"
    order_number_prefix: str = Field(default="DST", pattern=r"^[A-Z]{2,5}$")
    stripe_currency: str = "inr"
    zoho_data_center: str = "in"
    zoho_required: bool = False
    price_required: bool = True
    straight_to_menu: bool = True
    ask_veg_first: bool = False
    # Customers order for now (delivered in about instant_lead_minutes) or a
    # later time, like any food delivery app; not a day ahead as in the US.
    instant_orders: bool = True
    # "Your order is being prepared" right after paying.
    send_preparing_message: bool = True
    # GST on restaurant food; confirm with the client.
    tax_percent: float = Field(default=5.0, ge=0, le=100)
    # An opt-in business (tenants.Tenant.opt_in) runs only with this on, or
    # its own database URL set.
    enabled: bool = False

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        return (init_settings, env_settings, _OwnDotEnv(settings_cls), file_secret_settings)


class GuestUsSettings(Settings):
    """A US business on Shero US's WhatsApp number (S&S USA): Shero US's
    defaults - USD, Stripe, Uber, a day ahead - read from its own prefixed
    variables only, taking Shero US's shared values (SHARED_FIELDS) and its
    number, Stripe and Uber accounts (HOST_FIELDS, US_HOST_FIELDS) unless set
    for itself. No Zoho of its own until its Settings page connects one."""

    zoho_required: bool = False
    enabled: bool = False
    # Its tab on SMO US's dashboard (owner, 29 Dec 2026: "don't add the tab for
    # now"). Off: its dashboard is still at /ssus/admin/, and its tab shows on
    # its own pages only. <PREFIX>SHOW_TAB=true puts it beside SMO US.
    show_tab: bool = False

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        return (init_settings, env_settings, _OwnDotEnv(settings_cls), file_secret_settings)


def business_settings(base: type[Settings], name: str, prefix: str,
                      **defaults) -> type[Settings]:
    """`base` for one business: its .env prefix ("DST_"), its own
    ADMIN_PAGE_ONLY fields under that prefix, and any defaults of its own."""
    namespace: dict = {
        "__module__": __name__,
        "__doc__": f"{name}: every {prefix} variable in .env, on {base.__name__}.",
        "model_config": SettingsConfigDict(env_prefix=prefix, env_file=".env",
                                           env_file_encoding="utf-8", extra="ignore",
                                           case_sensitive=False),
        "__annotations__": {field: str for field in ADMIN_PAGE_ONLY},
    }
    for field, default in ADMIN_PAGE_ONLY.items():
        namespace[field] = Field(default=default,
                                 validation_alias=f"{prefix}ADMIN_PAGE_ONLY_{field.upper()}")
    for field, default in defaults.items():
        namespace["__annotations__"][field] = base.model_fields[field].annotation
        namespace[field] = default
    return type(name, (base,), namespace)


def india_settings(name: str, prefix: str, **defaults) -> type[IndiaSettings]:
    """IndiaSettings for one business (business_settings on IndiaSettings)."""
    return business_settings(IndiaSettings, name, prefix, **defaults)


DstSettings = india_settings("DstSettings", "DST_")
# Sweet & Snacks India: SMO India's flow with its own menu, kitchens, orders
# and customers, on SMO India's WhatsApp number (tenants.SNS). It sends SMO
# India's approved templates (dst_...) until SNS_TEMPLATE_PREFIX=sns_ names
# its own, once Meta has approved them on that number.
# Owner, 28 Dec 2026: sweets are made to order, so like Shero US it delivers a
# day ahead - no "Now", the earliest slot SLOT_MIN_LEAD_HOURS (24) after
# ordering, and the date picker starts there (SNS_INSTANT_ORDERS=true undoes it).
SnsSettings = india_settings("SnsSettings", "SNS_", business_name="Shero Sweet & Snacks",
                             order_number_prefix="SNS", instant_orders=False)
# Sweet & Snacks USA (tenants.SSUS, owner 29 Dec 2026): SMO US's flow with its
# own menu, kitchens, orders and customers, on SMO US's WhatsApp number. Two of
# SMO US's steps lead to the shero.us website, which does not sell sweets and
# snacks: "Veg or Non-veg?" (Non-veg goes to the website) and the Order Now
# website button after sign-up. S&S USA goes straight to its own menu instead
# (SSUS_ASK_VEG_FIRST / SSUS_STRAIGHT_TO_MENU change either).
SsusSettings = business_settings(GuestUsSettings, "SsusSettings", "SSUS_",
                                 business_name="Shero Sweet & Snacks",
                                 order_number_prefix="SSU", ask_veg_first=False,
                                 straight_to_menu=True)


# What a second business takes from Shero US unless its own DST_ variable is
# set: one Gallabox account, one admin sign-in, one server.
SHARED_FIELDS: tuple[str, ...] = (
    "app_env", "log_level", "enable_scheduler", "vercel", "cron_secret",
    "blob_read_write_token", "media_dir",
    "gallabox_api_key", "gallabox_api_secret", "gallabox_account_id",
    "gallabox_base_url", "gallabox_webhook_token",
    "ops_api_key", "admin_session_secret", "admin_session_hours",
    "settings_encryption_key", "admin_bootstrap_email", "admin_bootstrap_password",
    "meta_graph_version", "google_maps_api_key", "google_maps_browser_key",
    "distance_mode", "order_mode", "outlet_source", "slot_source",
    "payment_link_ttl_minutes", "payment_reminder_minutes",
    "send_payment_reminder", "send_delivery_updates",
    "slot_hold_minutes", "slot_min_lead_hours", "kitchen_alert_hour",
    "feedback_delay_minutes",
)

# What a business on another's WhatsApp number takes from that business
# unless set for itself: the channel, and the payment and rider accounts.
HOST_FIELDS: tuple[str, ...] = (
    "gallabox_channel_id", "whatsapp_business_number",
    "razorpay_key_id", "razorpay_key_secret", "razorpay_webhook_secret", "razorpay_base_url",
    "shiprocket_email", "shiprocket_password", "shiprocket_base_url",
    "shadowfax_token", "shadowfax_base_url", "shadowfax_webhook_token", "shadowfax_order_type",
)

# ...and on Shero US's number, its Stripe and Uber accounts too (S&S USA).
US_HOST_FIELDS: tuple[str, ...] = (
    "stripe_secret_key", "stripe_publishable_key", "stripe_webhook_secret",
    "uber_customer_id", "uber_client_id", "uber_client_secret",
)

SETTINGS_CLASSES: dict[str, type[Settings]] = {"us": Settings, "dst": DstSettings,
                                                 "sns": SnsSettings, "ssus": SsusSettings}


def tenant_database_url(shared_url: str, key: str) -> str:
    """A second business's database when none is given: for SQLite, a file
    beside Shero's (data/shero.db -> data/shero_dst.db). Any other database
    has to be created, so there is no guess: DST_DATABASE_URL must be set."""
    url = (shared_url or "").strip()
    if not url.startswith("sqlite") or ":memory:" in url:
        return ""
    base, _, query = url.partition("?")
    stem, dot, ext = base.rpartition(".")
    if not dot or "/" in ext:
        return f"{base}_{key}" + (f"?{query}" if query else "")
    return f"{stem}_{key}.{ext}" + (f"?{query}" if query else "")


def under_prefix(url: str, prefix: str) -> str:
    """`url` moved under `prefix` on the same site:
    https://x.com/pay + /dst -> https://x.com/dst/pay."""
    url = (url or "").rstrip("/")
    scheme, sep, rest = url.partition("://")
    if not sep:
        return f"{prefix}{url}"
    host, slash, path = rest.partition("/")
    return f"{scheme}://{host}{prefix}" + (f"/{path}" if slash else "")


def build_settings(tenant) -> Settings:
    """A fresh settings object for `tenant`, read from the environment."""
    own = SETTINGS_CLASSES.get(tenant.key, Settings)()
    if tenant.is_default:
        return own
    shared = Settings()
    for name in SHARED_FIELDS:
        if name not in own.model_fields_set:
            setattr(own, name, getattr(shared, name))
    # Its pages and links live under its own prefix on the same site.
    for name in ("public_base_url", "pay_redirect_base_url"):
        if name not in own.model_fields_set:
            setattr(own, name, under_prefix(getattr(shared, name), tenant.url_prefix))
    # An opt-in business (tenants.Tenant.opt_in) is on with <PREFIX>ENABLED or
    # its own database URL. Decided here, from .env alone: the automatic file
    # below is assigned like any setting and must not count as "set".
    if tenant.opt_in and own.database_url.strip() and "database_url" in own.model_fields_set:
        own.enabled = True
    # Unset or a blank line (DST_DATABASE_URL= as .env.example has it): the
    # automatic file beside Shero US's SQLite database.
    if "database_url" not in own.model_fields_set or not own.database_url.strip():
        own.database_url = tenant_database_url(shared.database_url, tenant.key)
    # A business on another's WhatsApp number (S&S India on SMO India's) uses
    # that business's channel and accounts unless its own variables name them.
    if tenant.channel_of:
        from app.core import tenants

        host_tenant = tenants.by_key(tenant.channel_of)
        host = settings_for(host_tenant)
        for name in HOST_FIELDS + (US_HOST_FIELDS if host_tenant.is_default else ()):
            if name not in own.model_fields_set:
                setattr(own, name, getattr(host, name))
    return own


_instances: dict[str, Settings] = {}


def settings_for(tenant) -> Settings:
    """The live settings of `tenant` (admin-page overrides applied on top)."""
    instance = _instances.get(tenant.key)
    if instance is None:
        instance = _instances[tenant.key] = build_settings(tenant)
    return instance


def current_settings() -> Settings:
    """The live settings of the business being served right now."""
    from app.core import tenants

    return settings_for(tenants.current())


def get_settings() -> Settings:
    return current_settings()


class _CurrentSettings:
    """`settings`, as every module imports it: whichever business is being
    served (app/core/tenants.py). Reading, setting and monkeypatching an
    attribute all go to that business's own Settings object."""

    __slots__ = ()

    def __getattr__(self, name: str):
        return getattr(current_settings(), name)

    def __setattr__(self, name: str, value) -> None:
        setattr(current_settings(), name, value)

    def __delattr__(self, name: str) -> None:
        delattr(current_settings(), name)

    def __repr__(self) -> str:
        return f"<settings of {current_settings().business_name}>"


settings = _CurrentSettings()
