"""Google Tag Manager on the customer pages (the menu link from WhatsApp, the
party and SFT pages, the payment pages), so the team can see who opens them
and what they do there.

Only the customer pages: the dashboard is staff, not customers, and would
spoil the numbers. The container id is a setting (`GTM_ID`, `DST_GTM_ID`,
`SNS_GTM_ID`); blank turns the tag off for that business.

The id goes into a <script>, so anything that is not a plain GTM id is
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


def container_id() -> str:
    """This business's GTM id, or "" when it is off or not a valid id."""
    value = (getattr(settings, "gtm_id", "") or "").strip().upper()
    if not value:
        return ""
    if not GTM_ID.match(value):
        log.warning("gtm_id_invalid_not_added", length=len(value))
        return ""
    return value


def head() -> Markup:
    """The <script> part: as high in <head> as possible."""
    value = container_id()
    return Markup(HEAD.format(id=value)) if value else Markup("")


def body() -> Markup:
    """The <noscript> part: right after <body> opens."""
    value = container_id()
    return Markup(BODY.format(id=value)) if value else Markup("")
