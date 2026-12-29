"""The one Jinja environment, shared by the admin and the public pages.

Both render from `app/templates`, so they share a single `Jinja2Templates`
rather than each building its own - two environments would silently diverge in
their filters and globals.
"""

from __future__ import annotations

import hashlib
import re
from functools import cache
from pathlib import Path

from fastapi.templating import Jinja2Templates

from app.core import locale, tenants
from app.core.config import settings
from app.services import gtm

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))


@cache
def _digest(path: str) -> str:
    return hashlib.sha256((STATIC_DIR / path).read_bytes()).hexdigest()[:12]


def static_url(path: str) -> str:
    """`/static/<path>?v=<digest of the file>`: a new file after a deploy is a
    new URL, so no phone keeps showing yesterday's stylesheet. Under the
    business's own prefix where its site's root is not ours (tenants.own_path)."""
    return tenants.own_path(f"/static/{path}?v={_digest(path)}")


# Money, distances and postal codes in the business's own terms, on every
# page: {{ locale.money(order.total) }}, {{ locale.postal_label() }}.
templates.env.globals["locale"] = locale
templates.env.globals["tenant_settings"] = settings
templates.env.globals["static_url"] = static_url
# A stored path (/media/x.jpg) under the business's own prefix where its site's
# root is not ours (S&S India on india.shero.in: /sns/media/x.jpg).
templates.env.globals["own_path"] = tenants.own_path
# Google Tag Manager: only the customer pages call these, never the dashboard.
templates.env.globals["gtm_head"] = gtm.head
templates.env.globals["gtm_body"] = gtm.body


def paid_by(code: str | None) -> str:
    """{{ order.payment_method | paid_by }}: "UPI QR", "Card"... ("" unknown)."""
    from app.services import payment_methods
    return payment_methods.label(code)


templates.env.filters["paid_by"] = paid_by



def whatsapp(text: str | None):
    """A WhatsApp message as the admin pages show it: *bold* and _italic_ as
    WhatsApp draws them, everything else escaped."""
    from markupsafe import Markup, escape

    html = str(escape(text or ""))
    html = BOLD.sub(r"<b>\1</b>", html)
    html = ITALIC.sub(r"<i>\1</i>", html)
    return Markup(html)


BOLD = re.compile(r"\*([^*\n]+)\*")
ITALIC = re.compile(r"(?<![\w/])_([^_\n]+)_(?!\w)")


templates.env.filters["whatsapp"] = whatsapp


def local_time(moment, fmt: str = "%d %b, %H:%M", zone: bool = True) -> str:
    """A stored time (UTC) in this business's own time zone, the zone named:
    {{ order.paid_at | local }} is "16 Dec, 12:33 IST" on SMO India,
    "16 Dec, 07:03 EST" on SMO US. Empty for no time."""
    from datetime import datetime

    from app.services.business_orders import local

    if isinstance(moment, str):            # a stored ISO time (an order's edit history)
        try:
            moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
        except ValueError:
            return moment
    when = local(moment)
    if when is None:
        return ""
    text = when.strftime(fmt)
    return f"{text} {when.tzname()}" if zone else text


templates.env.filters["local"] = local_time


def zone_name(tz: str) -> str:
    """A time zone's short name now: "IST" for Asia/Kolkata, "EST" for New York."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(tz)).tzname() or tz


templates.env.filters["zone_name"] = zone_name
