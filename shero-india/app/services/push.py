"""Browser push for the team's notifications (Web Push, RFC 8030/8291/8292).

An admin switches "Browser alerts" on, on a business's Notifications page,
for the browser they are using; from then on each new notification of that
business also pops up on that device, the dashboard open or not. Each
business has its own switch (and SFT its own), as each has its own bell.

    ready()                     the VAPID keys are set (else push is off)
    subscribe / unsubscribe     one browser, for one business's bell
    after_save(tenant, fresh)   notify.flush's hook: push the new ones
    send(sub, payload)          one push; False when the browser is gone

Nothing here can touch the ordering bot: it runs after the notifications are
saved, in the scheduler's own job, and every failure ends in a log line.

Keys: VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY (base64url, as `generate_keys()`
prints them) and VAPID_SUBJECT (mailto:someone). The private key signs each
push so the browser's push service accepts it; without the keys push is off
and the page says so.

A subscription's address is only ever one of the browsers' own push
services (ALLOWED_HOSTS): the server never calls an address a page made up.
"""

from __future__ import annotations

import base64
import json
import os
import struct
import time
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import alerts, tenants
from app.core.config import is_unset, settings_for
from app.core.logging import get_logger
from app.db.models.push import PushSubscription
from app.db.session import session_scope

log = get_logger(__name__)

ALLOWED_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com",
                 "push.services.mozilla.com", "notify.windows.com", "push.apple.com")
TTL_SECONDS = 12 * 60 * 60
# More new notifications than this in one pass (an error storm) go as one push.
MAX_EACH = 4
# Per push: 5 seconds to connect, 10 for each other step.
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


# --- keys --------------------------------------------------------------------------------
def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    text = (text or "").strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _settings():
    return settings_for(tenants.DEFAULT)


def public_key() -> str:
    key = _settings().vapid_public_key
    return "" if is_unset(key) else key.strip()


def ready() -> bool:
    cfg = _settings()
    return not (is_unset(cfg.vapid_public_key) or is_unset(cfg.vapid_private_key))


def generate_keys() -> tuple[str, str]:
    """A new (public, private) pair, as the settings take them."""
    private = ec.generate_private_key(ec.SECP256R1())
    scalar = private.private_numbers().private_value.to_bytes(32, "big")
    point = private.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
    return b64(point), b64(scalar)


def _private_key() -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(unb64(_settings().vapid_private_key), "big"),
                                 ec.SECP256R1())


# --- the message (RFC 8291, aes128gcm) and its signature (RFC 8292) ----------------------
def encrypt(plain: bytes, p256dh: str, auth: str, *, salt: bytes | None = None,
            sender: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """`plain` for one browser: only it can read it. (`salt` and `sender` are
    random; tests fix them.)"""
    receiver_point = unb64(p256dh)
    receiver = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), receiver_point)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    sender_point = sender.public_key().public_bytes(serialization.Encoding.X962,
                                                    serialization.PublicFormat.UncompressedPoint)
    salt = salt or os.urandom(16)
    shared = sender.exchange(ec.ECDH(), receiver)
    ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=unb64(auth),
               info=b"WebPush: info\x00" + receiver_point + sender_point).derive(shared)
    key = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt,
               info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt,
                 info=b"Content-Encoding: nonce\x00").derive(ikm)
    sealed = AESGCM(key).encrypt(nonce, plain + b"\x02", None)      # \x02: the last record
    return salt + struct.pack("!IB", 4096, len(sender_point)) + sender_point + sealed


def vapid_header(endpoint: str, now: float | None = None) -> str:
    """The Authorization header that tells the push service this server may
    push to subscriptions made with its public key."""
    cfg = _settings()
    parts = urlsplit(endpoint)
    subject = (cfg.vapid_subject or "").strip() or "mailto:admin@example.com"
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(now or time.time()) + TTL_SECONDS,
              "sub": subject}
    signing = (b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
               + "." + b64(json.dumps(claims, separators=(",", ":")).encode()))
    r, s = decode_dss_signature(_private_key().sign(signing.encode(), ec.ECDSA(hashes.SHA256())))
    token = signing + "." + b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}, k={public_key()}"


def allowed(endpoint: str) -> bool:
    """One of the browsers' push services, over https: nothing else is called."""
    try:
        parts = urlsplit(endpoint or "")
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and not parts.username and any(
        host == known or host.endswith("." + known) for known in ALLOWED_HOSTS)


# --- sending -----------------------------------------------------------------------------
async def send(endpoint: str, p256dh: str, auth: str, payload: dict, *,
               client: httpx.AsyncClient | None = None, urgent: bool = False) -> bool | None:
    """One push. True: accepted. False: the browser's subscription is gone
    (remove it). None: could not be sent this time (kept)."""
    if not ready() or not allowed(endpoint):
        return False if not allowed(endpoint) else None
    try:
        body = encrypt(json.dumps(payload, separators=(",", ":")).encode()[:3000], p256dh, auth)
        headers = {"Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                   "TTL": str(TTL_SECONDS), "Urgency": "high" if urgent else "normal",
                   "Authorization": vapid_header(endpoint)}
        if client is None:
            async with httpx.AsyncClient(timeout=TIMEOUT) as own:
                answer = await own.post(endpoint, content=body, headers=headers)
        else:
            answer = await client.post(endpoint, content=body, headers=headers)
    except Exception as exc:  # noqa: BLE001 - a push never breaks anything
        log.warning("push_send_failed", why=type(exc).__name__)
        return None
    if answer.status_code in (404, 410):
        return False
    if answer.status_code >= 400:
        log.warning("push_send_failed", status=answer.status_code, host=urlsplit(endpoint).hostname)
        return None
    return True


def payload_for(entries: list[dict], area: str, prefix: str) -> list[dict]:
    """What pops up: each new notification, or one line for a burst."""
    page = f"{prefix}/admin/notifications?area={area}"
    name = alerts.AREAS.get(area, "Shero")
    if len(entries) > MAX_EACH:
        return [{"title": f"{name}: {len(entries)} new notifications",
                 "body": "; ".join(e["title"] for e in entries[:3]) + "…",
                 "url": page, "tag": f"{area}-burst"}]
    return [{"title": f"{name}: {e['title']}"[:120], "body": (e["detail"] or "")[:240],
             "url": page, "tag": e["ref"][:60]} for e in entries]


async def after_save(tenant, fresh: list[dict]) -> int:
    """notify.flush's hook: push this business's new notifications to the
    browsers that asked for them. Returns how many pushes were accepted."""
    if not fresh or not ready():
        return 0
    by_area: dict[str, list[dict]] = {}
    for entry in fresh:
        if entry["kind"] in alerts.SHOWN_KINDS:        # the bot's own errors are never pushed
            by_area.setdefault(entry["area"], []).append(entry)
    if not by_area:
        return 0
    sent, gone = 0, []
    with tenants.use(tenant):
        async with session_scope() as session:
            subs = (await session.execute(select(PushSubscription).where(
                PushSubscription.area.in_(list(by_area))))).scalars().all()
            wanted = [(s.id, s.endpoint, s.p256dh, s.auth, s.area, s.urgent_only) for s in subs]
        if not wanted:
            return 0
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            for sub_id, endpoint, p256dh, auth, area, urgent_only in wanted:
                entries = [e for e in by_area[area] if e["level"] == "urgent" or not urgent_only]
                if not entries:
                    continue
                urgent = any(e["level"] == "urgent" for e in entries)
                for payload in payload_for(entries, area, tenant.url_prefix):
                    outcome = await send(endpoint, p256dh, auth, payload, client=client,
                                         urgent=urgent)
                    if outcome is False:
                        gone.append(sub_id)
                        break
                    sent += int(bool(outcome))
        if gone:
            async with session_scope() as session:
                await session.execute(delete(PushSubscription).where(PushSubscription.id.in_(gone)))
    return sent


# --- who gets them -----------------------------------------------------------------------
async def subscribe(session: AsyncSession, area: str, by: str, subscription: dict, *,
                    urgent_only: bool = False) -> str:
    """Keep one browser's subscription for one business's bell. Returns ""
    or why not."""
    endpoint = str(subscription.get("endpoint") or "")[:1000]
    keys = subscription.get("keys") if isinstance(subscription.get("keys"), dict) else {}
    p256dh, auth = str(keys.get("p256dh") or "")[:200], str(keys.get("auth") or "")[:100]
    if not allowed(endpoint):
        return "This browser's push service is not one we send to."
    try:
        if len(unb64(p256dh)) != 65 or len(unb64(auth)) != 16:
            raise ValueError
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(p256dh))
    except Exception:  # noqa: BLE001
        return "The browser's subscription could not be read. Try again."
    # The write first, never a read then a write: SQLite refuses the second at
    # once ("database is locked") if another writer started in between.
    values = {"p256dh": p256dh, "auth": auth, "added_by": by[:120], "urgent_only": bool(urgent_only)}
    again = await session.execute(
        update(PushSubscription).where(PushSubscription.endpoint == endpoint,
                                       PushSubscription.area == area)
        .values(**values).execution_options(synchronize_session=False))
    if not again.rowcount:
        session.add(PushSubscription(endpoint=endpoint, area=area, **values))
        await session.flush()
    return ""


async def unsubscribe(session: AsyncSession, area: str, endpoint: str) -> int:
    done = await session.execute(delete(PushSubscription).where(
        PushSubscription.endpoint == str(endpoint)[:1000], PushSubscription.area == area))
    return done.rowcount or 0


async def state(session: AsyncSession, area: str, endpoint: str) -> dict:
    """Is this browser subscribed for this bell, and how."""
    row = await session.scalar(select(PushSubscription).where(
        PushSubscription.endpoint == str(endpoint)[:1000], PushSubscription.area == area))
    return {"on": row is not None, "urgent_only": bool(row and row.urgent_only)}


def install() -> None:
    """Hook into notify.flush (once)."""
    from app.services import notify

    if after_save not in notify.AFTER_SAVE:
        notify.AFTER_SAVE.append(after_save)
