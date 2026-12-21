"""Shared HTTP plumbing for every upstream integration.

One place for: connection reuse, timeouts, bounded retry on transient
failures, and turning any non-2xx into a typed `IntegrationError`. Individual
clients then only describe *what* they call, not *how*.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from app.core.exceptions import IntegrationError
from app.core.logging import get_logger

log = get_logger(__name__)

DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)
ATTEMPTS = 3
# Asking again changes nothing: safe to repeat after any transient failure.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
# Failures that prove the service never got the request.
NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def may_retry(exc: IntegrationError, *, safe: bool) -> bool:
    """A call that creates something (a payment link, a refund, a delivery, a
    WhatsApp message) is repeated only when the service certainly did not act
    on it: it was never sent, or it was turned away (429). After a timeout or
    a 5xx it may well have been done, and a second call would do it twice."""
    if safe:
        return exc.is_retryable
    return exc.status_code == 429 or isinstance(exc.__cause__, NEVER_SENT)


class ApiClient:
    """Thin async wrapper around `httpx.AsyncClient`.

    The underlying client is created lazily and reused for the process
    lifetime so connections are pooled across webhook invocations.
    """

    service: str = "api"
    base_url: str = ""

    def __init__(self, base_url: str | None = None, timeout: httpx.Timeout | None = None):
        if base_url is not None:
            self.base_url = base_url
        self._timeout = timeout or DEFAULT_TIMEOUT
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            async with self._lock:
                if self._client is None or self._client.is_closed:
                    self._client = httpx.AsyncClient(
                        base_url=self.base_url, timeout=self._timeout
                    )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    async def default_headers(self) -> dict[str, str]:
        """Per-request auth headers. Subclasses override (may refresh tokens)."""
        return {}

    async def request(self, method: str, url: str, *, idempotent: bool | None = None,
                      **kw) -> Any:
        """One call, repeated (up to ATTEMPTS) after a transient failure when
        that is safe: see may_retry. `idempotent=True` marks a POST that
        creates nothing (a quote)."""
        safe = method.upper() in SAFE_METHODS if idempotent is None else idempotent
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return await self._request_once(method, url, **kw)
            except IntegrationError as exc:
                if attempt == ATTEMPTS or not may_retry(exc, safe=safe):
                    raise
                log.info("upstream_retry", service=self.service, method=method, url=url,
                         attempt=attempt, status=exc.status_code)
                await asyncio.sleep(min(4.0, 0.5 * 2 ** (attempt - 1)))
        raise AssertionError("unreachable")  # pragma: no cover

    async def _request_once(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        json: Any | None = None,
        data: Any | None = None,
        headers: dict[str, str] | None = None,
        expected: tuple[int, ...] = (200, 201, 202, 204),
    ) -> Any:
        client = await self._get_client()
        merged = {**await self.default_headers(), **(headers or {})}

        started = time.perf_counter()
        try:
            response = await client.request(
                method, url, params=params, json=json, data=data, headers=merged
            )
        except httpx.HTTPError as exc:
            log.warning("upstream_network_error", service=self.service,
                        method=method, url=url, error=str(exc))
            raise IntegrationError(self.service, f"network error calling {url}: {exc}") from exc

        elapsed_ms = round((time.perf_counter() - started) * 1000)
        log.info("upstream_call", service=self.service, method=method, url=url,
                 status=response.status_code, ms=elapsed_ms)

        if response.status_code not in expected:
            raise IntegrationError(
                self.service,
                f"{method} {url} returned {response.status_code}: {response.text[:500]}",
                status_code=response.status_code,
                payload=_safe_json(response),
            )

        if response.status_code == 204 or not response.content:
            return None
        return _safe_json(response)

    async def get(self, url: str, **kw) -> Any:
        return await self.request("GET", url, **kw)

    async def post(self, url: str, **kw) -> Any:
        return await self.request("POST", url, **kw)

    async def put(self, url: str, **kw) -> Any:
        return await self.request("PUT", url, **kw)


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return {"raw": response.text[:2000]}


class TokenCache:
    """In-memory OAuth access-token cache with an expiry safety margin.

    Zoho and Uber both hand out short-lived access tokens from a client
    id/secret pair. Refreshing on every call would burn the rate limit, so the
    token is held until shortly before it actually expires.
    """

    def __init__(self, leeway_seconds: int = 60) -> None:
        self._token: str | None = None
        self._expires_at: float = 0.0
        self._leeway = leeway_seconds
        self._lock = asyncio.Lock()

    @property
    def is_valid(self) -> bool:
        return bool(self._token) and time.time() < (self._expires_at - self._leeway)

    def set(self, token: str, expires_in: int) -> None:
        self._token = token
        self._expires_at = time.time() + expires_in

    def get(self) -> str | None:
        return self._token if self.is_valid else None

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock
