"""Webhook authenticity checks.

Both inbound webhooks are public endpoints, so each one is verified before the
payload is trusted:

* Stripe   - HMAC signature via the official SDK (`STRIPE_WEBHOOK_SECRET`).
* Gallabox - shared bearer token we generate and configure on their side
             (`GALLABOX_WEBHOOK_TOKEN`), compared in constant time.
"""

from __future__ import annotations

import hmac

from app.core.config import settings


def same_secret(given: str | None, expected: str | None) -> bool:
    """Constant-time compare of two secrets, as bytes: a value with a
    character outside ASCII is simply wrong, never an error."""
    if not given or not expected:
        return False
    return hmac.compare_digest(given.encode("utf-8", "surrogatepass"),
                               expected.encode("utf-8", "surrogatepass"))


def verify_gallabox_token(provided: str | None) -> bool:
    """Constant-time compare of the Gallabox webhook shared secret."""
    expected = settings.gallabox_webhook_token
    if not expected:
        # Fail closed everywhere but a developer's own machine (staging too).
        return settings.app_env == "development"
    if not provided:
        return False
    # Accept both "Bearer <token>" and a bare token.
    if provided.lower().startswith("bearer "):
        provided = provided[7:]
    return same_secret(provided.strip(), expected)
