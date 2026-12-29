"""One sign-in for S&S India and Party Orders India (owner, 29 Dec 2026).

Both dashboards are on india.shero.in, but they are two apps: S&S India (this
app, /sns/admin) and Party Orders India (shero-india, /dst/admin). Party Orders
India owns the accounts. Signing in there also sets a short-lived signed
cookie sent only to S&S India's pages, and with SNS_SHARED_LOGIN_URL and
SNS_SHARED_LOGIN_SECRET set, S&S India takes that sign-in and no other:

  * cookie  shero_shared_admin, path /sns, http-only, set by Party Orders India
  * token   {"e": email, "n": name, "r": role}, signed with the secret both
            apps' .env share
  * lasts   an hour. After half an hour a page visit goes back through Party
            Orders India's login page, which renews it without a form while
            the session there is still good - so an account switched off or a
            new password there reaches S&S India within the hour.

S&S India's own login and logout pages send the browser to Party Orders
India's, so one sign-out ends both. Keep in step with
shero-india/app/admin/shared_login.py.
"""

from __future__ import annotations

import time
import uuid
from urllib.parse import urlencode

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.core.config import is_unset, settings
from app.db.models import AdminUser

COOKIE = "shero_shared_admin"
SALT = "shero-shared-admin-v1"
LIFETIME = 3600          # seconds a token is good for
REFRESH_AFTER = 1800     # a page visit after this goes back for a new one


def enabled() -> bool:
    """This business signs in on the other app (S&S India)."""
    return (not is_unset(settings.shared_login_url)
            and not is_unset(settings.shared_login_secret))


def read(token: str | None) -> tuple[AdminUser, float] | None:
    """The signed-in user and the token's age in seconds, or None if the
    cookie is missing, tampered with or older than an hour.

    The user is not a row here (the account lives in Party Orders India):
    the same fields, with an id fixed by the email, never saved."""
    if not token:
        return None
    signer = URLSafeTimedSerializer(settings.shared_login_secret, salt=SALT)
    try:
        payload, signed_at = signer.loads(token, max_age=LIFETIME, return_timestamp=True)
    except (SignatureExpired, BadSignature):
        return None
    email = str(payload.get("e") or "").strip().lower() if isinstance(payload, dict) else ""
    if not email:
        return None
    user = AdminUser(id=uuid.uuid5(uuid.NAMESPACE_URL, f"shared-login:{email}"), email=email,
                     name=payload.get("n") or None, role=payload.get("r") or "admin",
                     password_hash="", is_active=True)
    return user, time.time() - signed_at.timestamp()


def login_url(next_page: str | None) -> str:
    """Party Orders India's login page, coming back to `next_page`."""
    url = settings.shared_login_url.strip()
    return f"{url}?{urlencode({'next': next_page})}" if next_page else url


def logout_url(next_page: str | None) -> str:
    """Party Orders India's sign-out (which ends both), then its login page."""
    url = settings.shared_login_url.strip().rstrip("/")
    url = url[: -len("/login")] + "/logout" if url.endswith("/login") else url
    return f"{url}?{urlencode({'next': next_page})}" if next_page else url
