"""A receipt naming no channel is looked for in every business's database
(api/routes/webhooks_gallabox.py). All Gallabox webhooks come to one URL, and
SMO India's receipts were looked for in Shero US's database only: 6,067 India
nudges never showed a receipt (19 Dec 2026)."""

from __future__ import annotations

from contextlib import asynccontextmanager

from app.api.routes import webhooks_gallabox as wh
from app.core import tenants


def _patch(monkeypatch, found_in: str | None) -> list[str]:
    tried = []

    async def handle(body, event, event_name, session):
        key = tenants.current().key
        tried.append(key)
        return {"status": "ok" if key == found_in else "ignored", "reason": "delivery status"}

    @asynccontextmanager
    async def scope():
        yield object()

    monkeypatch.setattr(wh, "_handle", handle)
    monkeypatch.setattr(wh, "session_scope", scope)
    monkeypatch.setattr(tenants, "enabled", lambda: [tenants.US, tenants.DST])
    return tried


async def test_an_india_receipt_reaches_india_s_database(monkeypatch):
    tried = _patch(monkeypatch, "dst")
    result = await wh._receipt_anywhere({}, None, "Message.WA.Status.Failed", object())
    assert result["status"] == "ok" and tried == ["us", "dst"]


async def test_a_us_receipt_stops_at_us(monkeypatch):
    tried = _patch(monkeypatch, "us")
    assert (await wh._receipt_anywhere({}, None, "x.Status", object()))["status"] == "ok"
    assert tried == ["us"]


async def test_a_busy_india_database_does_not_fail_the_webhook(monkeypatch):
    """20 Dec 2026: 2,578 India receipts hit "database is locked" while the
    nudge job was sending, and each failed Gallabox's webhook call."""
    import sqlite3

    import pytest
    from sqlalchemy.exc import OperationalError

    tried = _patch(monkeypatch, "dst")
    real = wh._handle

    async def locked(body, event, event_name, session):
        if tenants.current().key == "dst":
            tried.append("dst-locked")
            raise OperationalError("UPDATE nudge_sends", {}, sqlite3.OperationalError("database is locked"))
        return await real(body, event, event_name, session)

    monkeypatch.setattr(wh, "_handle", locked)
    assert (await wh._receipt_anywhere({}, None, "x.Status", object()))["status"] == "ignored"
    assert tried == ["us", "dst-locked"]

    async def down(body, event, event_name, session):
        if tenants.current().key == "dst":
            raise OperationalError("SELECT 1", {}, sqlite3.OperationalError("unable to open database file"))
        return await real(body, event, event_name, session)

    monkeypatch.setattr(wh, "_handle", down)
    with pytest.raises(OperationalError):
        await wh._receipt_anywhere({}, None, "x.Status", object())


async def test_a_receipt_for_no_nudge_is_ignored_after_both(monkeypatch):
    tried = _patch(monkeypatch, None)
    assert (await wh._receipt_anywhere({}, None, "x.Status", object()))["status"] == "ignored"
    assert tried == ["us", "dst"]
