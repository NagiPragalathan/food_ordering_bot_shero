"""The shero.us website's orders, read from its Orders API, and their check
against this bot's own SMO US orders.

The website keeps its own orders (Admin -> Order Management). Its read-only
Orders API (edge function orders-api, v1.0.0) gives the same cards for a date
range: completed (delivered or picked up), cancelled and open orders, test
orders and staff phones already left out. Three channels: website (orders
placed on shero.us), smo (its copy of the orders this bot takes, pulled from
our integration API: smo_orders) and party.

Three uses:
- summary(): the "Website orders" card group on the SMO US dashboard. Only
  the website channel: smo is this bot's own orders (already the dashboard's
  figures) and party has its own dashboard.
- api_get(): the connector's website_* tools pass through to the API.
- reconcile(): our SMO US orders beside the website's smo copy, order by
  order, listing every order one side lacks or where the two disagree.

The API's days are US Eastern and it counts a completed order on its
delivery day, not the day it was paid: its figures sit beside the bot's,
never added into them. It answers at most 93 days at a time; a longer range
is asked in parts. "All time" has no first day, so the card asks for a range.

Set SHERO_ORDERS_API_KEY (scope orders:read) in Shero US's .env. Empty: no
card, and the tools say it is not set. Nothing here can break the
dashboard: any failure comes back as an error message, never an exception.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from app.core import tenants
from app.core.config import is_unset, settings
from app.core.logging import get_logger
from app.sft import periods

log = get_logger(__name__)

TIMEOUT = httpx.Timeout(20.0, connect=5.0)
MAX_DAYS = 93            # the API's longest range
PAGE = 500               # the API's largest page
MAX_PAGES = 40
CACHE_SECONDS = 300      # the API allows 60 requests a minute per key
API_TZ = ZoneInfo("America/New_York")

_cache: dict[tuple, tuple[float, "Website"]] = {}


class ApiError(Exception):
    pass


# The API's own error codes, said the way the team would act on them.
_MEANING = {
    "missing_api_key": "No Orders API key is set (SHERO_ORDERS_API_KEY).",
    "invalid_api_key": "The Orders API key was refused: wrong, or turned off. Ask Shero tech for a new one.",
    "missing_scope": "The Orders API key cannot read orders (it needs orders:read).",
    "rate_limited": "The Orders API is busy (more than 60 asks a minute). Try again in a minute.",
}


def _key() -> str:
    with tenants.use(tenants.US):
        return (settings.shero_orders_api_key or "").strip()


def _base() -> str:
    with tenants.use(tenants.US):
        return (settings.shero_orders_api_url or "").rstrip("/")


def configured() -> bool:
    return not is_unset(_key())


def enabled() -> bool:
    """The dashboard card: Shero US only (India has no website), once the key is set."""
    return tenants.current().key == tenants.US.key and configured()


async def _get(client: httpx.AsyncClient, path: str, params: dict) -> dict:
    query = {k: v for k, v in params.items() if v is not None and v != ""}
    res = await client.get(_base() + path, params=query,
                           headers={"Authorization": f"Bearer {_key()}"})
    if res.status_code != 200:
        code = ""
        try:
            code = (res.json().get("error") or {}).get("code") or ""
        except (ValueError, AttributeError):
            pass
        raise ApiError(_MEANING.get(code) or f"The website's Orders API answered {res.status_code}"
                       + (f" ({code})." if code else "."))
    body = res.json()
    if not isinstance(body, dict):
        raise ValueError("not an object")
    return body


async def api_get(path: str, **params) -> dict:
    """One GET on the Orders API, its answer or {"error": ...}: for the connector."""
    if not configured():
        return {"error": "The website's Orders API is not connected yet (SHERO_ORDERS_API_KEY is not set)."}
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            return await _get(client, path, params)
    except ApiError as exc:
        return {"error": str(exc)}
    except (httpx.HTTPError, ValueError) as exc:
        return {"error": f"The website's Orders API could not be reached: {type(exc).__name__}"}


def chunks(first: date, last: date) -> list[tuple[date, date]]:
    """[first, last] in parts of at most MAX_DAYS days."""
    out = []
    start = first
    while start <= last:
        end = min(start + timedelta(days=MAX_DAYS - 1), last)
        out.append((start, end))
        start = end + timedelta(days=1)
    return out


async def all_orders(first: date, last: date, channel: str) -> list[dict]:
    """Every order of the channel counted on [first, last] (Eastern days), all
    pages of every 93-day part. Raises ApiError / httpx.HTTPError."""
    rows: list[dict] = []
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for start, end in chunks(first, last):
            offset = 0
            for _ in range(MAX_PAGES):
                body = await _get(client, "/v1/orders",
                                  {"from": start.isoformat(), "to": end.isoformat(),
                                   "channel": channel, "limit": PAGE, "offset": offset})
                page = body.get("orders") or []
                rows.extend(page)
                if not body.get("has_more") or not page:
                    break
                offset += len(page)
            else:
                raise ApiError(f"More than {MAX_PAGES * PAGE} orders in {start}..{end}: ask a shorter range.")
    return rows


# --- The dashboard card --------------------------------------------------------------

@dataclass
class Bucket:
    orders: int = 0
    items: int = 0
    mrp: Decimal = Decimal("0")
    discount: Decimal = Decimal("0")
    total_paid: Decimal = Decimal("0")

    def add(self, raw: dict | None) -> None:
        raw = raw or {}
        self.orders += int(raw.get("orders") or 0)
        self.items += int(raw.get("items") or 0)
        self.mrp += money(raw.get("mrp"))
        self.discount += money(raw.get("discount"))
        self.total_paid += money(raw.get("total_paid"))


@dataclass
class Website:
    completed: Bucket = field(default_factory=Bucket)
    cancelled: Bucket = field(default_factory=Bucket)
    open_orders: int = 0
    first: date | None = None
    last: date | None = None
    # Nothing to show yet: "All time" or a range with no first day.
    needs_range: bool = False
    error: str | None = None
    as_of: datetime | None = None

    @property
    def average(self) -> Decimal | None:
        return self.completed.total_paid / self.completed.orders if self.completed.orders else None


def days_for(rng: periods.Range, today: date | None = None) -> tuple[date, date] | None:
    """The dashboard range as the API's days (both included), or None when it
    has no first day ("All time", "Until ...")."""
    if rng.first is None:
        return None
    last = rng.last or today or datetime.now(ZoneInfo(settings.report_timezone)).date()
    return rng.first, last


async def summary(rng: periods.Range, *, fresh: bool = False) -> Website | None:
    """The website channel's completed / cancelled / open orders for the range.
    None when the card is not set up for this business."""
    if not enabled():
        return None
    days = days_for(rng)
    if days is None:
        return Website(needs_range=True)
    first, last = days
    key = (first, last)
    hit = _cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]

    result = Website(first=first, last=last, as_of=datetime.now(timezone.utc))
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            for start, end in chunks(first, last):
                body = await _get(client, "/v1/summary",
                                  {"from": start.isoformat(), "to": end.isoformat(),
                                   "channel": "website"})
                result.completed.add(body.get("completed"))
                result.cancelled.add(body.get("cancelled"))
                result.open_orders += int(body.get("open_orders") or 0)
    except ApiError as exc:
        log.warning("website_orders_failed", problem=str(exc))
        return Website(first=first, last=last, error=str(exc))
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("website_orders_failed", problem=type(exc).__name__)
        return Website(first=first, last=last,
                       error="The website's Orders API did not answer. Try again shortly.")
    _cache[key] = (time.monotonic(), result)
    return result


# --- Ours against theirs --------------------------------------------------------------

# Our order stage -> the website's bucket for the same order.
_BUCKET = {
    "Delivered": "completed",
    "Cancelled": "cancelled",
    "Refunded": "cancelled",
}
# Days either side of the range read from both systems: an order counted on
# its delivery day by one side and its paid day by the other still pairs up.
MARGIN_DAYS = 7
CENT = Decimal("0.01")


def bucket_of(stage: str) -> str:
    return _BUCKET.get(stage, "open")


def money(value) -> Decimal:
    try:
        return Decimal(str(value)) if value is not None else Decimal("0")
    except ArithmeticError:
        return Decimal("0")


def eastern_day(moment: datetime | None) -> date | None:
    return moment.astimezone(API_TZ).date() if moment else None


@dataclass
class Ours:
    """One of our orders, as reconcile() compares it."""
    order_number: str
    stage: str
    total: Decimal
    paid_at: datetime | None
    created_at: datetime
    slot_starts_at: datetime | None
    phone_last4: str
    marked_test: bool = False
    # Never paid (link sent, expired, failed): the website should not count it.
    paid: bool = True
    # Paid on the test payment page: nobody was charged.
    test_payment: bool = False

    @property
    def test(self) -> bool:
        return self.marked_test or self.test_payment

    @property
    def counted_on(self) -> date | None:
        """The day the website's rules count it on: a completed order on its
        delivery day, any other on the day it was placed."""
        if bucket_of(self.stage) == "completed":
            return eastern_day(self.slot_starts_at or self.paid_at or self.created_at)
        return eastern_day(self.created_at)


def compare(ours: list[Ours], theirs: list[dict], first: date, last: date) -> dict:
    """Pair the two lists by order number and say what differs. Only orders
    that either side counts on [first, last] are reported."""
    in_range = lambda d: d is not None and first <= d <= last  # noqa: E731
    mine = {o.order_number.strip().upper(): o for o in ours}
    web = {str(t.get("id") or "").strip().upper(): t for t in theirs}
    only_ours, only_theirs, differ = [], [], []
    matched = 0

    for number, o in sorted(mine.items()):
        t = web.get(number)
        their_day = date.fromisoformat(t["counted_on"]) if t and t.get("counted_on") else None
        if not (in_range(o.counted_on) or in_range(their_day)):
            continue
        if t is None:
            if o.test or not o.paid:
                continue          # test or never paid: the website rightly leaves it out
            only_ours.append({"order": o.order_number, "stage": o.stage, "total": str(o.total),
                              "counted_on": o.counted_on.isoformat() if o.counted_on else None})
            continue
        matched += 1
        problems = []
        if not o.paid:
            problems.append(f"never paid (ours: {o.stage}), the website counts it as "
                            f"{t.get('bucket')} {money(t.get('total')).quantize(CENT)}")
        elif o.test:
            problems.append("a test order (nobody charged), the website counts it")
        if o.paid and bucket_of(o.stage) != t.get("bucket"):
            problems.append(f"status: ours {o.stage} ({bucket_of(o.stage)}), "
                            f"website {t.get('status')} ({t.get('bucket')})")
        their_total = money(t.get("total")).quantize(CENT)
        if o.total.quantize(CENT) != their_total:
            problems.append(f"total: ours {o.total.quantize(CENT)}, website {their_total}")
        if o.counted_on and their_day and o.counted_on != their_day:
            problems.append(f"day: ours {o.counted_on}, website {their_day}")
        phone = str((t.get("customer") or {}).get("phone") or "")
        if o.phone_last4 and phone and not phone.endswith(o.phone_last4):
            problems.append("customer phone differs")
        if problems:
            differ.append({"order": o.order_number, "problems": problems})

    for number, t in sorted(web.items()):
        if number in mine or not number:
            continue
        day = date.fromisoformat(t["counted_on"]) if t.get("counted_on") else None
        if in_range(day):
            only_theirs.append({"order": t.get("id"), "status": t.get("status"),
                                "total": t.get("total"), "counted_on": t.get("counted_on")})

    return {"range": {"from": first.isoformat(), "to": last.isoformat(), "days": "US Eastern"},
            "matched": matched, "matched_clean": matched - len(differ),
            "only_ours": only_ours, "only_website": only_theirs, "differ": differ}


async def our_orders(session, first: date, last: date) -> list[Ours]:
    """Our SMO US orders that could be counted on [first, last], a week
    either side: paid or not, so an unpaid order the website counts is named
    as such, not as one we lack."""
    from sqlalchemy import or_, select

    from app.db.models import Customer, Order
    from app.services import payments

    start = datetime.combine(first - timedelta(days=MARGIN_DAYS), datetime.min.time(), API_TZ)
    end = datetime.combine(last + timedelta(days=MARGIN_DAYS + 1), datetime.min.time(), API_TZ)
    rows = (await session.execute(
        select(Order, Customer.whatsapp_number)
        .join(Customer, Customer.id == Order.customer_id)
        .where(or_(Order.created_at.between(start, end), Order.paid_at.between(start, end)))
    )).all()
    out = []
    for order, phone in rows:
        digits = "".join(ch for ch in (order.contact_number or phone or "") if ch.isdigit())
        out.append(Ours(order_number=order.order_number, stage=str(order.stage),
                        total=Decimal(order.total or 0), paid_at=order.paid_at,
                        created_at=order.created_at, slot_starts_at=order.slot_starts_at,
                        phone_last4=digits[-4:], marked_test=bool(order.marked_test),
                        paid=order.paid_at is not None,
                        test_payment=payments.is_test_payment(order)))
    return out


async def reconcile(session, first: date, last: date) -> dict:
    """Our SMO US orders against the website's smo channel for [first, last]
    (Eastern days): matched, only ours, only the website's, and every order
    where status, total, day or customer differ."""
    if not configured():
        return {"error": "The website's Orders API is not connected yet (SHERO_ORDERS_API_KEY is not set)."}
    try:
        theirs = await all_orders(first - timedelta(days=MARGIN_DAYS),
                                  last + timedelta(days=MARGIN_DAYS), "smo")
    except ApiError as exc:
        return {"error": str(exc)}
    except (httpx.HTTPError, ValueError) as exc:
        return {"error": f"The website's Orders API could not be reached: {type(exc).__name__}"}
    with tenants.use(tenants.US):
        ours = await our_orders(session, first, last)
    return compare(ours, theirs, first, last)
