"""Sweet & Snacks' settings, one validated setting (SNACKS_CONFIG) saved from
its admin page, in the business's own database.

Off until switched on. Then Test (only the listed numbers get the snack
journey, everyone else is untouched) or Live. Cached per business for
CACHE_SECONDS; a save clears the cache.
"""

from __future__ import annotations

import json
import re
import time
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.db.models import AppSetting
from app.party import wa_templates

KEY = "SNACKS_CONFIG"
CACHE_SECONDS = 30

OFF, TEST, LIVE = "off", "test", "live"
MODES = {OFF: "Off: Sweet & Snacks answers nobody", TEST: "Test: only the test numbers below",
         LIVE: "Live: everyone"}
# The first slot is the one the shop page picks to start with (the flow's "Evening 6-9 PM").
DEFAULT_SLOTS = ["Evening 6 - 9 PM", "Morning 9 AM - 12 PM", "Afternoon 12 - 3 PM"]
# The delivery updates that can go as an approved template after WhatsApp's
# 24 hours (wa_templates.CATALOGUE names; "" sends nothing then).
DEFAULT_UPDATE_TEMPLATES: dict[str, str] = {
    "paid": "dst_order_confirmed", "preparing": "", "out": "dst_order_out_for_delivery",
    "delivered": "dst_order_delivered"}
UPDATE_SLOTS = {"paid": "paid", "preparing": "preparing", "out": "dispatched",
                "delivered": "delivered"}


class SnacksConfigError(ValueError):
    pass


class SnacksConfig(BaseModel):
    mode: Literal["off", "test", "live"] = OFF
    test_numbers: list[str] = Field(default_factory=list)
    # Test mode only: the test numbers pay with a test payment (nobody is charged).
    test_payments: bool = True
    # A message that is one of these, or holds one as whole words, starts it.
    keywords: list[str] = Field(default_factory=lambda: [
        "sweet & snacks", "sweet and snacks", "sweets and snacks", "sweets & snacks",
        "snack box", "snacks subscription"])

    # The plans (flow image, 4): every 15 days is 2 deliveries a cycle; the
    # monthly plan 3 or 4 (the customer chooses on the page).
    fortnightly_deliveries: int = Field(default=2, ge=1, le=4)
    monthly_deliveries: list[int] = Field(default_factory=lambda: [3, 4])
    # The day of the week snack boxes go out (0 Monday ... 6 Sunday).
    delivery_weekday: int = Field(default=5, ge=0, le=6)
    time_slots: list[str] = Field(default_factory=lambda: list(DEFAULT_SLOTS))
    # The first delivery is at least this many days after signing up.
    min_lead_days: int = Field(default=2, ge=0, le=30)
    # A one-time order can be delivered on any of the next this-many days.
    one_time_days: int = Field(default=14, ge=1, le=60)
    # Each cycle: the review reminder goes this many days before its first
    # delivery; changes close (the cutoff) this many days before it.
    review_days_before: int = Field(default=5, ge=1, le=20)
    cutoff_days_before: int = Field(default=2, ge=0, le=15)
    # One payment reminder the day before the first delivery, if unpaid.
    payment_reminder: bool = True

    # Money. Prices on the menu include tax.
    min_box_value: Decimal = Field(default=Decimal("300"), ge=0, le=Decimal("1000000"))
    delivery_fee: Decimal = Field(default=Decimal("49"), ge=0, le=Decimal("10000"))
    free_delivery_above: Decimal = Field(default=Decimal("999"), ge=0, le=Decimal("1000000"))
    # Off the snacks of a subscription's cycle (never a one-time order).
    subscription_discount_percent: Decimal = Field(default=Decimal("5"), ge=0, le=50)
    payment_link_hours: int = Field(default=48, ge=1, le=168)
    # Automatic billing needs a saved mandate (UPI AutoPay / Razorpay
    # Subscriptions). Off: every cycle is paid by a link, and Automatic is
    # not offered.
    auto_debit: bool = False

    team_numbers: list[str] = Field(default_factory=list)
    timezone: str = "Asia/Kolkata"
    send_from_hour: int = Field(default=9, ge=0, le=23)
    send_until_hour: int = Field(default=21, ge=1, le=24)
    # After WhatsApp's 24 hours: the approved templates that carry the cycle
    # reminder (with the shop link), the payment link, and each update.
    review_template: str = "dst_rnr_1"
    payment_template: str = "smo_payment_retry"
    update_templates: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_UPDATE_TEMPLATES))
    # Asked on the Review Plan step; unticked by default.
    consent_text: str = Field(default="Send me festival offers and new snacks on WhatsApp",
                              max_length=200)

    texts: dict[str, str] = Field(default_factory=dict)

    @field_validator("test_numbers", "team_numbers", mode="before")
    @classmethod
    def _numbers(cls, value):
        items = re.split(r"[,\n]", value) if isinstance(value, str) else (value or [])
        found = []
        for item in items:
            digits = "".join(ch for ch in str(item).split("|")[0] if ch.isdigit())
            if not digits:
                continue
            if not 10 <= len(digits) <= 15:
                raise ValueError(f"{str(item).strip()!r} is not a WhatsApp number with its "
                                 "country code")
            if len(digits) == 10 and digits[0] in "6789":
                digits = "91" + digits
            if digits not in found:
                found.append(digits)
        return found

    @field_validator("keywords", "time_slots", mode="before")
    @classmethod
    def _words(cls, value):
        items = re.split(r"[,\n]", value) if isinstance(value, str) else (value or [])
        found = []
        for item in items:
            word = " ".join(str(item).split()).strip()
            if word and word.lower() not in [f.lower() for f in found]:
                found.append(word[:40])
        return found

    @field_validator("keywords")
    @classmethod
    def _need_keyword(cls, value):
        if not value:
            raise ValueError("keep at least one keyword, or nobody can start Sweet & Snacks")
        return value

    @field_validator("time_slots")
    @classmethod
    def _need_slot(cls, value):
        return value or list(DEFAULT_SLOTS)

    @field_validator("monthly_deliveries", mode="before")
    @classmethod
    def _monthly(cls, value):
        items = re.split(r"[,\s]+", value) if isinstance(value, str) else (value or [])
        found = sorted({int(x) for x in items if str(x).strip()})
        if not found or any(n < 1 or n > 4 for n in found):
            raise ValueError("the monthly plan's deliveries are 1 to 4 a month, such as 3, 4")
        return found

    @field_validator("review_template", "payment_template", mode="before")
    @classmethod
    def _one_template(cls, value, info):
        name = str(value or "").strip()
        slot = "details" if info.field_name == "review_template" else "payment"
        if not wa_templates.fits(name, slot):
            raise ValueError(f"{name} is not a template for this message")
        return name

    @field_validator("update_templates", mode="before")
    @classmethod
    def _update_templates(cls, value):
        found = dict(DEFAULT_UPDATE_TEMPLATES)
        for key, raw in (value or {}).items():
            if key not in DEFAULT_UPDATE_TEMPLATES:
                continue
            name = str(raw or "").strip()
            if not wa_templates.fits(name, UPDATE_SLOTS[key]):
                raise ValueError(f"{name} is not a template for {key}")
            found[key] = name
        return found

    @field_validator("texts", mode="before")
    @classmethod
    def _texts(cls, value):
        return {str(k): str(v).strip() for k, v in (value or {}).items() if str(v or "").strip()}

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, value):
        try:
            ZoneInfo(value)
        except Exception:  # noqa: BLE001
            raise ValueError(f"{value!r} is not a timezone, such as Asia/Kolkata") from None
        return value

    # --- reading it -----------------------------------------------------------------
    @property
    def is_on(self) -> bool:
        return self.mode != OFF

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def answers(self, number: str) -> bool:
        if self.mode == LIVE:
            return True
        if self.mode == TEST:
            return self.is_test_number(number)
        return False

    def is_test_number(self, number: str) -> bool:
        digits = "".join(ch for ch in number or "" if ch.isdigit())
        return bool(digits) and any(digits == n or digits.endswith(n[-10:])
                                    for n in self.test_numbers)

    def has_keyword(self, text: str) -> bool:
        said = _plain(text)
        return bool(said) and any(re.search(rf"(?<!\w){re.escape(_plain(k))}(?!\w)", said)
                                  for k in self.keywords)

    def is_keyword(self, text: str) -> bool:
        said = _plain(text)
        return bool(said) and any(said == _plain(k) for k in self.keywords)

    def deliveries_for(self, plan: str | None, chosen: int | None = None) -> int:
        """How many deliveries a cycle of `plan` has."""
        if plan == "fortnightly":
            return self.fortnightly_deliveries
        if plan == "monthly":
            return chosen if chosen in self.monthly_deliveries else self.monthly_deliveries[0]
        return 1


def _plain(text: str | None) -> str:
    """Lower case, "&" as "and", punctuation gone: "Sweet & Snacks" and "sweet
    and snacks!" read alike."""
    text = (text or "").lower().replace("&", " and ")
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


_cache: tenants.PerTenant[list] = tenants.PerTenant(lambda: [0.0, None])


def parse(raw: str | None) -> SnacksConfig:
    try:
        data = json.loads(raw) if (raw or "").strip() else {}
        return SnacksConfig.model_validate(data if isinstance(data, dict) else {})
    except (ValueError, ValidationError):
        return SnacksConfig()


async def load(session: AsyncSession, *, fresh: bool = False) -> SnacksConfig:
    cached = _cache.get()
    if cached[1] is not None and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()
    cfg = parse(row.value if row else None)
    _cache.set([time.monotonic(), cfg])
    return cfg


async def save(session: AsyncSession, data: dict, actor: str) -> SnacksConfig:
    try:
        cfg = SnacksConfig.model_validate(data)
    except ValidationError as exc:
        raise SnacksConfigError(readable(exc)) from None
    if cfg.send_until_hour <= cfg.send_from_hour:
        raise SnacksConfigError("Sending hours: 'until' must be later than 'from' (24-hour "
                                "clock: 9 to 21 is 9 AM to 9 PM).")
    if cfg.cutoff_days_before >= cfg.review_days_before:
        raise SnacksConfigError("The review reminder must go before the cutoff: make its days "
                                "before the delivery more than the cutoff's.")
    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()
    if row is None:
        row = AppSetting(key=KEY, is_secret=False)
        session.add(row)
    row.value = cfg.model_dump_json()
    row.updated_by = actor
    await session.flush()
    clear_cache()
    return cfg


def clear_cache() -> None:
    _cache.clear()


def readable(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        where = ".".join(str(p) for p in error.get("loc", ()) if p != "__root__")
        message = str(error.get("msg", "")).removeprefix("Value error, ")
        parts.append(f"{where.replace('_', ' ')}: {message}" if where else message)
    return "; ".join(parts)
