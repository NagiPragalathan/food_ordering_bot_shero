"""Shared admin plumbing: templates, flash messages, the auth guard."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import templating
from app.admin.auth import SESSION_COOKIE, get_user, read_session
from app.core import locale, tenants
from app.core.config import settings
from app.db.models import AdminUser
from app.db.session import get_primary_session
from app.services import allowlist, page_comments, reply_triggers

# Shared with the public ordering pages - see app/templating.py.
TEMPLATE_DIR = templating.TEMPLATE_DIR
templates = templating.templates

FLASH_COOKIE = "shero_flash"


class NotAuthenticated(Exception):
    """Raised by `require_admin`; the app turns it into a redirect to login."""


def only_business() -> tenants.Tenant | None:
    """DASHBOARD_ONLY: the one business this server's dashboard is for (one
    dashboard per country: SMO India's on india.shero.in). None: every
    business has its tab, as on a server that runs them all."""
    wanted = settings.dashboard_only
    if not wanted:
        return None
    for tenant in tenants.enabled():
        if tenant.key == wanted:
            return tenant
    return None


async def keep_to_one_business(request: Request) -> None:
    """On a one-business dashboard, another business's page opens the same
    page of this one, and Shero Food Training (Shero US's) its home. Signing
    in and out stay put, and so does everything a page sends: only opening a
    page is redirected."""
    home = only_business()
    if home is None or request.method != "GET":
        return
    here = tenants.current()
    root = request.scope.get("root_path", "")
    page = request.url.path
    inner = "/" + (page[len(root):] if root and page.startswith(root) else page).strip("/")
    if inner in ("/admin/login", "/admin/logout"):
        return
    on_sft = inner == "/admin/sft" or inner.startswith("/admin/sft/")
    outer = root[: len(root) - len(here.url_prefix)] if here.url_prefix else root
    # A Party Orders dashboard (DASHBOARD_PARTY_ONLY): its home is Party
    # Orders' own Dashboard, not SMO's.
    if settings.dashboard_party_only and (inner == "/admin" or on_sft):
        raise HTTPException(status.HTTP_303_SEE_OTHER,
                            headers={"Location": f"{outer}{home.url_prefix}/admin/party"})
    if here == home and not (on_sft and not home.is_default):
        return
    target = "/admin/" if on_sft or inner == "/admin" else inner
    raise HTTPException(status.HTTP_303_SEE_OTHER,
                        headers={"Location": f"{outer}{home.url_prefix}{target}"})


async def require_admin(
    request: Request,
    session: AsyncSession = Depends(get_primary_session),
) -> AdminUser:
    """Resolve the signed session cookie to a live, active admin user.

    One login for both businesses: the users are in Shero US's database,
    whichever business's pages are open."""
    payload = read_session(request.cookies.get(SESSION_COOKIE))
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
    # On a Party Orders dashboard (DASHBOARD_PARTY_ONLY, india.shero.in) every
    # page has Party Orders' own sidebar, as its own pages do.
    if settings.dashboard_party_only and "side_nav" not in payload:
        from app.party.admin import side_nav

        payload.update(side_nav(request))
    payload["page_comments"] = _comment_mode(request, template, payload.get("current_user"))
    response = templates.TemplateResponse(
        request=request, name=template, context=payload, status_code=status_code
    )
    # A flash is shown once.
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE)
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


def tenant_tabs(request: Request) -> list[dict[str, Any]]:
    """One tab per business: its name, where it leads, and whether it is open.

    A tab keeps you in the same section of the other business (Orders ->
    Orders), since every business has every page; not on one record, which
    belongs to one business only.

    On a one-business dashboard (DASHBOARD_ONLY) only that business has a tab,
    and Shero Food Training only where the business is Shero US: one tab is
    no tab bar at all (admin/base.html)."""
    only = only_business()
    here = tenants.current()
    root = request.scope.get("root_path", "")
    page = request.url.path
    # The page's path without the current business's prefix: /dst/admin/x -> /admin/x.
    inner = page[len(root):] if root and page.startswith(root) else page
    if settings.dashboard_party_only and (
            settings.dashboard_snacks_tab or settings.snacks_tab_url.strip()
            or settings.party_us_tab_url.strip()):
        return _party_only_tabs(request, inner)
    parts = [p for p in inner.split("/") if p]
    inner = "/admin/" + (parts[1] if len(parts) > 1 and parts[0] == "admin" else "")
    outer = root[: len(root) - len(here.url_prefix)] if here.url_prefix else root
    # Shero Food Training (app/sft/admin.py) is a tab of its own: Shero US's
    # course bot, at /admin/sft. From it, a business tab opens its dashboard.
    # ...as are SFT's own notifications (/admin/notifications?area=sft).
    on_sft = inner == "/admin/sft" or (inner == "/admin/notifications"
                                       and request.query_params.get("area") == "sft")
    if on_sft:
        inner = "/admin/"
    tabs = []
    for tenant in tenants.enabled():
        if only is not None and tenant != only:
            continue
        tabs.append({"key": tenant.key, "name": tenant.name, "active": tenant == here and not on_sft,
                     "url": f"{outer}{tenant.url_prefix}{inner}"})
    if only is None or only.is_default:
        tabs.append({"key": "sft", "name": "Shero Food Training", "active": on_sft,
                     "url": f"{outer}{tenants.DEFAULT.url_prefix}/admin/sft"})
    return tabs


# A Party Orders dashboard (DASHBOARD_PARTY_ONLY, india.shero.in) holds two
# businesses of their own, each with its own sidebar: Party Orders and Sweet &
# Snacks (app/snacks/). Their tabs sit at the top, as SMO US / SMO India /
# Shero Food Training do on the main dashboard.
PARTY_ONLY_TABS = (("party", "Party Orders", "/admin/party"),
                   ("snacks", "Sweet & Snacks", "/admin/snacks"))


def _party_only_tabs(request: Request, inner: str) -> list[dict[str, Any]]:
    tabs = _india_tabs(request, inner)
    us = settings.party_us_tab_url.strip()
    if us:
        # The US site's party dashboard (PARTY_US_TAB_URL), a link only: none
        # of its orders or customers are on this server.
        tabs[0]["name"] = "Party Orders India"
        tabs.insert(1, {"key": "party-us", "name": "Party Orders US", "active": False, "url": us})
    return tabs


def _india_tabs(request: Request, inner: str) -> list[dict[str, Any]]:
    """Party Orders first, then Sweet & Snacks when it has a tab."""
    from app.snacks import content as snacks_content

    base = str(request.scope.get("root_path", ""))
    elsewhere = settings.snacks_tab_url.strip()
    if elsewhere:
        # S&S India's own admin (SNACKS_TAB_URL), not this app's snacks pages.
        return [{"key": "party", "name": "Party Orders", "active": True, "url": f"{base}/admin/party"},
                {"key": "snacks", "name": "S&S India", "active": False, "url": elsewhere}]
    if not settings.dashboard_snacks_tab:
        return [{"key": "party", "name": "Party Orders", "active": True, "url": f"{base}/admin/party"}]
    on = "snacks" if inner.rstrip("/").startswith("/admin/snacks") else "party"
    names = {"snacks": snacks_content.title()}
    return [{"key": key, "name": names.get(key, name), "active": key == on,
             "url": f"{base}{path}"} for key, name, path in PARTY_ONLY_TABS]


def whatsapp_channel() -> dict:
    """This business's WhatsApp number and Gallabox channel, as the pages
    show them (the dashboard's banner, Party orders' heading)."""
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
            FLASH_COOKIE,
            json.dumps([[category, message]]),
            max_age=30,
            httponly=True,
            samesite="lax",
            secure=settings.is_production,
        )
    return response


def _read_flash(request: Request) -> list[tuple[str, str]]:
    raw = request.cookies.get(FLASH_COOKIE)
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(loaded, list):
        return []
    return [(str(c), str(m)) for c, m in loaded if isinstance(m, str)][:3]
