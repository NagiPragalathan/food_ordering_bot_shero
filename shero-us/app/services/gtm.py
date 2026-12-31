"""Google Tag Manager on the customer pages (the menu link from WhatsApp, the
party and SFT pages, the payment pages), so the team can see who opens them
and what they do there.

Only the customer pages: the dashboard is staff, not customers, and would
spoil the numbers. The container ids are a setting (`GTM_ID`, `DST_GTM_ID`,
`SNS_GTM_ID`), comma-separated when more than one container is on the
pages; blank turns the tag off for that business.

Two by default: GTM-MT6FFJZV (the shero.us website team's container) and
GTM-N6T2SV8Q ("Shero WhatsApp Menu Pages" in Shero's own Tag Manager,
digital@shero.in, sending to Google Analytics G-0M43XYRM7D). Several
containers share one dataLayer, as Google documents.

Each id goes into a <script>, so anything that is not a plain GTM id is
refused rather than written into the page.
"""

from __future__ import annotations

import re

from markupsafe import Markup

from app.core.config import settings
from app.core.logging import get_logger

log = get_logger(__name__)

GTM_ID = re.compile(r"^GTM-[A-Z0-9]{4,12}$")

HEAD = """<!-- Google Tag Manager -->
<script>(function(w,d,s,l,i){{w[l]=w[l]||[];w[l].push({{'gtm.start':
new Date().getTime(),event:'gtm.js'}});var f=d.getElementsByTagName(s)[0],
j=d.createElement(s),dl=l!='dataLayer'?'&l='+l:'';j.async=true;j.src=
'https://www.googletagmanager.com/gtm.js?id='+i+dl;f.parentNode.insertBefore(j,f);
}})(window,document,'script','dataLayer','{id}');</script>
<!-- End Google Tag Manager -->"""

BODY = """<!-- Google Tag Manager (noscript) -->
<noscript><iframe src="https://www.googletagmanager.com/ns.html?id={id}"
height="0" width="0" style="display:none;visibility:hidden"></iframe></noscript>
<!-- End Google Tag Manager (noscript) -->"""


def container_ids() -> list[str]:
    """This business's GTM ids, in order, each once; an invalid one is left
    out (and logged), never written into the page. [] when it is off."""
    ids: list[str] = []
    for part in (getattr(settings, "gtm_id", "") or "").split(","):
        value = part.strip().upper()
        if not value:
            continue
        if not GTM_ID.match(value):
            log.warning("gtm_id_invalid_not_added", length=len(value))
            continue
        if value not in ids:
            ids.append(value)
    return ids


def container_id() -> str:
    """The first GTM id, or "" when it is off."""
    ids = container_ids()
    return ids[0] if ids else ""


def head() -> Markup:
    """The <script> parts: as high in <head> as possible."""
    return Markup("\n".join(HEAD.format(id=value) for value in container_ids()))


def body() -> Markup:
    """The <noscript> parts: right after <body> opens."""
    return Markup("\n".join(BODY.format(id=value) for value in container_ids()))
