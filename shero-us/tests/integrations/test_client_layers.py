"""Every integration client still reaches HTTP through the shared ApiClient.

A subclass method that happens to share a name with one of ApiClient's own
(GallaboxClient._send did, on 2026-12-07) silently replaces it: every
WhatsApp reply then failed in production while every test that fakes the
sender passed."""

from __future__ import annotations

import httpx

import app.main  # noqa: F401 - loads every integration client
from app.integrations import base
from app.integrations.gallabox.client import GallaboxClient

# Hooks a client may override on purpose (Zoho picks its region's host).
HOOKS = {"_get_client"}
OWN = {name for name, value in vars(base.ApiClient).items()
       if callable(value) and name.startswith("_") and not name.startswith("__")} - HOOKS


def _subclasses(cls):
    for sub in cls.__subclasses__():
        yield sub
        yield from _subclasses(sub)


def test_no_client_replaces_the_shared_plumbing():
    clashes = {f"{sub.__module__}.{sub.__name__}.{name}"
               for sub in _subclasses(base.ApiClient) for name in OWN if name in vars(sub)}
    assert not clashes, clashes


async def test_a_whatsapp_message_reaches_gallabox():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"id": "msg_1"})

    client = GallaboxClient()

    async def http():
        return httpx.AsyncClient(base_url="https://gallabox.test",
                                 transport=httpx.MockTransport(handler))

    async def headers():
        return {}
    client._get_client = http
    client.default_headers = headers
    assert await client.post("/messages/whatsapp", json={"to": "x"}) == {"id": "msg_1"}
    assert seen == [("POST", "/messages/whatsapp")]
