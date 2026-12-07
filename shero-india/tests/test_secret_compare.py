"""Secrets are compared as bytes (core/security.same_secret): a key with a
character outside ASCII is wrong (401), never a crash (500). The Gallabox
webhook without a configured token is open only on a developer's machine."""

from __future__ import annotations

from app.core import security
from app.core.config import settings


def test_a_non_ascii_secret_is_simply_wrong():
    assert security.same_secret("abc", "abc")
    assert not security.same_secret("abcé", "abc")          # compare_digest(str) would raise
    assert not security.same_secret("", "abc") and not security.same_secret(None, "abc")
    assert not security.same_secret("abc", "")


def test_the_gallabox_webhook_without_a_token_is_open_only_in_development(monkeypatch):
    monkeypatch.setattr(settings, "gallabox_webhook_token", "")
    for env, open_ in (("development", True), ("staging", False), ("production", False)):
        monkeypatch.setattr(settings, "app_env", env)
        assert security.verify_gallabox_token(None) is open_
    monkeypatch.setattr(settings, "gallabox_webhook_token", "tok-000")
    assert security.verify_gallabox_token("Bearer tok-000")
    assert not security.verify_gallabox_token("tok-00é")
