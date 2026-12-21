"""A failed upstream call is repeated only when repeating cannot do the thing
twice (app/integrations/base.py): a POST that timed out or got a 5xx may have
created the refund, delivery or message already."""

from __future__ import annotations

import httpx
import pytest

from app.core.exceptions import IntegrationError
from app.integrations import base


def _client(monkeypatch, failure):
    calls = []

    async def send(self, method, url, **kw):
        calls.append(method)
        raise failure()

    async def no_wait(_):
        return None
    monkeypatch.setattr(base.ApiClient, "_request_once", send)
    monkeypatch.setattr(base.asyncio, "sleep", no_wait)
    return base.ApiClient("https://example.test"), calls


def _http(status):
    return lambda: IntegrationError("t", "failed", status_code=status)


def _network(kind):
    def make():
        try:
            raise kind("boom")
        except httpx.HTTPError as exc:
            try:
                raise IntegrationError("t", "network error") from exc
            except IntegrationError as wrapped:
                return wrapped
    return make


@pytest.mark.parametrize("method, failure, tries", [
    ("GET", _network(httpx.ReadTimeout), 3),
    ("GET", _http(503), 3),
    ("POST", _network(httpx.ReadTimeout), 1),     # it may have been done
    ("POST", _http(500), 1),
    ("POST", _network(httpx.ConnectError), 3),    # never reached the service
    ("POST", _http(429), 3),                      # turned away
    ("POST", _http(400), 1),
    ("GET", _http(404), 1),
])
async def test_only_safe_calls_are_repeated(monkeypatch, method, failure, tries):
    client, calls = _client(monkeypatch, failure)
    with pytest.raises(IntegrationError):
        await client.request(method, "/x")
    assert len(calls) == tries


async def test_a_post_that_creates_nothing_can_say_so(monkeypatch):
    client, calls = _client(monkeypatch, _http(502))
    with pytest.raises(IntegrationError):
        await client.request("POST", "/quotes", idempotent=True)
    assert len(calls) == 3
