"""The key the Shero POS sends in its `key` header.

Made on the dashboard's Shero POS page and shown once. Only its SHA-256 is
kept (setting POS_CONFIG in the business's own database), so it cannot be read
back: a lost key is replaced by a new one, which stops the old one at once.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AppSetting

SETTING = "POS_CONFIG"
PREFIX = "posk_"


@dataclass(frozen=True)
class KeyState:
    digest: str = ""
    hint: str = ""
    made_at: str = ""
    made_by: str = ""

    @property
    def on(self) -> bool:
        return bool(self.digest)


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def _row(session: AsyncSession) -> AppSetting | None:
    return (await session.execute(
        select(AppSetting).where(AppSetting.key == SETTING))).scalar_one_or_none()


async def load(session: AsyncSession) -> KeyState:
    row = await _row(session)
    try:
        data = json.loads(row.value) if row and row.value else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return KeyState(digest=str(data.get("digest") or ""), hint=str(data.get("hint") or ""),
                    made_at=str(data.get("made_at") or ""), made_by=str(data.get("made_by") or ""))


def matches(state: KeyState, given: str | None) -> bool:
    """Is this the key? Compared in constant time."""
    if not state.on or not given or not given.strip():
        return False
    return hmac.compare_digest(_digest(given.strip()), state.digest)


async def _save(session: AsyncSession, data: dict, actor: str) -> None:
    row = await _row(session)
    if row is None:
        row = AppSetting(key=SETTING, is_secret=False)
        session.add(row)
    row.value = json.dumps(data)
    row.updated_by = actor
    await session.flush()


async def generate(session: AsyncSession, actor: str) -> str:
    """A new key, returned once; the previous one stops working."""
    key = PREFIX + secrets.token_urlsafe(32)
    await _save(session, {"digest": _digest(key), "hint": key[-4:],
                          "made_at": datetime.now(timezone.utc).isoformat(), "made_by": actor},
                actor)
    return key


async def switch_off(session: AsyncSession, actor: str) -> None:
    """No key: every call answers 503 until a new one is made."""
    await _save(session, {}, actor)
