"""Delivery slots (spec step 13).

Slots are generated from each outlet's operating hours - the spec requires
that "only slots within operating hours are returned" - then persisted so
capacity can be tracked.

A slot is *held* the moment the customer picks it and only becomes *booked*
when Stripe confirms payment. Holds expire with the payment link, which is
what frees the window again for somebody else.

Orders for now (INSTANT_ORDERS, DST India): the window under way when the
food would arrive - INSTANT_LEAD_MINUTES after ordering - is offered as "Now",
along with every later window. Otherwise (Shero US) the earliest window
starts SLOT_MIN_LEAD_HOURS (24) after ordering.

Concurrency: reservation uses a single conditional UPDATE
(`reserved_count < capacity`) so two customers paying simultaneously can never
oversell the same window. A read-then-write in Python would race.
"""

from __future__ import annotations

import math
import re
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import IntegrationError, NoSlotsAvailableError
from app.core.logging import get_logger
from app.db.models import DeliverySlot, Order, Outlet, SlotHold, SlotHoldStatus

log = get_logger(__name__)

WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# How many days of slots to offer, counted from the earliest bookable time.
DEFAULT_DAYS_AHEAD = 3


# Whether the cart being checked out holds a dish that is cooked to order
# (a menu tab named in PREORDER_CUISINES). Set once per request from the cart
# (`for_cart`), so every rule below reads the same answer.
_cooked_to_order: ContextVar[bool] = ContextVar("slots_cooked_to_order", default=False)
# Whether that cart holds a dish delivered at set times only (a tab named in
# FIXED_SLOT_CUISINES, while FIXED_SLOTS names the times). Set by `for_cart`.
_fixed_times: ContextVar[bool] = ContextVar("slots_fixed_times", default=False)


def _tab_slugs(text: str | None) -> set[str]:
    """Menu tab names or slugs, comma-separated, as slugs."""
    return {re.sub(r"[^a-z0-9]+", "-", part.lower()).strip("-")
            for part in (text or "").split(",") if part.strip()}


def preorder_tabs() -> set[str]:
    """The menu tabs whose dishes need the day's notice even where orders are
    taken for now, as slugs: PREORDER_CUISINES, names or slugs, comma-separated."""
    return _tab_slugs(settings.preorder_cuisines)


def fixed_time_tabs() -> set[str]:
    """The menu tabs delivered only at the FIXED_SLOTS times, as slugs."""
    return _tab_slugs(settings.fixed_slot_cuisines)


_WINDOW = re.compile(r"^(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})$")
_WINDOW_EXAMPLE = "e.g. 11:00-13:00, 17:00-19:00"


def parse_windows(text: str | None) -> list[tuple[time, time]]:
    """FIXED_SLOTS as (start, end) times of day, in order: "11:00-13:00,
    17:00-19:00". Raises ValueError, with a message for the Settings page,
    on anything else (a window must end later the same day)."""
    windows: set[tuple[time, time]] = set()
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        match = _WINDOW.match(part)
        try:
            if match is None:
                raise ValueError
            h1, m1, h2, m2 = (int(g) for g in match.groups())
            start, end = time(h1, m1), time(h2, m2)
        except ValueError:
            raise ValueError(
                f'"{part}" is not a delivery time. Write each as start-end on the '
                f"24-hour clock, {_WINDOW_EXAMPLE}.") from None
        if end <= start:
            raise ValueError(
                f'"{part}" ends before it starts. Each delivery time must end '
                f"later the same day, {_WINDOW_EXAMPLE}.")
        windows.add((start, end))
    return sorted(windows)


def fixed_windows() -> list[tuple[time, time]]:
    """The FIXED_SLOTS windows. A value the Settings page would refuse (set
    in .env by hand) counts as none, so the usual slots stay on offer."""
    try:
        return parse_windows(settings.fixed_slots)
    except ValueError:
        log.warning("bad_fixed_slots", value=settings.fixed_slots)
        return []


async def _cart_has_tab(session: AsyncSession, ids: list[str], tabs: set[str]) -> bool:
    """Whether any of these dishes is on one of these menu tabs."""
    if not tabs or not ids:
        return False
    from app.db.models import Category, Cuisine, MenuItem
    return (await session.execute(
        select(MenuItem.id)
        .join(Category, MenuItem.category_id == Category.id)
        .join(Cuisine, Category.cuisine_id == Cuisine.id)
        .where(MenuItem.retailer_id.in_(ids), Cuisine.slug.in_(tabs))
        .limit(1))).first() is not None


async def for_cart(session: AsyncSession, retailer_ids) -> bool:
    """Read the cart once: does it hold a dish from a tab that is cooked to
    order? If so this order follows SLOT_MIN_LEAD_HOURS, with no "Now", and
    the rest of the cart waits with it. Returns that answer.

    Also: does it hold a dish delivered at set times only (FIXED_SLOT_CUISINES,
    once FIXED_SLOTS names the times)? If so only those windows are offered
    (`fixed_times`) - for the whole cart, so a cart mixing such a dish with
    ordinary ones is offered only the set times too."""
    ids = [str(i) for i in retailer_ids if i]
    needs = bool(settings.instant_orders) and await _cart_has_tab(session, ids, preorder_tabs())
    fixed = bool(fixed_windows()) and await _cart_has_tab(session, ids, fixed_time_tabs())
    _cooked_to_order.set(needs)
    _fixed_times.set(fixed)
    return needs


def cooked_to_order() -> bool:
    """Whether this request's cart needs the day's notice (see `for_cart`)."""
    return _cooked_to_order.get()


def fixed_times() -> bool:
    """Whether this request's cart is offered only the FIXED_SLOTS windows."""
    return _fixed_times.get()


def instant() -> bool:
    """Whether this order can be for now: the business takes such orders (DST
    India), nothing in the cart is cooked to order, and nothing is delivered
    at set times only (a set time is booked ahead, never "Now")."""
    return (bool(settings.instant_orders) and not _cooked_to_order.get()
            and not _fixed_times.get())


def lead_in_minutes() -> bool:
    """Whether the lead time is INSTANT_LEAD_MINUTES rather than hours: the
    business takes orders for now and nothing in the cart is cooked to order
    (a set-times cart keeps the minutes; its windows simply start later)."""
    return bool(settings.instant_orders) and not _cooked_to_order.get()


def lead_time() -> timedelta:
    """From ordering to the earliest delivery: INSTANT_LEAD_MINUTES for orders
    for now, else SLOT_MIN_LEAD_HOURS (24 by default - cooked to order)."""
    if lead_in_minutes():
        return timedelta(minutes=settings.instant_lead_minutes)
    return timedelta(hours=settings.slot_min_lead_hours)


def earliest_bookable(now: datetime | None = None) -> datetime:
    """The first moment food ordered `now` can be delivered. For orders for
    now, that moment may fall inside a window (it is then "Now"); otherwise
    no window may start before it."""
    return (now or datetime.now(timezone.utc)) + lead_time()


def is_bookable(starts_at: datetime, ends_at: datetime, now: datetime | None = None) -> bool:
    """Whether a window may still be booked: for orders for now, while it has
    not ended by the time the food could arrive; otherwise only when it
    starts at least the lead time away."""
    earliest = earliest_bookable(now)
    if instant():
        return as_utc(ends_at) > earliest
    return as_utc(starts_at) >= earliest


def is_now(starts_at: datetime, ends_at: datetime, now: datetime | None = None) -> bool:
    """The window under way when food ordered now would arrive: "Now"."""
    if not instant():
        return False
    earliest = earliest_bookable(now)
    return as_utc(starts_at) <= earliest < as_utc(ends_at)


def now_label(tz, now: datetime | None = None) -> str:
    """An order for now, wherever its delivery time is shown (summary,
    payment message, kitchen and team alerts, Orders page): its day, and how
    long it takes. E.g. 'Thu 19 Nov, next 45 min'.

    It reads right inside the approved messages' fixed words ("for the ___
    delivery slot", "keep your ___ delivery slot", "for delivery at ___"), and
    stays true when the customer pays a few minutes later: the kitchen is
    told the moment they pay."""
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    return f"{local.strftime('%a %d %b')}, next {settings.instant_lead_minutes} min"


def now_title() -> str:
    """The short form, for a WhatsApp list row (24 characters at most)."""
    return f"Now (about {settings.instant_lead_minutes} min)"


def _lead_days() -> int:
    """Whole days the lead time spans, so generation reaches far enough."""
    return math.ceil(lead_time() / timedelta(days=1))


def as_utc(value: datetime) -> datetime:
    """Normalise a datetime read back from the database to UTC-aware.

    Postgres returns timezone-aware values for TIMESTAMPTZ columns, but not
    every driver does (SQLite, used in tests, returns naive ones). A naive
    value silently breaks every comparison against `datetime.now(timezone.utc)`,
    so it is pinned to UTC here rather than trusted.
    """
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class SlotOption:
    slot_id: str
    label: str
    starts_at: datetime
    ends_at: datetime
    remaining: int
    # The window under way when food ordered now would arrive (orders for now).
    now: bool = False


# --- public API --------------------------------------------------------------
async def list_available_slots(
    session: AsyncSession,
    outlet: Outlet,
    *,
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    limit: int = 10,
) -> list[SlotOption]:
    """Bookable slots for an outlet, soonest first.

    The spec's "No slots today -> show next available day" falls out
    naturally: the search runs forward across `days_ahead` days and returns
    whatever it finds first.
    """
    if settings.slot_source == "remote":
        # The client's own API decides its windows; FIXED_SLOTS is not applied.
        return await _list_slots_remote(outlet, days_ahead=days_ahead, limit=limit)
    if _fixed_times.get():
        return await _list_fixed_slots(session, outlet, days_ahead=days_ahead, limit=limit)

    # The window starts at the earliest bookable time, so a 24-hour lead
    # still leaves `days_ahead` days of choice rather than eating one.
    await ensure_slots(session, outlet, days_ahead=days_ahead + _lead_days())
    hours = await _pos_hours(session, outlet)
    # The set-times windows are for set-times carts only (none when FIXED_SLOTS is empty).
    set_times_only = _set_times_only(outlet, _outlet_tz(outlet), hours)
    screened = hours is not None or bool(fixed_windows())

    now = datetime.now(timezone.utc)
    earliest = earliest_bookable(now)
    horizon = earliest + timedelta(days=days_ahead)

    result = await session.execute(
        select(DeliverySlot)
        .where(
            DeliverySlot.outlet_id == outlet.id,
            DeliverySlot.is_active.is_(True),
            # Orders for now: the window the food would arrive in, and later
            # ones. Otherwise: windows starting the lead time away.
            (DeliverySlot.ends_at > earliest) if instant() else (DeliverySlot.starts_at >= earliest),
            DeliverySlot.starts_at <= horizon,
            DeliverySlot.reserved_count < DeliverySlot.capacity,
        )
        .order_by(DeliverySlot.starts_at)
        # With the POS's hours, slots made under the kitchen's own are skipped
        # below (and set-times windows), so the limit is applied after.
        .limit(None if screened else limit)
    )
    tz = _outlet_tz(outlet)
    fits = _fitter(outlet, tz, hours)
    options = []
    for slot in result.scalars():
        if not fits(slot) or set_times_only(slot):
            continue
        if len(options) >= limit:
            break
        current = is_now(slot.starts_at, slot.ends_at, now)
        options.append(SlotOption(
            slot_id=str(slot.id),
            label=now_label(tz, now) if current else slot.label(tz),
            starts_at=as_utc(slot.starts_at),
            ends_at=as_utc(slot.ends_at),
            remaining=slot.remaining,
            now=current,
        ))
    return options


async def now_slot(session: AsyncSession, outlet: Outlet) -> DeliverySlot | None:
    """The window an order for now goes in: the one under way when the food
    would arrive, with room left. None when the kitchen cannot deliver now
    (closed, closing, or that window is full) or orders are not taken for now.

    Looked up again at each step, so "Now" chosen a few minutes ago still
    means now, even after the window the page first showed has passed."""
    if not instant() or settings.slot_source == "remote":
        return None
    await ensure_slots(session, outlet, days_ahead=_lead_days())
    earliest = earliest_bookable()
    result = await session.execute(
        select(DeliverySlot)
        .where(
            DeliverySlot.outlet_id == outlet.id,
            DeliverySlot.is_active.is_(True),
            DeliverySlot.starts_at <= earliest,
            DeliverySlot.ends_at > earliest,
            DeliverySlot.reserved_count < DeliverySlot.capacity,
        )
        .order_by(DeliverySlot.starts_at)
    )
    tz, hours = _outlet_tz(outlet), await _pos_hours(session, outlet)
    fits, set_times_only = _fitter(outlet, tz, hours), _set_times_only(outlet, tz, hours)
    return next((slot for slot in result.scalars()
                 if fits(slot) and not set_times_only(slot)), None)


# --- set delivery times (FIXED_SLOTS) ----------------------------------------
def _local_window(starts_at: datetime, ends_at: datetime, tz) -> tuple[time, time] | None:
    """A window's start and end as times of day in the kitchen's zone, or
    None when it does not start and end on the same day."""
    start, end = as_utc(starts_at).astimezone(tz), as_utc(ends_at).astimezone(tz)
    if start.date() != end.date():
        return None
    return start.time(), end.time()


def _is_set_time(slot, tz, windows) -> bool:
    """Whether a slot is one of the FIXED_SLOTS windows."""
    return _local_window(slot.starts_at, slot.ends_at, tz) in set(windows)


def _set_times_only(outlet: Outlet, tz, hours: dict | None):
    """A test: is this slot a set-times window that is not also one of the
    kitchen's usual windows? Such a slot is never offered to an ordinary
    cart. Always no while FIXED_SLOTS is empty."""
    windows = fixed_windows()
    if not windows:
        return lambda slot: False
    usual = _fitter(outlet, tz, hours if hours is not None else (outlet.operating_hours or {}))
    return lambda slot: _is_set_time(slot, tz, windows) and not usual(slot)


def _open_on(week: dict | None, day) -> bool:
    """Whether the kitchen opens at all that day (any hours for its weekday)."""
    return bool((week or {}).get(WEEKDAY_KEYS[day.weekday()]))


async def _list_fixed_slots(session: AsyncSession, outlet: Outlet, *,
                            days_ahead: int, limit: int) -> list[SlotOption]:
    """The FIXED_SLOTS windows for a set-times cart, soonest first: on the
    days the kitchen opens (its own hours, or the POS's), each starting at
    least the lead time away (`is_bookable`), never "Now"."""
    tz, windows = _outlet_tz(outlet), fixed_windows()
    hours = await _pos_hours(session, outlet)
    week = outlet.operating_hours if hours is None else hours
    now = datetime.now(timezone.utc)
    earliest = earliest_bookable(now)
    horizon = earliest + timedelta(days=days_ahead)
    await _ensure_fixed_slots(session, outlet, tz, week, windows, now, horizon)

    result = await session.execute(
        select(DeliverySlot)
        .where(
            DeliverySlot.outlet_id == outlet.id,
            DeliverySlot.is_active.is_(True),
            DeliverySlot.starts_at >= earliest,
            DeliverySlot.starts_at <= horizon,
            DeliverySlot.reserved_count < DeliverySlot.capacity,
        )
        .order_by(DeliverySlot.starts_at)
    )
    options = []
    for slot in result.scalars():
        if not _is_set_time(slot, tz, windows):
            continue
        if not _open_on(week, as_utc(slot.starts_at).astimezone(tz).date()):
            continue
        if len(options) >= limit:
            break
        options.append(SlotOption(
            slot_id=str(slot.id),
            label=slot.label(tz),
            starts_at=as_utc(slot.starts_at),
            ends_at=as_utc(slot.ends_at),
            remaining=slot.remaining,
        ))
    return options


async def _ensure_fixed_slots(session: AsyncSession, outlet: Outlet, tz, week,
                              windows, now: datetime, horizon: datetime) -> int:
    """Make any missing FIXED_SLOTS window, from today to `horizon`, on the
    days the kitchen opens. A window equal to one of the usual ones is that
    same slot, so the two share its capacity."""
    existing = {(as_utc(a), as_utc(b)) for a, b in (await session.execute(
        select(DeliverySlot.starts_at, DeliverySlot.ends_at).where(
            DeliverySlot.outlet_id == outlet.id,
            DeliverySlot.starts_at >= now - timedelta(days=1),
        ))).all()}
    created = 0
    day, last = now.astimezone(tz).date(), horizon.astimezone(tz).date()
    while day <= last:
        if _open_on(week, day):
            for start_at, end_at in windows:
                start = datetime.combine(day, start_at, tzinfo=tz).astimezone(timezone.utc)
                end = datetime.combine(day, end_at, tzinfo=tz).astimezone(timezone.utc)
                if start < now or (start, end) in existing:
                    continue
                session.add(DeliverySlot(outlet_id=outlet.id, starts_at=start, ends_at=end,
                                         capacity=outlet.slot_capacity, reserved_count=0))
                existing.add((start, end))
                created += 1
        day += timedelta(days=1)
    if created:
        await session.flush()
        log.info("fixed_slots_generated", outlet=outlet.code, created=created)
    return created


async def fits_cart(session: AsyncSession, outlet: Outlet, slot) -> bool:
    """Whether a chosen slot is one this request's cart may book: a set-times
    cart only a FIXED_SLOTS window, any other cart never a set-times-only one.
    Checked again at pricing and ordering, as a page left open (or the chat's
    list) may predate a change to the cart. Always yes while FIXED_SLOTS is
    empty, or for the client's remote slots."""
    windows = fixed_windows()
    if not windows or settings.slot_source == "remote":
        return True
    tz = _outlet_tz(outlet)
    if _fixed_times.get():
        return _is_set_time(slot, tz, windows)
    return not _set_times_only(outlet, tz, await _pos_hours(session, outlet))(slot)


async def _pos_hours(session: AsyncSession, outlet: Outlet) -> dict | None:
    """The Shero POS's hours for this kitchen (POS mode, once sent), else None."""
    from app.pos import live as pos_live
    return await pos_live.hours_for(session, outlet)


def _fitter(outlet: Outlet, tz, hours: dict | None):
    """A test: is this slot one of the windows of `hours`? Always yes without
    them, as every slot was made from the kitchen's own hours."""
    if hours is None:
        return lambda slot: True
    windows: dict = {}

    def day_windows(day) -> set:
        if day not in windows:
            windows[day] = {(a.astimezone(timezone.utc), b.astimezone(timezone.utc))
                            for a, b in _windows_for_day(outlet, day, tz, hours)}
        return windows[day]

    def fits(slot) -> bool:
        start, end = as_utc(slot.starts_at), as_utc(slot.ends_at)
        day = start.astimezone(tz).date()
        # The day before too: a window that runs past midnight.
        return (start, end) in day_windows(day) | day_windows(day - timedelta(days=1))
    return fits


async def hold_slot(
    session: AsyncSession,
    *,
    slot_id: str | uuid.UUID,
    order_id: uuid.UUID,
    ttl_minutes: int | None = None,
) -> SlotHold:
    """Reserve a slot while payment is pending.

    Raises NoSlotsAvailableError if the slot filled up between being shown and
    being picked, which the handler turns into "please choose another slot".
    """
    slot_uuid = uuid.UUID(str(slot_id))
    ttl = ttl_minutes or settings.slot_hold_minutes

    # Check partner availability again at the reservation boundary. The UPDATE
    # below remains the authority for the last unit of slot capacity.
    from app.pos import stores as pos_stores
    partner = [DeliverySlot.id == slot_uuid, Outlet.is_active.is_(True)]
    if pos_stores.pos_only():   # SMO India: only the kitchens the POS has sent
        partner.append(pos_stores.open_clause())
    partner_active = select(Outlet.id).join(
        DeliverySlot, DeliverySlot.outlet_id == Outlet.id
    ).where(*partner).exists()

    # Atomic claim: only succeeds while spare capacity remains.
    claimed = await session.execute(
        update(DeliverySlot)
        .where(
            DeliverySlot.id == slot_uuid,
            partner_active,
            DeliverySlot.is_active.is_(True),
            DeliverySlot.reserved_count < DeliverySlot.capacity,
        )
        .values(reserved_count=DeliverySlot.reserved_count + 1)
        .returning(DeliverySlot.id)
    )
    if claimed.scalar_one_or_none() is None:
        raise NoSlotsAvailableError(
            f"slot {slot_uuid} is full",
            customer_message=(
                "Sorry, that delivery slot was just taken. Please pick another one."
            ),
        )

    # Only once the new slot is secured: drop any earlier hold for this order,
    # so switching slots does not leak capacity on the window the customer
    # moved away from. Doing this after the claim means a failed claim leaves
    # their existing reservation intact.
    await release_holds_for_order(session, order_id, reason="reselected")

    hold = SlotHold(
        slot_id=slot_uuid,
        order_id=order_id,
        status=SlotHoldStatus.HELD,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=ttl),
    )
    session.add(hold)
    await session.flush()
    log.info("slot_held", slot_id=str(slot_uuid), order_id=str(order_id), ttl=ttl)
    return hold


async def book_slot(session: AsyncSession, order_id: uuid.UUID) -> bool:
    """Promote this order's hold to a booking (spec step 16)."""
    result = await session.execute(
        select(SlotHold).where(
            SlotHold.order_id == order_id,
            SlotHold.status == SlotHoldStatus.HELD,
        )
    )
    hold = result.scalar_one_or_none()
    if hold is None:
        log.warning("slot_book_no_hold", order_id=str(order_id))
        return False

    hold.status = SlotHoldStatus.BOOKED
    hold.expires_at = None
    # Flush here rather than relying on the caller: the booking must be
    # durable before the confirmation message goes out.
    await session.flush()
    log.info("slot_booked", slot_id=str(hold.slot_id), order_id=str(order_id))
    return True


async def book_after_late_payment(session: AsyncSession, order) -> None:
    """Book the slot of an order paid after its hold was released.

    The customer has paid, so they keep the window they chose: claimed
    normally while it has room, otherwise booked one over capacity (one extra
    order for the kitchen beats a paid customer with no delivery).
    """
    try:
        await hold_slot(session, slot_id=order.slot_id, order_id=order.id)
    except NoSlotsAvailableError:
        slot = await session.get(DeliverySlot, order.slot_id)
        if slot is None:
            log.error("late_payment_slot_missing", order_id=str(order.id))
            return
        slot.reserved_count = (slot.reserved_count or 0) + 1
        session.add(SlotHold(slot_id=slot.id, order_id=order.id,
                             status=SlotHoldStatus.HELD,
                             expires_at=datetime.now(timezone.utc)))
        await session.flush()
        log.warning("slot_overbooked_for_late_payment", slot_id=str(slot.id),
                    order_id=str(order.id), reserved=slot.reserved_count,
                    capacity=slot.capacity)
    await book_slot(session, order.id)


async def release_holds_for_order(session: AsyncSession, order_id: uuid.UUID, *,
                                  reason: str = "expired",
                                  include_booked: bool = False) -> int:
    """Release any active hold for an order and give the capacity back.

    `include_booked` also frees a paid booking - only for deleting the order
    outright (admin Customers page), never for a live paid order.
    """
    active = [SlotHoldStatus.HELD]
    if include_booked:
        active.append(SlotHoldStatus.BOOKED)
    result = await session.execute(
        select(SlotHold).where(
            SlotHold.order_id == order_id,
            SlotHold.status.in_([str(s) for s in active]),
        )
    )
    holds = list(result.scalars())
    for hold in holds:
        hold.status = SlotHoldStatus.RELEASED
        hold.released_at = datetime.now(timezone.utc)
        # Floor at zero: a manual DB fix-up must never push the counter negative.
        await session.execute(
            update(DeliverySlot)
            .where(DeliverySlot.id == hold.slot_id, DeliverySlot.reserved_count > 0)
            .values(reserved_count=DeliverySlot.reserved_count - 1)
        )
        log.info("slot_released", slot_id=str(hold.slot_id),
                 order_id=str(order_id), reason=reason)
    return len(holds)


async def get_slot(session: AsyncSession,
                   slot_id: str | uuid.UUID) -> DeliverySlot | None:
    return await session.get(DeliverySlot, uuid.UUID(str(slot_id)))


# --- slot generation ---------------------------------------------------------
async def ensure_slots(session: AsyncSession, outlet: Outlet, *,
                       days_ahead: int = DEFAULT_DAYS_AHEAD) -> int:
    """Create any missing slots for the next `days_ahead` days.

    Idempotent: existing start times are skipped, so this is safe to call on
    every slot listing.
    """
    tz = _outlet_tz(outlet)
    today = datetime.now(tz).date()
    hours = await _pos_hours(session, outlet)

    # Orders for now book the window already under way, so one that started
    # up to its own length ago is still made.
    back = timedelta(hours=1)
    if instant():
        back = max(back, timedelta(minutes=outlet.slot_length_minutes or 60))
    cutoff = datetime.now(timezone.utc) - back
    existing_result = await session.execute(
        select(DeliverySlot.starts_at, DeliverySlot.ends_at).where(
            DeliverySlot.outlet_id == outlet.id,
            DeliverySlot.starts_at >= cutoff,
        )
    )
    # A set-times window (FIXED_SLOTS) starting when a usual one does, but
    # longer, is not that usual window: it must not stop it being made.
    windows = set(fixed_windows())
    rows = [(as_utc(start).astimezone(timezone.utc), as_utc(end).astimezone(timezone.utc))
            for start, end in existing_result.all()]
    existing = {start for start, end in rows
                if not (windows and _local_window(start, end, tz) in windows)}
    # ...while that very window, already made, is never made twice.
    existing_pairs = set(rows)

    created = 0
    for offset in range(days_ahead + 1):
        day = today + timedelta(days=offset)
        for start, end in _windows_for_day(outlet, day, tz, hours):
            # A window already under way is never offered. Older ones are not
            # in `existing`, so making them again duplicated today's past slots
            # on every call.
            if (start.astimezone(timezone.utc) < cutoff or start.astimezone(timezone.utc) in existing
                    or (start.astimezone(timezone.utc), end.astimezone(timezone.utc)) in existing_pairs):
                continue
            session.add(DeliverySlot(
                outlet_id=outlet.id,
                starts_at=start.astimezone(timezone.utc),
                ends_at=end.astimezone(timezone.utc),
                capacity=outlet.slot_capacity,
                reserved_count=0,
            ))
            created += 1

    if created:
        await session.flush()
        log.info("slots_generated", outlet=outlet.code, created=created)
    return created


async def rebuild_future(session: AsyncSession, outlet: Outlet) -> int:
    """After a kitchen is edited: drop future slots that no longer fit it.

    ensure_slots only adds, so slots made under the old opening hours, slot
    length or timezone would otherwise stay on offer. A slot is removed when
    it no longer matches the kitchen's windows and nobody holds or ordered
    it; a booked slot always stays. Kept free slots take the new capacity.
    Returns how many were removed.
    """
    tz = _outlet_tz(outlet)
    now = datetime.now(timezone.utc)
    future = list((await session.execute(
        select(DeliverySlot).where(DeliverySlot.outlet_id == outlet.id,
                                   DeliverySlot.starts_at > now)
    )).scalars())
    if not future:
        return 0
    ids = [s.id for s in future]
    taken = set((await session.execute(
        select(SlotHold.slot_id).where(SlotHold.slot_id.in_(ids)))).scalars())
    taken |= set((await session.execute(
        select(Order.slot_id).where(Order.slot_id.in_(ids)))).scalars())

    windows: dict = {}

    def wanted(day) -> set[tuple[datetime, datetime]]:
        if day not in windows:
            windows[day] = {(a.astimezone(timezone.utc), b.astimezone(timezone.utc))
                            for a, b in _windows_for_day(outlet, day, tz)}
        return windows[day]

    removed = 0
    for slot in future:
        start, end = as_utc(slot.starts_at), as_utc(slot.ends_at)
        local_day = start.astimezone(tz).date()
        # The day before too: a window that runs past midnight.
        fits = (start, end) in wanted(local_day) | wanted(local_day - timedelta(days=1))
        if slot.id in taken or slot.reserved_count:
            continue
        if fits:
            slot.capacity = outlet.slot_capacity
            continue
        await session.delete(slot)
        removed += 1
    if removed:
        await session.flush()
        log.info("slots_rebuilt", outlet=outlet.code, removed=removed)
    return removed


def _windows_for_day(outlet: Outlet, day, tz, hours: dict | None = None
                     ) -> list[tuple[datetime, datetime]]:
    """Split one day of operating hours into fixed-length delivery windows.

    `hours`: the week to use instead of the kitchen's own (the Shero POS's, in
    POS mode: app/pos/live.hours_for)."""
    key = WEEKDAY_KEYS[day.weekday()]
    ranges = ((outlet.operating_hours if hours is None else hours) or {}).get(key) or []
    length = timedelta(minutes=outlet.slot_length_minutes or 60)

    windows: list[tuple[datetime, datetime]] = []
    for entry in ranges:
        try:
            open_at, close_at = _parse_range(entry)
        except (ValueError, TypeError, IndexError):
            log.warning("bad_operating_hours", outlet=outlet.code, day=key,
                        entry=repr(entry))
            continue

        cursor = datetime.combine(day, open_at, tzinfo=tz)
        closing = datetime.combine(day, close_at, tzinfo=tz)
        # A close time at or before the open time means it runs past midnight.
        if closing <= cursor:
            closing += timedelta(days=1)

        while cursor + length <= closing:
            windows.append((cursor, cursor + length))
            cursor += length
    return windows


def _parse_range(entry) -> tuple[time, time]:
    return time.fromisoformat(entry[0]), time.fromisoformat(entry[1])


def outlet_tz(outlet: Outlet):
    """Public alias - callers outside this module need it to label slots."""
    return _outlet_tz(outlet)


def _outlet_tz(outlet: Outlet):
    try:
        return ZoneInfo(outlet.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("unknown_outlet_timezone", outlet=outlet.code, tz=outlet.timezone)
        return timezone.utc


# --- remote source -----------------------------------------------------------
async def _list_slots_remote(outlet: Outlet, *, days_ahead: int,
                             limit: int) -> list[SlotOption]:
    """Call the client's slots API.

    Expected response (to confirm with the client):
        {"slots": [{"id", "label", "starts_at", "ends_at", "remaining"}]}
    """
    from app.integrations.client_backend import client_backend

    if not settings.client_backend_base_url:
        raise IntegrationError(
            "client_backend",
            "SLOT_SOURCE=remote but CLIENT_BACKEND_BASE_URL is not set",
        )

    payload = await client_backend.get(
        "/outlets/slots",
        params={"outlet_id": outlet.code or str(outlet.id), "days": days_ahead},
    )
    rows = (payload or {}).get("slots", []) if isinstance(payload, dict) else (payload or [])

    options: list[SlotOption] = []
    for row in rows:
        if len(options) >= limit:
            break
        starts = _parse_iso(row.get("starts_at"))
        ends = _parse_iso(row.get("ends_at"))
        # The lead time holds whatever the backend offers.
        if not starts or not ends or not is_bookable(starts, ends):
            continue
        options.append(SlotOption(
            slot_id=str(row.get("id")),
            label=row.get("label") or f"{starts:%a %d %b, %I:%M %p}",
            starts_at=starts,
            ends_at=ends,
            remaining=int(row.get("remaining", 1)),
        ))
    return options


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
