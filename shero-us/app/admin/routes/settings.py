"""Settings: connect Zoho, WhatsApp, Stripe or Razorpay, Uber and Meta from the browser.

Values saved here override the environment, so credentials can be rotated
without a redeploy. Secrets are encrypted at rest and never rendered back to
the page - a blank secret field means "leave it as it is".

Each integration has a Test button that makes one real, read-only call, so a
wrong key is found here rather than mid-order.
"""

from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import same_secret
from app.admin.deps import redirect, render, require_admin
from app.admin.routes import targets as target_routes
from app.core import tenants
from app.core.config import is_unset, settings
from app.integrations import payment_gateway
from app.integrations.razorpay_gw import checkout as razorpay_checkout
from app.core.exceptions import IntegrationError
from app.core.logging import get_logger
from app.db.models import AdminUser
from app.db.session import get_session
from app.integrations.zoho import oauth as zoho_oauth
from app.services import (allowlist, connection_tests, dispatch, dst_crm, order_alerts,
                          zoho_connect)
from app.services.settings_store import (
    EDITABLE_KEYS,
    setting_groups,
    SecretsUnavailable,
    SettingValueError,
    save_many,
    shown,
    stored_keys,
)

log = get_logger(__name__)
router = APIRouter(prefix="/settings", tags=["admin"])


@router.get("", name="admin_settings")
async def settings_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    return await _settings_page(request, session, current_user)


async def _settings_page(request: Request, session: AsyncSession, current_user: AdminUser,
                         **extra):
    overridden = await stored_keys(session)

    groups = []
    for title, fields in setting_groups().items():
        rendered = []
        for key, label, is_secret in fields:
            current = getattr(settings, key.lower(), "")
            rendered.append({
                "key": key,
                "label": label,
                "is_secret": is_secret,
                # Secrets are never sent to the browser - only whether one is set.
                "value": "" if is_secret else shown(current or ""),
                "is_set": not is_unset(str(current or "")),
                "from_database": key in overridden,
            })
        groups.append({"title": title, "fields": rendered})

    return render(request, "admin/settings.html", {
        "current_user": current_user,
        "groups": groups,
        "secrets_enabled": not is_unset(settings.settings_encryption_key),
        "missing_credentials": settings.missing_credentials(),
        # Zoho is connected by OAuth rather than by pasting a refresh token.
        "zoho": zoho_card(),
        # The Order alerts card (saved by admin/routes/order_alerts.py).
        "alert_entries": order_alerts.entries(),
        # The Monthly targets card (admin/routes/targets.py): each business its
        # own (SMO US and SMO India both have Target vs achievement).
        "targets_card": target_routes.card(),
        # DST India pays through Razorpay; Shero US's page has no such card.
        "razorpay": razorpay_card() if payment_gateway.uses_razorpay() else None,
        # DST India's own CRM (Lead Pipeline & Tracker); Shero US has Zoho only.
        "dst_crm": await dst_crm_card(session) if dst_crm.in_use() else None,
        # The read-only integration API (api/routes/integration.py).
        "integration": integration_card(),
        # The status webhook for the Ops API's users (services/ops_webhooks.py).
        "ops_webhook": await ops_webhook_card(session),
        # SMO India's Shero POS switch and connection (app/pos/).
        "pos": await pos_card(session) if tenants.current() == tenants.DST else None,
        # Delivery partners (owner, 19 Dec 2026: "the toggle ... to turn off the
        # delivery partners in settings"): the same switches as the Orders page.
        "riders": riders_card(),
        **extra,
    })


def riders_card() -> dict | None:
    """Shiprocket and Shadowfax, each connected one with its automatic booking
    switch; None when neither is connected (SMO US)."""
    from app.services import shadowfax_booking, shiprocket_booking
    partners = [{"key": key, "name": name, "on": bool(on)}
                for key, name, connected, on in (
                    ("shiprocket", "Shiprocket", shiprocket_booking.enabled(),
                     settings.shiprocket_auto_book),
                    ("shadowfax", "Shadowfax", shadowfax_booking.enabled(),
                     settings.shadowfax_auto_book)) if connected]
    if not partners:
        return None
    return {"partners": partners, "any_on": any(p["on"] for p in partners)}


async def pos_card(session: AsyncSession) -> dict:
    """The Shero POS card: the switch, how ready the POS is, the connection."""
    from sqlalchemy import func, select

    from app.db.models.pos import PosStore, PosStoreItem
    from app.pos import live as pos_live
    from app.pos import outbound as pos_outbound

    stores = int(await session.scalar(select(func.count()).select_from(PosStore)
                                      .where(PosStore.menu_pushed_at.is_not(None))) or 0)
    open_now = int(await session.scalar(select(func.count()).select_from(PosStore)
                                        .where(pos_live.open_store())) or 0)
    dishes = int(await session.scalar(
        select(func.count(func.distinct(PosStoreItem.menu_item_id)))
        .join(PosStore, PosStore.id == PosStoreItem.store_id)
        .where(pos_live.sellable(), pos_live.open_store())) or 0)
    return {
        "on": settings.pos_sync_on,
        "stores": stores, "open": open_now, "dishes": dishes,
        "base_url": "" if is_unset(settings.pos_base_url) else settings.pos_base_url,
        "token_set": not is_unset(settings.pos_api_token),
        "share_phone": settings.pos_share_phone_on,
        "test_orders": settings.pos_test_orders_on,
        "kitchen_sync": settings.pos_kitchen_sync_on,
        "reported": int(await session.scalar(select(func.count()).select_from(PosStore)
                                             .where(PosStore.ordering_enabled.is_not(None))) or 0),
        "closed": int(await session.scalar(select(func.count()).select_from(PosStore)
                                           .where(PosStore.ordering_enabled.is_(False))) or 0),
        "outbox": await pos_outbound.status(session, limit=0),
    }


@router.post("/pos/switch", name="admin_pos_switch")
async def pos_switch(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    """Turn POS mode on or off. On: the dishes the POS sells that we do not
    have are added to our menu straight away (hidden while it is off)."""
    url = str(request.url_for("admin_settings")) + "#shero-pos"
    if tenants.current() != tenants.DST:
        return redirect(url, flash=("error", "The Shero POS is SMO India's only."))
    from app.pos import live as pos_live

    on = (await request.form()).get("on") == "1"
    await save_many(session, {"POS_SYNC": "on" if on else "off"},
                    updated_by=current_user.email, allow_blank={"POS_SYNC"})
    log.info("pos_sync_switched", on=on, by=current_user.email)
    if not on:
        return redirect(url, flash=("success", "POS mode off: SMO India uses its own menu, kitchens "
                                               "and hours again. The POS's calls are still recorded."))
    added = await pos_live.adopt(session)
    card = await pos_card(session)
    message = (f"POS mode on: {card['open']} of {card['stores']} POS stores take orders, with "
               f"{card['dishes']} dishes on sale" + (f" ({added} new dishes added to our menu)" if added else "")
               + ". Paid orders now go to the POS.")
    if not card["open"]:
        return redirect(url, flash=("warning", message + " No store is open yet, so SMO India takes no "
                                               "orders until the POS sends a menu."))
    return redirect(url, flash=("success", message))


@router.post("/pos/kitchens", name="admin_pos_kitchen_sync")
async def pos_kitchen_sync(request: Request, session: AsyncSession = Depends(get_session),
                           current_user: AdminUser = Depends(require_admin)):
    """Kitchens open and close with their POS store, or not (app/pos/stores.py).
    On: each kitchen takes the last state its store sent, straight away."""
    url = str(request.url_for("admin_settings")) + "#shero-pos"
    if tenants.current() != tenants.DST:
        return redirect(url, flash=("error", "The Shero POS is SMO India's only."))
    from app.pos import stores as pos_stores

    on = (await request.form()).get("on") == "1"
    await save_many(session, {"POS_KITCHEN_SYNC": "on" if on else "off"},
                    updated_by=current_user.email, allow_blank={"POS_KITCHEN_SYNC"})
    log.info("pos_kitchen_sync_switched", on=on, by=current_user.email)
    if not on:
        return redirect(url, flash=("success", "Kitchens no longer follow the POS: the Kitchens page's "
                                               "switch alone decides. The POS's store toggles are still recorded."))
    counts = await pos_stores.follow_all(session)
    return redirect(url, flash=("success", "Kitchens now open and close with their POS store. "
                                           f"From the POS's last toggles: {counts['on']} switched on, "
                                           f"{counts['off']} switched off, {counts['same']} already right."))


@router.post("/pos", name="admin_pos_settings")
async def pos_settings(request: Request, session: AsyncSession = Depends(get_session),
                       current_user: AdminUser = Depends(require_admin)):
    """The POS's address and token, and what we send it."""
    url = str(request.url_for("admin_settings")) + "#shero-pos"
    if tenants.current() != tenants.DST:
        return redirect(url, flash=("error", "The Shero POS is SMO India's only."))
    form = await request.form()
    address = str(form.get("base_url") or "").strip().rstrip("/")
    if address and not address.startswith("https://"):
        return redirect(url, flash=("error", "The POS address must start with https://."))
    values = {"POS_BASE_URL": address,
              "POS_SHARE_PHONE": "on" if form.get("share_phone") else "off",
              "POS_TEST_ORDERS": "on" if form.get("test_orders") else "off"}
    token = str(form.get("api_token") or "").strip()
    if token:   # blank: keep the one saved
        values["POS_API_TOKEN"] = token
    try:
        await save_many(session, values, updated_by=current_user.email,
                        allow_blank={"POS_BASE_URL", "POS_SHARE_PHONE", "POS_TEST_ORDERS"})
    except SecretsUnavailable:
        return redirect(url, flash=("error", "SETTINGS_ENCRYPTION_KEY is not set, so the token "
                                             "can't be stored safely."))
    log.info("pos_settings_saved", by=current_user.email, address_set=bool(address),
             token_changed=bool(token))
    return redirect(url, flash=("success", "Shero POS connection saved."))


def integration_card() -> dict:
    from app.api.routes import integration

    return {"on": bool((settings.integration_api_key or "").strip()),
            "base_url": integration.base_url(),
            "env": f"{tenants.current().env_prefix}INTEGRATION_API_KEY"}


@router.post("/integration-key/{action}", name="admin_integration_key")
async def integration_key(
    request: Request,
    action: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Make a new read-only API key (shown once, on the page it returns), or
    switch the API off. A new key replaces the old one at once."""
    url = str(request.url_for("admin_settings")) + "#integration-api"
    if action == "off":
        await save_many(session, {"INTEGRATION_API_KEY": ""}, updated_by=current_user.email,
                        allow_blank={"INTEGRATION_API_KEY"})
        log.info("integration_api_key_cleared", by=current_user.email)
        return redirect(url, flash=("success", "Integration API switched off: the old key no "
                                               "longer works."))
    if action != "generate":
        return redirect(url, flash=("error", f"Unknown action '{action}'."))
    if is_unset(settings.settings_encryption_key):
        return redirect(url, flash=("error", "SETTINGS_ENCRYPTION_KEY is not set, so a key "
                                             "can't be stored safely."))
    key = "shk_" + secrets.token_urlsafe(32)
    await save_many(session, {"INTEGRATION_API_KEY": key}, updated_by=current_user.email)
    log.info("integration_api_key_generated", by=current_user.email)
    return await _settings_page(request, session, current_user, new_integration_key=key)


async def ops_webhook_card(session: AsyncSession) -> dict:
    from app.services import ops_webhooks

    return {"state": await ops_webhooks.status(session, limit=8),
            "env": f"{tenants.current().env_prefix}OPS_WEBHOOK_URL"}


@router.post("/ops-webhook/{action}", name="admin_ops_webhook")
async def ops_webhook(
    request: Request,
    action: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """The status webhook card: save the address, make a new signing secret
    (shown once), send a test, put refused events back, or switch it off."""
    from app.services import ops_webhooks

    url = str(request.url_for("admin_settings")) + "#ops-webhook"
    if action == "save":
        address = str((await request.form()).get("address") or "").strip()
        if address and not address.startswith("https://"):
            return redirect(url, flash=("error", "The webhook address must start with https://."))
        await save_many(session, {"OPS_WEBHOOK_URL": address[:500]},
                        updated_by=current_user.email, allow_blank={"OPS_WEBHOOK_URL"})
        log.info("ops_webhook_address_saved", by=current_user.email, set=bool(address))
        return redirect(url, flash=("success", "Webhook address saved." if address
                                    else "Webhook address cleared: nothing is sent."))
    if action == "secret":
        if is_unset(settings.settings_encryption_key):
            return redirect(url, flash=("error", "SETTINGS_ENCRYPTION_KEY is not set, so a "
                                                 "secret can't be stored safely."))
        secret = "whsec_" + secrets.token_urlsafe(32)
        await save_many(session, {"OPS_WEBHOOK_SECRET": secret}, updated_by=current_user.email)
        log.info("ops_webhook_secret_generated", by=current_user.email)
        return await _settings_page(request, session, current_user, new_webhook_secret=secret)
    if action == "test":
        ok, message = await ops_webhooks.send_test(session)
        log.info("ops_webhook_test", ok=ok, by=current_user.email)
        return redirect(url, flash=("success" if ok else "error",
                                    f"Test event {'delivered' if ok else 'failed'}: {message}"))
    if action == "retry":
        count = await ops_webhooks.retry_failed(session)
        return redirect(url, flash=("success", f"{count} event(s) queued again."))
    if action == "off":
        await save_many(session, {"OPS_WEBHOOK_URL": "", "OPS_WEBHOOK_SECRET": ""},
                        updated_by=current_user.email,
                        allow_blank={"OPS_WEBHOOK_URL", "OPS_WEBHOOK_SECRET"})
        log.info("ops_webhook_off", by=current_user.email)
        return redirect(url, flash=("success", "Status webhook switched off."))
    return redirect(url, flash=("error", f"Unknown action '{action}'."))


async def dst_crm_card(session: AsyncSession) -> dict:
    """What the DST CRM card shows: connected or not, and the outbox."""
    state = await dst_crm.status(session)
    prefix = tenants.current().env_prefix
    return {
        "state": state,
        "env": {name: f"{prefix}{name}" for name in ("CRM_API_URL", "CRM_API_TOKEN")},
    }


@router.post("/dst-crm/{action}", name="admin_dst_crm")
async def dst_crm_action(
    request: Request,
    action: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Check the DST CRM connection, send what is waiting now, or put the
    refused events back in the queue."""
    url = str(request.url_for("admin_settings")) + "#dst-crm"
    if not dst_crm.in_use():
        return redirect(url, flash=("error", "This business has no DST CRM."))
    if action == "check":
        result = await dst_crm.health()
        log.info("dst_crm_check", ok=result.get("ok"), by=current_user.email)
        if not result.get("ok"):
            return redirect(url, flash=("error", f"DST CRM: {result.get('error')}"))
        return redirect(url, flash=("success", "DST CRM connected: Order Now leads, contacts and "
                                               f"orders go to its pipeline ({len(result.get('pipelineStages') or [])} stages)."))
    if action == "send":
        counts = await dst_crm.flush(session)
        return redirect(url, flash=("success", f"DST CRM: {counts['sent']} sent, {counts['retry']} "
                                               f"to retry, {counts['failed']} refused."))
    if action == "retry":
        count = await dst_crm.retry_failed(session)
        return redirect(url, flash=("success", f"DST CRM: {count} refused event(s) queued again."))
    return redirect(url, flash=("error", f"Unknown action '{action}'."))


def zoho_card() -> dict:
    """What the Zoho CRM card shows.

    Shero US's Zoho client (id and secret) lives in .env and the card is one
    button. A business with its own, separate Zoho CRM (DST India) enters its
    client on the card - stored encrypted in its own database - picks its
    domain (zoho.in, zoho.com, ...) and connects; the leads and the ordering
    flow then go to that CRM, never to Shero US's."""
    own_client = not tenants.current().is_default
    return {
        "client_ready": not (is_unset(settings.zoho_client_id)
                             or is_unset(settings.zoho_client_secret)),
        "connected": not is_unset(settings.zoho_refresh_token),
        "centres": zoho_connect.DATA_CENTRES,
        "data_centre": settings.zoho_data_center or "com",
        "client_fields": own_client,
        "client_id": "" if is_unset(settings.zoho_client_id) else settings.zoho_client_id.strip(),
        "secret_set": not is_unset(settings.zoho_client_secret),
        # Registered on the Zoho client as its Authorized Redirect URI.
        "redirect_uri": zoho_connect.redirect_uri(),
        "env_prefix": tenants.current().env_prefix,
    }


def razorpay_card() -> dict:
    """What the Razorpay card shows: whether the keys are in .env, test or
    live, and the webhook to register in the Razorpay dashboard."""
    prefix = tenants.current().env_prefix
    keys_set = not (is_unset(settings.razorpay_key_id) or is_unset(settings.razorpay_key_secret))
    return {
        "keys_set": keys_set,
        "mode": ("test" if razorpay_checkout.test_mode() else "live") if keys_set else "",
        "webhook_secret_set": not is_unset(settings.razorpay_webhook_secret),
        # Under the business's own prefix: https://<domain>/dst/webhooks/razorpay.
        "webhook_url": f"{settings.public_base_url.rstrip('/')}/webhooks/razorpay",
        "events": "payment_link.paid",
        "env": {name: f"{prefix}{name}" for name in
                ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET")},
        # Test payments: the bot's test numbers skip Razorpay (payment_gateway.test_payment_for).
        "test_payments": settings.test_payments_on,
        "test_numbers": [f"{e.name} (+{e.number})" if e.name else f"+{e.number}"
                         for e in allowlist.entries()],
    }


@router.post("/test-payments", name="admin_test_payments")
async def save_test_payments(request: Request, session: AsyncSession = Depends(get_session),
                             current_user: AdminUser = Depends(require_admin)):
    """Switch test payments on or off: the bot's test numbers skip the gateway."""
    on = (await request.form()).get("on") == "1"
    await save_many(session, {"TEST_PAYMENTS": "on" if on else "off"},
                    updated_by=current_user.email, allow_blank={"TEST_PAYMENTS"})
    log.info("test_payments_saved", on=on, by=current_user.email)
    return redirect(str(request.url_for("admin_settings")), flash=("success", (
        f"Test payments on: the bot's test numbers skip {payment_gateway.name()} - Pay Now opens a "
        "test page that marks the order paid. Everyone else still pays." if on else
        f"Test payments off: every order pays through {payment_gateway.name()}.")))


@router.post("", name="admin_settings_save")
async def save_settings(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    form = await request.form()
    values = {
        key: str(form.get(key, ""))
        for key in EDITABLE_KEYS
        if key in form
    }

    try:
        changed = await save_many(session, values, updated_by=current_user.email)
    except (SecretsUnavailable, SettingValueError) as exc:
        return redirect(str(request.url_for("admin_settings")),
                        flash=("error", str(exc)))

    url = str(request.url_for("admin_settings"))
    if "UBER_DISPATCH_HOURS_BEFORE" in changed:
        # Orders already waiting keep their old send time unless moved.
        await dispatch.reschedule(session)
    if not changed:
        return redirect(url, flash=("success", "No changes to save."))

    log.info("settings_updated", keys=changed, by=current_user.email)
    return redirect(url, flash=(
        "success",
        f"Saved {len(changed)} setting(s): {', '.join(changed)}. "
        "Changes are live on this instance now.",
    ))


@router.post("/zoho/connect", name="admin_zoho_connect")
async def zoho_start(
    request: Request,
    zoho_data_center: str = Form(default="com"),
    zoho_client_id: str = Form(default=""),
    zoho_client_secret: str = Form(default=""),
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Hand the admin to Zoho's consent screen, on the chosen domain.

    The callback prefers the data centre Zoho reports, and falls back to the
    one chosen here (carried in a cookie with the state). A business with its
    own Zoho CRM (DST India) sends its client id and secret with the button;
    they are saved first, encrypted, in that business's own settings. A blank
    secret keeps the one saved before.
    """
    url = str(request.url_for("admin_settings"))
    centre = zoho_data_center.strip().lower()
    if centre not in dict(zoho_connect.DATA_CENTRES):
        return redirect(url, flash=("error", f"Unknown Zoho domain '{centre}'."))
    entered = {key: value.strip() for key, value in (
        ("ZOHO_CLIENT_ID", zoho_client_id), ("ZOHO_CLIENT_SECRET", zoho_client_secret))
        if value.strip()}
    if entered:
        try:
            await save_many(session, entered, updated_by=current_user.email)
        except SecretsUnavailable:
            return redirect(url, flash=(
                "error", "Set SETTINGS_ENCRYPTION_KEY before storing the client secret."))
        log.info("zoho_client_saved", keys=sorted(entered), by=current_user.email)
    if is_unset(settings.zoho_client_id) or is_unset(settings.zoho_client_secret):
        if not tenants.current().is_default:
            return redirect(url, flash=(
                "error", "Enter the Zoho Client ID and Client Secret, then press Connect Zoho."))
        return redirect(url, flash=(
            "error", "Add ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET to .env first."))

    # Carried through Zoho and checked on the way back, so a callback that did
    # not originate here is rejected.
    state = zoho_connect.new_state()
    log.info("zoho_connect_started", centre=centre, by=current_user.email)

    response = RedirectResponse(
        zoho_connect.authorize_url(settings.zoho_client_id.strip(), centre, state),
        status_code=status.HTTP_303_SEE_OTHER,
    )
    response.set_cookie("zoho_oauth_state", state, max_age=900, httponly=True,
                        samesite="lax")
    response.set_cookie("zoho_oauth_centre", centre, max_age=900, httponly=True,
                        samesite="lax")
    return response


@router.get("/zoho/callback", name="admin_zoho_callback")
async def zoho_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Zoho sends the grant token here; swap it for a refresh token."""
    url = str(request.url_for("admin_settings"))

    if error:
        return redirect(url, flash=("error", f"Zoho returned '{error}'."))

    expected = request.cookies.get("zoho_oauth_state")
    if not expected or not same_secret(state, expected):
        log.warning("zoho_callback_bad_state", by=current_user.email)
        return redirect(url, flash=(
            "error", "That Zoho response did not match this browser session. "
                     "Press Connect Zoho again."))

    if not code:
        return redirect(url, flash=("error", "Zoho sent no authorisation code."))

    # Where the account lives (us, in, eu, ...). The code can only be
    # exchanged there, and every later API call goes there too.
    location = request.query_params.get("location")
    centre = zoho_connect.centre_from_location(location)
    if centre is None:
        if location:
            log.warning("zoho_callback_unknown_location", location=location)
        chosen = request.cookies.get("zoho_oauth_centre", "")
        centre = chosen if chosen in dict(zoho_connect.DATA_CENTRES) \
            else (settings.zoho_data_center or "com")

    try:
        refresh_token = await zoho_connect.exchange_code(
            code, settings.zoho_client_id, settings.zoho_client_secret, centre,
        )
        await save_many(session, {"ZOHO_REFRESH_TOKEN": refresh_token,
                                  "ZOHO_DATA_CENTER": centre},
                        updated_by=current_user.email)
    except IntegrationError as exc:
        log.error("zoho_connect_failed", error=exc.message)
        return redirect(url, flash=("error", exc.message))
    except SecretsUnavailable:
        return redirect(url, flash=(
            "error", "Set SETTINGS_ENCRYPTION_KEY before storing the token."))

    # A token cached from before (another account or data centre) is stale.
    zoho_oauth.invalidate_token()
    org_id, dropped = await zoho_connect.record_org(session, updated_by=current_user.email)
    log.info("zoho_connected", centre=centre, org=org_id, by=current_user.email)
    message = f"Zoho connected (data centre: zoho.{centre})."
    if dropped:
        message += (f" This is a different Zoho org from before, so the links "
                    f"{dropped} customer(s) had to the old CRM were dropped. "
                    "Push to Zoho on the Customers page recreates them.")
    response = redirect(url, flash=("success", message))
    response.delete_cookie("zoho_oauth_state")
    response.delete_cookie("zoho_oauth_centre")
    return response


@router.post("/zoho/disconnect", name="admin_zoho_disconnect")
async def zoho_disconnect(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Forget the stored refresh token. The client id and secret stay."""
    url = str(request.url_for("admin_settings"))
    await save_many(session, {"ZOHO_REFRESH_TOKEN": ""},
                    updated_by=current_user.email, allow_blank={"ZOHO_REFRESH_TOKEN"})
    log.info("zoho_disconnected", by=current_user.email)
    return redirect(url, flash=("success", "Zoho disconnected."))


@router.post("/test/{service}", name="admin_settings_test")
async def test_connection(
    request: Request,
    service: str,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Make one real read-only call to prove the credentials work."""
    url = str(request.url_for("admin_settings"))

    tester = connection_tests.TESTS.get(service)
    if tester is None:
        return redirect(url, flash=("error", f"Unknown service '{service}'."))

    result = await tester()
    log.info("connection_test", service=service, ok=result.ok,
             by=current_user.email)
    return redirect(url, flash=(
        "success" if result.ok else "error",
        f"{result.service}: {result.message}",
    ))
