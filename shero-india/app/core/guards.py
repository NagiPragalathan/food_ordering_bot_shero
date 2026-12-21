"""Two guards for the admin dashboards (audit phase 6).

Cross-site forms: a POST/PUT/PATCH/DELETE under /admin (and /dst/admin) whose
Origin - or, without one, Referer - names another site is refused (403). The
session cookie is already SameSite=Lax, which stops a browser sending it on
another site's form; this is the second lock on the same door. A request
with neither header (a script, curl) passes: it carries no browser cookie
another site could borrow.

Too many tries: wrong passwords and wrong API keys are counted per client in
memory (one server process). Past the limit, the answer is 429 until the
window has passed. Memory only, so it can never fail open on a lost store.
"""

from __future__ import annotations

import time
from collections import deque
from urllib.parse import urlsplit

from app.core.config import settings
from app.core.logging import get_logger

log = get_logger(__name__)

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def _host(value: str | None) -> str:
    try:
        return (urlsplit(value or "").hostname or "").lower()
    except ValueError:
        return ""


def _own_hosts(headers: dict[str, str]) -> set[str]:
    """This site's names: the request's own Host (and the proxy's forwarded
    one), and every public address the businesses are configured with."""
    names = set()
    for raw in (headers.get("host"), headers.get("x-forwarded-host")):
        for part in (raw or "").split(","):
            name = part.strip().split(":")[0].lower()
            if name:
                names.add(name)
    for url in (settings.public_base_url, getattr(settings, "dst_public_base_url", "")):
        if _host(url):
            names.add(_host(url))
    return names


def cross_site(method: str, path: str, headers: dict[str, str]) -> str:
    """The other site's name when this is a cross-site admin form, else ""."""
    if method.upper() not in UNSAFE or "/admin" not in path:
        return ""
    origin = headers.get("origin")
    if origin is not None and origin.strip().lower() not in ("", "null"):
        theirs = _host(origin)
    elif headers.get("referer"):
        theirs = _host(headers["referer"])
    else:
        return ""
    if theirs and theirs in _own_hosts(headers):
        return ""
    return theirs or "an unknown site"


class CrossSiteGuard:
    """ASGI middleware: refuses a cross-site admin form before any route."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers") or []}
            theirs = cross_site(scope.get("method", "GET"), scope.get("path", ""), headers)
            if theirs:
                log.warning("admin_cross_site_refused", path=scope.get("path", "")[:120],
                            origin_host=theirs[:80])
                body = b"Refused: this form was sent from another site."
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


class Attempts:
    """Failed tries per key in a sliding window."""

    def __init__(self, limit: int, window_seconds: int) -> None:
        self.limit, self.window = limit, window_seconds
        self._seen: dict[str, deque] = {}

    def _recent(self, key: str, now: float) -> deque:
        tries = self._seen.setdefault(key, deque())
        while tries and now - tries[0] > self.window:
            tries.popleft()
        return tries

    def blocked(self, key: str, now: float | None = None) -> int:
        """Seconds to wait (0: go ahead)."""
        now = time.monotonic() if now is None else now
        tries = self._recent(key, now)
        if len(tries) < self.limit:
            return 0
        return max(1, int(self.window - (now - tries[0])) + 1)

    def failed(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._recent(key, now).append(now)
        if len(self._seen) > 10000:                  # a flood of keys: keep memory bounded
            for stale in list(self._seen)[:5000]:
                self._seen.pop(stale, None)

    def cleared(self, key: str) -> None:
        self._seen.pop(key, None)


# Admin sign-in: 5 wrong passwords per address and email in 15 minutes.
LOGINS = Attempts(limit=5, window_seconds=15 * 60)
# Ops and integration API keys: 20 wrong keys per address in 15 minutes.
API_KEYS = Attempts(limit=20, window_seconds=15 * 60)


def client_of(request) -> str:
    return (request.client.host if request.client else "") or "unknown"
