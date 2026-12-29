"""Shared admin plumbing: templates, flash messages, the auth guard."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import Depends, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import templating
from app.admin import shared_login
from app.admin.auth import get_user, own_cookie, read_session, session_cookie
from app.core import locale, tenants
from app.core.config import settings, settings_for
from app.db.models import AdminUser
from app.db.session import get_primary_session
from app.services import allowlist, page_comments, reply_triggers

# Shared with the public ordering pages - see app/templating.py.
TEMPLATE_DIR = templating.TEMPLATE_DIR
templates = templating.templates

FLASH_COOKIE = "shero_flash"


class NotAuthenticated(Exception):
    """Raised by `require_admin`; the app turns it into a redirect to login."""


async def require_admin(
    request: Request,
    session: AsyncSession = Depends(get_primary_session),
) -> AdminUser:
    """Resolve the signed session cookie to a live, active admin user.

    One login for both businesses: the users are in Shero US's database,
    whichever business's pages are open. S&S India takes Party Orders India's
    sign-in instead (shared_login.py)."""
    if shared_login.enabled():
        found = shared_login.read(request.cookies.get(shared_login.COOKIE))
        if found is None:
            raise NotAuthenticated
        user, age = found
        # Half an hour on: back through Party Orders India's login for a fresh
        # one (no form while signed in there). Never on a form post, which
        # would lose what was typed: the token is good for the full hour.
        if age > shared_login.REFRESH_AFTER and request.method == "GET":
            raise NotAuthenticated
        await page_comments.refresh_reviewers(session)
        request.state.admin_user = user
        return user

    payload = read_session(request.cookies.get(session_cookie()))
    if not payload:
        raise NotAuthenticated

    user = await get_user(session, payload.get("id", ""))
    if user is None or not user.is_active:
        raise NotAuthenticated
    # Who sees the comment toggle (the Feedback page's reviewers).
    await page_comments.refresh_reviewers(session)
    request.state.admin_user = user
    return user


def render(request: Request, template: str, context: dict[str, Any] | None = None,
           *, status_code: int = 200):
    """Render a template with the shared context, consuming any flash message."""
    payload = {
        "request": request,
        "flash": _read_flash(request),
        "settings": settings,
        # For the "test mode" badge in every page's header ("Bot off" when
        # the bot answers nobody, as on a new DST India number).
        "bot_restricted": allowlist.is_restricted(),
        "bot_off": allowlist.is_off(),
        # ...and the "keywords only" one.
        "bot_keyword_mode": reply_triggers.is_keyword_mode(),
        # The business tabs at the top of every page.
        "tenant": tenants.current(),
        "tenant_tabs": tenant_tabs(request),
        **(context or {}),
    }
    payload["page_comments"] = _comment_mode(request, template, payload.get("current_user"))
    response = templates.TemplateResponse(
        request=request, name=template, context=payload, status_code=status_code
    )
    # A flash is shown once.
    if request.cookies.get(own_cookie(FLASH_COOKIE)):
        response.delete_cookie(own_cookie(FLASH_COOKIE))
    return response


def _comment_mode(request: Request, template: str, user) -> dict[str, Any]:
    """What the page's comment mode needs (static/admin/page-comments.js):
    whether this admin may comment, and what draws the page."""
    user = user or getattr(request.state, "admin_user", None)
    email = getattr(user, "email", "") or ""
    return {
        "can_comment": page_comments.can_comment(email),
        "me": {"email": email, "name": getattr(user, "name", None) or email},
        "business": tenants.current().key,
        **page_comments.source_of(request, template),
    }


# Party Orders India's dashboard: the Shero India app's own page on
# india.shero.in (not this app), the S&S admin's second tab.
INDIA_PARTY_ADMIN_PATH = "/dst/admin/party"


def tenant_tabs(request: Request) -> list[dict[str, Any]]:
    """One tab per business: its name, where it leads, and whether it is open.

    A tab keeps you in the same section of the other business (Orders ->
    Orders), since every business has every page; not on one record, which
    belongs to one business only."""
    here = tenants.current()
    root = request.scope.get("root_path", "")
    page = request.url.path
    # The page's path without the current business's prefix: /dst/admin/x -> /admin/x.
    inner = page[len(root):] if root and page.startswith(root) else page
    parts = [p for p in inner.split("/") if p]
    inner = "/admin/" + (parts[1] if len(parts) > 1 and parts[0] == "admin" else "")
    outer = root[: len(root) - len(here.url_prefix)] if here.url_prefix else root
    # Shero Food Training (app/sft/admin.py) is a tab of its own: Shero US's
    # course bot, at /admin/sft. From it, a business tab opens its dashboard.
    # ...as are SFT's own notifications (/admin/notifications?area=sft).
    area = request.query_params.get("area")
    on_sft = inner == "/admin/sft" or (inner == "/admin/notifications" and area == "sft")
    # Party Orders (app/party/admin.py, Shero US's party bot at /admin/party)
    # is a tab of its own too (the owner's ask, 11 Dec 2026), with its alerts,
    # and a dashboard of its own: its own sidebar, nothing of SMO's (16 Dec 2026).
    on_party = tenants.current().is_default and (
        inner == "/admin/party" or (inner == "/admin/notifications" and area == "party"))
    if on_sft or on_party:
        inner = "/admin/"
    if here.own_site:
        # A business on its own site (S&S India on india.shero.in): only what
        # lives on that site (owner, 28 Dec 2026: "in India there is only Party
        # Order and the S&S, use only both in the tab"): its own businesses,
        # and Party Orders India, which the Shero India app serves on the same
        # site (INDIA_PARTY_ADMIN_PATH). No SMO US, SMO India, SFT, Party Orders US.
        tabs = [{"key": t.key, "name": t.name, "active": t == here,
                 "url": f"{outer}{t.url_prefix}{inner}"}
                for t in tenants.enabled() if t.own_site]
        tabs.append({"key": "party-india", "name": "Party Orders India", "active": False,
                     "url": INDIA_PARTY_ADMIN_PATH})
        return tabs
    tabs = []
    # The US businesses first (SMO US, S&S USA side by side), then India's.
    for tenant in sorted(tenants.enabled(), key=lambda t: t.india):
        if tenant.own_site:
            # S&S India lives on india.shero.in: its tab is there, never on
            # smo.shero.us's dashboards (owner, 29 Dec 2026).
            continue
        if tenant != here and not getattr(settings_for(tenant), "show_tab", True):
            continue    # S&S USA until SSUS_SHOW_TAB=true: on its own pages only
        tabs.append({"key": tenant.key, "name": tenant.name,
                     "active": tenant == here and not on_sft and not on_party,
                     "url": f"{_site(request, tenant, here)}{outer}{tenant.url_prefix}{inner}"})
    main = _site(request, tenants.DEFAULT, here)
    tabs.append({"key": "sft", "name": "Shero Food Training", "active": on_sft,
                 "url": f"{main}{outer}{tenants.DEFAULT.url_prefix}/admin/sft"})
    tabs.append({"key": "party", "name": "Party Orders", "active": on_party,
                 "url": f"{main}{outer}{tenants.DEFAULT.url_prefix}/admin/party"})
    return tabs


def _site(request: Request, tenant: tenants.Tenant, here: tenants.Tenant) -> str:
    """"" for a tab on this site; otherwise the site it lives on. S&S India's
    dashboard is on india.shero.in (its SNS_PUBLIC_BASE_URL), the others on
    Shero US's own site: between those, a tab must name the other site, or it
    would open Shero-India's own pages under the same path."""
    if not (here.own_site or tenant.own_site):
        return ""
    from app.core.config import settings_for

    owner = tenant if tenant.own_site else tenants.DEFAULT
    scheme, _, rest = settings_for(owner).public_base_url.partition("://")
    host = rest.split("/", 1)[0]
    if not host or host == request.url.netloc:
        return ""
    return f"{scheme}://{host}"


def whatsapp_channel() -> dict:
    """This business's WhatsApp number and Gallabox channel, as the pages
    show them (Party orders' heading)."""
    digits = "".join(ch for ch in settings.whatsapp_business_number if ch.isdigit())
    return {
        "number": locale.phone_display(digits),
        "chat_url": f"https://wa.me/{digits}" if digits else "",
        "channel_id": settings.gallabox_channel_id.strip(),
    }


def redirect(url: str, *, flash: tuple[str, str] | None = None) -> RedirectResponse:
    """303 redirect after a form post, optionally carrying a flash message."""
    response = RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)
    if flash:
        category, message = flash
        response.set_cookie(
            own_cookie(FLASH_COOKIE),
            json.dumps([[category, message]]),
            max_age=30,
            httponly=True,
            samesite="lax",
            secure=settings.is_production,
        )
    return response


def _read_flash(request: Request) -> list[tuple[str, str]]:
    raw = request.cookies.get(own_cookie(FLASH_COOKIE))
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(loaded, list):
        return []
    return [(str(c), str(m)) for c, m in loaded if isinstance(m, str)][:3]
