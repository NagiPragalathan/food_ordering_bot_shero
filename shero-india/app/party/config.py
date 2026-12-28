"""Party Orders' settings, as one validated setting (PARTY_CONFIG) saved from
its admin page, in the business's own database.

Off until switched on. Then either Test (only the listed numbers get the
party journey, everyone else is untouched) or Live.

Read on every WhatsApp message, so it is cached for CACHE_SECONDS per
business (a save clears the cache at once).
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.db.models import AppSetting
from app.party import wa_templates

KEY = "PARTY_CONFIG"
CACHE_SECONDS = 30

OFF, TEST, LIVE = "off", "test", "live"
MODES = {OFF: "Off: Party Orders answers nobody", TEST: "Test: only the test numbers below",
         LIVE: "Live: everyone"}

DEFAULT_EVENT_TYPES = ["Birthday", "Wedding", "Housewarming", "Corporate event",
                       "Festival / Pooja", "Family get-together", "Other"]

# The follow-ups when a customer goes quiet at a stage (content.NUDGE_STAGES):
# hours after their last move for each reminder, then hours until an
# executive takes over. From the retargeting table in the flow.
DEFAULT_NUDGE_HOURS: dict[str, list[float]] = {
    "start": [1, 24],
    "details": [1, 24], "location": [2, 24], "menu": [6, 24], "cart": [3, 24],
    "quote": [4, 24], "payment": [1, 12],
}
DEFAULT_ESCALATE_HOURS: dict[str, float] = {
    "start": 26,
    "details": 26, "location": 24, "menu": 48, "cart": 48, "quote": 48, "payment": 24,
}
# After WhatsApp's 24-hour window (wa_templates.py): the approved template a
# stage's reminder 1, 2... sends instead of the bot's own message; the Later
# check-in's; and each update's after payment. "" sends nothing then.
_CHECK_IN = ["dst_rnr_1", "dst_rnr_2"]
DEFAULT_NUDGE_TEMPLATES: dict[str, list[str]] = {
    "start": list(_CHECK_IN),
    "details": list(_CHECK_IN), "location": list(_CHECK_IN), "menu": list(_CHECK_IN),
    "cart": list(_CHECK_IN), "quote": ["dst_quotation_party", "dst_quotation_followup"],
    "payment": ["smo_payment_retry", "smo_payment_retry"],
}
DEFAULT_LATER_TEMPLATE = "dst_rnr_1"
DEFAULT_UPDATE_TEMPLATES: dict[str, str] = {
    "paid": "dst_order_confirmed", "allocated": "", "preparing": "",
    "packed": "dst_order_food_ready", "dispatched": "dst_order_out_for_delivery",
    "delivered": "dst_order_delivered",
}


# How a keyword matches a message, as SMO's trigger keywords (shero-us
# services/reply_triggers.MATCHES): the whole message, its words anywhere, or
# its first words. Shown on the Settings page in this order.
EXACT, CONTAINS, STARTS = "exact", "contains", "starts"
KEYWORD_MATCHES = {EXACT: "Exact message", CONTAINS: "Contains the word", STARTS: "Starts with"}


def keyword_words(text: str) -> str:
    """Lower-case words only: "Party Order!" and " party  order " agree."""
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())


class PartyConfigError(ValueError):
    pass


def month_key(text) -> str:
    """A month as "YYYY-MM" (the ad spend's key); ValueError for anything else."""
    text = str(text or "").strip()[:7]
    try:
        return datetime.strptime(text, "%Y-%m").strftime("%Y-%m")
    except ValueError:
        raise ValueError(f"{text!r} is not a month (YYYY-MM)") from None


class PartyConfig(BaseModel):
    mode: Literal["off", "test", "live"] = OFF
    test_numbers: list[str] = Field(default_factory=list)
    # Test mode only: the test numbers pay with a test payment (nobody is
    # charged). Live mode always takes real payments.
    test_payments: bool = True
    # A message that is one of these, or contains one as whole words, starts
    # the party journey.
    keywords: list[str] = Field(default_factory=lambda: ["party order", "party orders",
                                                         "party"])
    # Each keyword's match (KEYWORD_MATCHES), by its words (keyword_words).
    # A keyword not here is CONTAINS, as every keyword was before 21 Dec 2026.
    keyword_match: dict[str, str] = Field(default_factory=dict)

    # The questions on WhatsApp before the link. The name is always asked.
    ask_email: bool = False
    # "Shall we plan your event?": Yes, Proceed (typed "later" / "no" work too).
    ask_proceed: bool = True
    # Its Later and No buttons too (the owner's flow image, 19 Dec 2026); off:
    # Yes, Proceed only (Anand, 18 Dec 2026).
    proceed_choices: bool = True
    # Who owns a Later follow-up (the flow image: "schedule retargeting &
    # assign owner"): this executive's name goes on the order when they pick
    # a day. Empty: nobody by name; the team still sees it on the Later list.
    later_owner: str = Field(default="", max_length=120)

    # The party page.
    event_types: list[str] = Field(default_factory=lambda: list(DEFAULT_EVENT_TYPES))
    # An event sooner than this many days goes to an executive (urgent).
    min_lead_days: int = Field(default=2, ge=0, le=60)
    max_days_ahead: int = Field(default=365, ge=7, le=730)
    # The most of one dish the page accepts at all.
    max_item_quantity: int = Field(default=5000, ge=10, le=100000)
    # Fewer guests than this: the page shows min_guests_note in a popup and
    # does not go on ("" = the standard note, see min_guests_text()).
    min_guests: int = Field(default=10, ge=1, le=10000)
    min_guests_note: str = Field(default="", max_length=400)
    # Notice needed before a session is served (app/party/sessions.py): this
    # many hours for daytime, and notice_hours_night for a serving between
    # night_from and night_until ("21:00" to "06:00": 9 PM to 6 AM).
    notice_hours_day: int = Field(default=8, ge=0, le=720)
    notice_hours_night: int = Field(default=12, ge=0, le=720)
    night_from: str = "21:00"
    night_until: str = "06:00"
    # The page offers more than one meal session (breakfast, lunch...).
    multi_sessions: bool = True
    # Which cuisines are on the party menu (their slugs). Empty: all of them.
    cuisines: list[str] = Field(default_factory=list)

    # Bulk order qualification: reaching any one of these sends the order to
    # an executive for review and a quote. 0 switches that limit off.
    bulk_item_quantity: int = Field(default=100, ge=0, le=100000)
    bulk_total_quantity: int = Field(default=300, ge=0, le=1000000)
    bulk_guest_count: int = Field(default=100, ge=0, le=100000)
    bulk_cart_value: Decimal = Field(default=Decimal("25000"), ge=0, le=Decimal("100000000"))
    bulk_on_customisation: bool = True

    # A standard order's delivery charge (free above an amount; 0 = never free).
    delivery_charge: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("100000"))
    free_delivery_above: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("100000000"))
    # How long Pay Now stays open.
    payment_link_hours: int = Field(default=24, ge=1, le=168)

    # WhatsApp numbers told when an order needs an executive, or is paid.
    team_numbers: list[str] = Field(default_factory=list)

    # Follow-ups go out only between these hours, in this timezone.
    timezone: str = "Asia/Kolkata"
    send_from_hour: int = Field(default=9, ge=0, le=23)
    send_until_hour: int = Field(default=21, ge=1, le=24)
    nudges_on: bool = True
    # A stage's reminders switched off on the Nudges tab (its On switch), by
    # NUDGE_RULES key: its waits stay saved, and the hand-over to an
    # executive still happens on time.
    nudges_off: list[str] = Field(default_factory=list)
    nudge_hours: dict[str, list[float]] = Field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_NUDGE_HOURS.items()})
    escalate_hours: dict[str, float] = Field(
        default_factory=lambda: dict(DEFAULT_ESCALATE_HOURS))
    # Once WhatsApp's 24 hours are over, the approved templates that go
    # instead (the Nudges tab; DEFAULT_NUDGE_TEMPLATES).
    nudge_templates: dict[str, list[str]] = Field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_NUDGE_TEMPLATES.items()})
    later_template: str = DEFAULT_LATER_TEMPLATE
    update_templates: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_UPDATE_TEMPLATES))

    # Shiprocket riders (app/party/delivery.py): the packed order's weight a
    # booking starts from, in kg; the team can change it on each booking.
    delivery_weight_kg: float = Field(default=10.0, gt=0, le=20)

    # The bot's own wording, edited on the admin page: {key: text}. A key
    # that is not here says app/party/content.py's default.
    texts: dict[str, str] = Field(default_factory=dict)

    # Google Ads spend, typed in by an admin for each month: {"2026-12": 150000}.
    # Shown only while Google Ads is not connected (services/google_ads.py) or
    # does not answer.
    # Admins only: never shown to an executive (admin.py).
    ad_spend: dict[str, Decimal] = Field(default_factory=dict)

    # The Dashboard's targets, Party Orders' own: each month's paid orders and
    # revenue ({"2026-12": {"orders": 40, "revenue": 500000}}, either one
    # optional), and the standing % for new customer conversion and repeat
    # rate. None: no target is set, and the cards say so.
    targets: dict[str, dict[str, Decimal | None]] = Field(default_factory=dict)
    target_conversion: Decimal | None = Field(default=None, ge=0, le=100)
    target_repeat: Decimal | None = Field(default=None, ge=0, le=100)

    @field_validator("targets", mode="before")
    @classmethod
    def _targets(cls, value):
        found = {}
        for month, figures in (value or {}).items():
            row = {}
            for key in ("orders", "revenue"):
                raw = (figures or {}).get(key)
                if raw in (None, ""):
                    continue
                amount = Decimal(str(raw))
                if not amount.is_finite() or amount < 0:
                    raise ValueError("a target cannot be negative")
                if key == "orders" and amount != amount.to_integral_value():
                    raise ValueError("an orders target is a whole number")
                if amount > 0:
                    row[key] = amount
            if row:
                found[month_key(month)] = row
        return found

    @field_validator("ad_spend", mode="before")
    @classmethod
    def _ad_spend(cls, value):
        found = {}
        for month, amount in (value or {}).items():
            amount = Decimal(str(amount))
            if amount < 0:
                raise ValueError("ad spend cannot be negative")
            if amount > 0:
                found[month_key(month)] = amount
        return found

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
                # An Indian mobile typed without its code: WhatsApp needs 91 in
                # front, or the alert goes nowhere.
                digits = "91" + digits
            if digits not in found:
                found.append(digits)
        return found

    @field_validator("keywords", "event_types", "cuisines", mode="before")
    @classmethod
    def _words(cls, value):
        items = re.split(r"[,\n]", value) if isinstance(value, str) else (value or [])
        found = []
        for item in items:
            word = " ".join(str(item).split()).strip()
            if word and word.lower() not in [f.lower() for f in found]:
                found.append(word[:60])
        return found

    @field_validator("keyword_match", mode="before")
    @classmethod
    def _matches(cls, value):
        if not isinstance(value, dict):
            return {}
        return {keyword_words(str(k)): str(v) for k, v in value.items()
                if keyword_words(str(k)) and v in KEYWORD_MATCHES and v != CONTAINS}

    @field_validator("keywords")
    @classmethod
    def _need_keyword(cls, value):
        if not value:
            raise ValueError("keep at least one keyword, or nobody can start a party order")
        return value

    @field_validator("event_types")
    @classmethod
    def _need_event_type(cls, value):
        return value or list(DEFAULT_EVENT_TYPES)

    @field_validator("night_from", "night_until", mode="before")
    @classmethod
    def _clock(cls, value):
        text = str(value or "").strip()
        parts = text.split(":")
        try:
            hour, minute = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        except ValueError:
            raise ValueError(f"{text!r} is not a time (HH:MM)") from None
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError(f"{text!r} is not a time (HH:MM)")
        return f"{hour:02d}:{minute:02d}"

    @field_validator("nudge_hours", mode="before")
    @classmethod
    def _nudge_hours(cls, value):
        found = {k: list(v) for k, v in DEFAULT_NUDGE_HOURS.items()}
        for key, raw in (value or {}).items():
            if key not in DEFAULT_NUDGE_HOURS:
                continue
            items = re.split(r"[,\s]+", raw) if isinstance(raw, str) else (raw or [])
            hours = [float(x) for x in items if str(x).strip()]
            if any(h <= 0 for h in hours):
                raise ValueError("each reminder's wait must be more than 0 hours")
            if hours != sorted(hours) or len(hours) > 4:
                raise ValueError("list up to 4 waits, from shortest to longest")
            found[key] = hours
        return found

    @field_validator("nudges_off", mode="before")
    @classmethod
    def _nudges_off(cls, value):
        keys = value if isinstance(value, (list, tuple, set)) else []
        return [key for key in DEFAULT_NUDGE_HOURS if key in {str(k) for k in keys}]

    @field_validator("escalate_hours", mode="before")
    @classmethod
    def _escalate_hours(cls, value):
        found = dict(DEFAULT_ESCALATE_HOURS)
        for key, raw in (value or {}).items():
            if key in DEFAULT_ESCALATE_HOURS and str(raw).strip() != "":
                hours = float(raw)
                if hours < 0:
                    raise ValueError("the wait before an executive takes over cannot be negative")
                found[key] = hours
        return found

    @field_validator("nudge_templates", mode="before")
    @classmethod
    def _nudge_templates(cls, value):
        found = {k: list(v) for k, v in DEFAULT_NUDGE_TEMPLATES.items()}
        for key, raw in (value or {}).items():
            if key not in DEFAULT_NUDGE_TEMPLATES:
                continue
            names = [str(n).strip() for n in (raw if isinstance(raw, list) else [raw])]
            if len(names) > 4:
                raise ValueError("up to 4 templates per stage")
            for name in names:
                if not wa_templates.fits(name, key):
                    raise ValueError(f"{name} is not a template for {key}")
            found[key] = names
        return found

    @field_validator("later_template", mode="before")
    @classmethod
    def _later_template(cls, value):
        name = str(value or "").strip()
        if not wa_templates.fits(name, wa_templates.LATER):
            raise ValueError(f"{name} is not a template for the Later check-in")
        return name

    @field_validator("update_templates", mode="before")
    @classmethod
    def _update_templates(cls, value):
        found = dict(DEFAULT_UPDATE_TEMPLATES)
        for key, raw in (value or {}).items():
            if key not in DEFAULT_UPDATE_TEMPLATES:
                continue
            name = str(raw or "").strip()
            if not wa_templates.fits(name, key):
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
        except Exception:  # noqa: BLE001 - any unknown name
            raise ValueError(f"{value!r} is not a timezone, such as Asia/Kolkata") from None
        return value

    # --- reading it -------------------------------------------------------------
    @property
    def is_on(self) -> bool:
        return self.mode != OFF

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def min_guests_text(self) -> str:
        """The popup for fewer guests than min_guests: the team's own words
        ({min} is the number), or the standard ones."""
        note = " ".join((self.min_guests_note or "").split())
        if not note:
            note = ("Party orders are for {min} guests or more. For a smaller group, "
                    "order a single meal from us on WhatsApp.")
        return note.replace("{min}", str(self.min_guests))

    def reminds(self, key: str) -> bool:
        """Do stage rule `key`'s reminders go (Nudges on, its switch on)?"""
        return self.nudges_on and key not in self.nudges_off

    def template_for(self, key: str, which: int) -> str:
        """The template reminder `which` (1, 2...) of stage rule `key` sends
        after WhatsApp's 24 hours: its own, or the last one listed."""
        names = self.nudge_templates.get(key) or []
        return names[min(which, len(names)) - 1] if names else ""

    def answers(self, number: str) -> bool:
        """Does Party Orders run for this number (test mode: listed ones only)?"""
        if self.mode == LIVE:
            return True
        if self.mode == TEST:
            return self.is_test_number(number)
        return False

    def is_test_number(self, number: str) -> bool:
        digits = "".join(ch for ch in number or "" if ch.isdigit())
        return bool(digits) and any(digits == n or digits.endswith(n[-10:])
                                    for n in self.test_numbers)

    def match_of(self, keyword: str) -> str:
        return self.keyword_match.get(keyword_words(keyword), CONTAINS)

    @property
    def keyword_rows(self) -> list[tuple[str, str]]:
        """(keyword, match) for the Settings page."""
        return [(k, self.match_of(k)) for k in self.keywords]

    def has_keyword(self, text: str) -> bool:
        """A keyword matches the message, each by its own match: the whole
        message (Exact), its words anywhere (Contains) or its first words
        (Starts with). Capitals, punctuation and emoji are ignored."""
        said = keyword_words(text)
        if not said:
            return False
        for k in self.keywords:
            word, how = keyword_words(k), self.match_of(k)
            if not word:
                continue
            if how == EXACT and said == word:
                return True
            if how == STARTS and (said == word or said.startswith(word + " ")):
                return True
            if how == CONTAINS and f" {word} " in f" {said} ":
                return True
        return False

    def is_keyword(self, text: str) -> bool:
        """The message is a keyword and nothing else ("Party Order"), not a
        sentence that happens to hold one ("the party was great")."""
        said = keyword_words(text)
        return bool(said) and any(said == keyword_words(k) for k in self.keywords)


_cache: tenants.PerTenant[list] = tenants.PerTenant(lambda: [0.0, None])


def parse(raw: str | None) -> PartyConfig:
    """The stored JSON as a config; defaults when nothing readable is saved."""
    try:
        data = json.loads(raw) if (raw or "").strip() else {}
        return PartyConfig.model_validate(data if isinstance(data, dict) else {})
    except (ValueError, ValidationError):
        return PartyConfig()


async def load(session: AsyncSession, *, fresh: bool = False) -> PartyConfig:
    cached = _cache.get()
    if cached[1] is not None and not fresh and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    row = (await session.execute(
        select(AppSetting).where(AppSetting.key == KEY))).scalar_one_or_none()
    cfg = parse(row.value if row else None)
    _cache.set([time.monotonic(), cfg])
    return cfg


async def save(session: AsyncSession, data: dict, actor: str) -> PartyConfig:
    try:
        cfg = PartyConfig.model_validate(data)
    except ValidationError as exc:
        raise PartyConfigError(readable(exc)) from None
    if cfg.send_until_hour <= cfg.send_from_hour:
        # "From 9 until 9" (or 21 to 9) is never true: no follow-up would go.
        raise PartyConfigError(
            "Sending hours: 'until' must be later than 'from', on the 24-hour clock "
            "(9 to 21 is 9 AM to 9 PM).")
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
