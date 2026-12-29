"""FastAPI application entry point.

    uvicorn app.main:app --reload

Startup logs any missing credentials by name rather than refusing to boot, so
a partially configured environment can still serve /health while the client
finishes handing over access.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from app.admin import router as admin_router
from app.admin.deps import NotAuthenticated
from app.admin.routes import notifications as admin_notifications

from app.api.routes import (cron, health, integration, integration_crm, media_thumbs, ops,
                            order_addresses, order_web, receipts, pay, webhooks_gallabox,
                            webhooks_razorpay, webhooks_shadowfax, webhooks_stripe)
from app.core.http_cache import ImmutableStaticFiles
from app import connector, connector_gallabox, connector_oauth
from app.core import guards, tenants
from app.core.config import settings
from app.core.exceptions import IntegrationError, SheroError
from app.core.logging import configure_logging, get_logger
from app.db.session import dispose_all, primary_session_scope, session_scope
from app.integrations.gallabox.client import gallabox
from app.integrations.meta.catalog import meta_catalog
from app.integrations.uber.direct import uber_direct
from app.services import media, push
from app.integrations.zoho.client import zoho_client
from app.admin.auth import bootstrap_first_user
from app.services.settings_store import apply_overrides, refresh_if_stale
from app.party import web as party_web
from app.pos import web as pos_web
from app.sft import api as sft_api
from app.sft import web as sft_web
from app.workers.scheduler import shutdown_scheduler, start_scheduler

configure_logging()
log = get_logger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
# The read-only MCP connector at /mcp, for Claude and other MCP clients.
MCP = connector.Server()
# The Gallabox-only one, a private link per person (app/connector_gallabox.py).
GALLABOX_MCP = connector_gallabox.Server()
logging.getLogger("uvicorn.access").addFilter(connector_gallabox.HideLinks())

DESCRIPTION = """
WhatsApp ordering bot for Shero Home Food.

Meta Ads -> WhatsApp (Gallabox) -> Meta Catalogue -> nearby outlet and slot
-> Uber Direct quote -> Stripe payment -> Zoho CRM.
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    missing = settings.missing_credentials()
    if missing:
        log.warning("starting_with_missing_credentials", missing=missing)
    log.info("application_starting", environment=settings.app_env,
             outlet_source=settings.outlet_source,
             slot_source=settings.slot_source)

    # Load each business's admin overrides over the environment, and make
    # sure someone can actually sign in to the dashboard (one login for both).
    try:
        async with primary_session_scope() as session:
            await bootstrap_first_user(session)
    except Exception as exc:  # noqa: BLE001 - the API must still serve /health
        log.error("admin_startup_failed", error=str(exc))
    for tenant in tenants.each():
        try:
            async with session_scope() as session:
                await apply_overrides(session)
        except Exception as exc:  # noqa: BLE001 - the API must still serve /health
            log.error("settings_startup_failed", business=tenant.key, error=str(exc))
        if not tenant.is_default:
            log.info("business_enabled", business=tenant.key, prefix=tenant.url_prefix,
                     missing=settings.missing_credentials())

    if settings.is_serverless:
        # Nothing runs between requests on Vercel; Vercel Cron calls /cron/*.
        log.info("scheduler_disabled_serverless")
    elif settings.enable_scheduler:
        start_scheduler()
    else:
        log.info("scheduler_disabled_on_this_instance")

    # The MCP connector's session manager (app/connector.py), for the app's life.
    async with MCP.running(), GALLABOX_MCP.running():
        yield

    shutdown_scheduler()
    # Release pooled connections held by the long-lived integration clients.
    for client in (gallabox, zoho_client, meta_catalog, uber_direct):
        await client.aclose()
    await dispose_all()
    log.info("application_stopped")


app = FastAPI(
    title="Shero WhatsApp Ordering Bot",
    description=DESCRIPTION,
    version="1.0.0",
    lifespan=lifespan,
    # The docs are useful in staging but should not be public in production.
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None,
)

# The ordering page's menu JSON (~166 KB for 287 dishes) and HTML compress to
# a fifth of that. Over a slow tunnel or mobile link that is most of the
# page's load time. Photos are already JPEG, so small bodies and images are
# left alone by the size floor and content type.
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def _fresh_settings(request, call_next):
    """On Vercel many short-lived instances serve requests, so one that saved
    a setting (Bot replies, a Zoho reconnect) is not the one serving the next
    request. Re-read saved settings at most once a minute per instance; the
    scheduler's settings_refresh job does this on a long-lived server."""
    if settings.is_serverless:
        await refresh_if_stale()
    return await call_next(request)


# Outermost: everything under /dst is DST India (app/core/tenants.py), with
# its own settings and database, before any other middleware or route runs.
# A cross-site admin form is refused before any route (app/core/guards.py).
app.add_middleware(guards.CrossSiteGuard)
# /mcp: the MCP connector, behind its own bearer tokens (app/connector.py).
app.add_middleware(connector.Connector, server=MCP)
app.add_middleware(connector_gallabox.Door, server=GALLABOX_MCP)
app.add_middleware(tenants.TenantPathMiddleware)

app.include_router(health.router)
app.include_router(cron.router)
app.include_router(webhooks_gallabox.router)
app.include_router(webhooks_stripe.router)
# DST India's payments, at /dst/webhooks/razorpay.
app.include_router(webhooks_razorpay.router)
# SMO India's Shadowfax status pushes, at /dst/webhooks/shadowfax.
app.include_router(webhooks_shadowfax.router)
app.include_router(pay.router)
app.include_router(order_web.router)
app.include_router(order_addresses.router)
app.include_router(receipts.router)
# Shero Food Training's enrol links (/sft/enrol/<token>).
app.include_router(sft_web.router)
# Party Orders (SMO US): the party page and its pay page (/party/<token>, /party/pay/<token>).
app.include_router(party_web.router)

# Dish photos downloaded from the client's sheet at import time. Served from
# here rather than hot-linked, so a page load never depends on Drive.
# /media/thumb/... first: the mount below would otherwise claim the path.
app.include_router(media_thumbs.router)
media.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
app.mount(media.MEDIA_URL_PREFIX,
          ImmutableStaticFiles(directory=str(media.MEDIA_DIR)), name="media")
# Brand assets (logo, favicon) for the ordering pages and the dashboard.
# Plain StaticFiles: the names are fixed, so the browser revalidates by ETag
# rather than caching a replaced logo forever.
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(ops.router)
app.include_router(integration.router)
# SMO India's own CRM: customers, retargeting, offers, payouts (/dst/api/v1/...).
app.include_router(integration_crm.router)
# Shero Food Training, read-only (/api/v1/sft/...): app/sft/api.py.
app.include_router(sft_api.router)
# The Shero POS's calls for SMO India (/dst/pos/api/v1/...): app/pos/.
app.include_router(pos_web.router)
app.include_router(admin_router)
# Browser push for the team's notifications: its service worker, and the hook
# that sends a push for each new notification (app/services/push.py).
app.include_router(admin_notifications.public_router)
push.install()
# The MCP connector's sign-in: OAuth for the Claude app (app/connector_oauth.py).
app.include_router(connector_oauth.router)
app.include_router(connector_oauth.admin_router, prefix="/admin")


@app.exception_handler(NotAuthenticated)
async def not_authenticated_handler(request: Request, _: NotAuthenticated):
    """Send signed-out admins to the login page rather than a bare 401, and
    back to the page they opened once signed in (e.g. /admin/sft)."""
    from app.admin.routes.auth import login_url

    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(login_url(request, here if request.method == "GET" else None),
                            status_code=303)


# How each upstream is named on the admin pages.
SERVICE_NAMES = {"gallabox": "WhatsApp (Gallabox)", "stripe": "Stripe", "zoho": "Zoho",
                 "uber": "Uber Direct", "google": "Google Maps", "razorpay": "Razorpay"}


@app.exception_handler(IntegrationError)
async def integration_error_handler(_: Request, exc: IntegrationError) -> JSONResponse:
    """An upstream failed. 502 so the caller can distinguish it from our bugs."""
    log.error("unhandled_integration_error", service=exc.service, error=str(exc))
    name = SERVICE_NAMES.get(exc.service, exc.service)
    return JSONResponse(
        status_code=502,
        content={"error": "upstream_unavailable", "service": exc.service,
                 "detail": f"{name} did not accept the request. Check the details and try "
                           f"again; if it keeps failing, {name} may be down."},
    )


@app.exception_handler(SheroError)
async def shero_error_handler(_: Request, exc: SheroError) -> JSONResponse:
    log.error("unhandled_application_error", error=str(exc))
    return JSONResponse(status_code=500, content={"error": "internal_error"})


@app.get("/", include_in_schema=False)
async def root() -> dict:
    return {
        "service": "shero-whatsapp-ordering-bot",
        "version": app.version,
        "environment": settings.app_env,
    }


# A Pay link sent without its /pay (28 Dec 2026: S&S's SNS_PAY_REDIRECT_BASE_URL
# lacked it, so links went out as india.shero.in/sns/SNS-...): an order number
# straight after the business's path goes on to its pay page. Registered last,
# so it never stands in front of another page; anything else is still a 404.
@app.get("/{code}", include_in_schema=False)
async def order_number_to_pay(code: str):
    if not (pay.ORDER_NUMBER_RE.match(code) or pay.TOP_UP_RE.match(code)):
        raise HTTPException(status_code=404, detail="Not Found")
    # Relative: /sns/SNS-... -> /sns/pay/SNS-..., /dst/DST-... -> /dst/pay/DST-...
    return RedirectResponse(url=f"pay/{code}", status_code=307)
