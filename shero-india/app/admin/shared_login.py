"""One sign-in for Party Orders India and S&S India (owner, 29 Dec 2026).

Both dashboards are on india.shero.in, but they are two apps: Party Orders
India (this app, /dst/admin) and S&S India (the Shero US app, /sns/admin).
This app owns the accounts. Signing in here also sets a short-lived signed
cookie that is sent only to S&S India's pages, and S&S India reads it instead
of keeping logins of its own:

  * cookie  shero_shared_admin, path SHARED_LOGIN_PATH (/sns), http-only
  * token   {"e": email, "n": name, "r": role}, signed with
            SHARED_LOGIN_SECRET - the same value in both apps' .env
  * lasts   an hour. After half an hour S&S India sends the browser back to
            this app's login page, which renews it without a form while the
            session here is still good. So an account switched off or a new
            password here reaches S&S India within the hour.

Signing out of either signs out of both. Off (no secret set): nothing is set.
Keep in step with shero-us/app/admin/shared_login.py.
"""

from __future__ import annotations

from itsdangerous import URLSafeTimedSerializer
from starlette.responses import Response

from app.core.config import is_unset, settings

COOKIE = "shero_shared_admin"
SALT = "shero-shared-admin-v1"
LIFETIME = 3600          # seconds a token is good for
REFRESH_AFTER = 1800     # S&S India asks for a new one after this


def enabled() -> bool:
    return not is_unset(settings.shared_login_secret)


def cookie_path() -> str:
    return (settings.shared_login_path or "/sns").rstrip("/") or "/"


def issue(user) -> str:
    signer = URLSafeTimedSerializer(settings.shared_login_secret, salt=SALT)
    return signer.dumps({"e": (user.email or "").strip().lower(),
                         "n": user.name or "", "r": user.role or "admin"})


def set_cookie(response: Response, user) -> None:
    """Sign `user` in on S&S India too (no-op while switched off)."""
    if not enabled():
        return
    response.set_cookie(COOKIE, issue(user), max_age=LIFETIME, path=cookie_path(),
                        httponly=True, samesite="lax", secure=settings.is_production)


def clear_cookie(response: Response) -> None:
    """Sign out of S&S India too."""
    if enabled():
        response.delete_cookie(COOKIE, path=cookie_path())
