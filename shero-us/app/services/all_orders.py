"""The whole US business's orders in one list: the WhatsApp bot's (SMO US,
this database) and the shero.us website's own (its Orders API: the website
and party channels), each counted the website's way, so one rule covers all.

- Completed: paid and delivered, on its delivery day (US Eastern). For our
  SMO orders that is metrics.delivery_day (the delivery slot), the day the
  website counts them on too.
- Cancelled and open (not delivered yet, paid or not): on the day placed.
- Never added: the website's "smo" channel. It is the website's copy of our
  own SMO orders, so adding it would count every bot order twice; it is
  only read to check the two copies agree (website_orders.reconcile).
- Test orders: ours marked test or paid on the test page are left out; the
  website leaves out its own. Likely test orders the website still counts
  are flagged under "Needs attention", not removed.
- Revenue: everything the customer paid for a completed order, as the
  website's "Total paid" (delivery fees, tax and tips in; part refunds off).
  Tips are shown apart under it, with revenue without them (owner, 16 Dec
  2026: "revenue should show 1295.82").
- Money is added up exactly and rounded once, half up, as the website
  rounds (a $29.865 discount is not rounded on its own first).
- Kitchen payout (PPP): what Shero pays the kitchens, the website's "ppp";
  for our orders each dish's unit_ppp, or the menu's cost price for an
  order from before it was kept (as our order export to the website does).
- A customer is the last 10 digits of their phone: the bot stores the
  country code (12063698535), the website does not (2063698535).

Owner, 16 Dec 2026: "one dashboard shows the whole US business".
"""

from __future__ import annotations

import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_, select

from app.core import tenants
from app.db.models import Customer, MenuItem, Order, OrderStage, Outlet
from app.services import payments, website_orders
from app.services.conversation.validators import clean_name

CHANNELS = {"all": "All channels", "smo": "WhatsApp (SMO)", "website": "Website",
            "party": "Party"}
BUCKETS = ("completed", "cancelled", "open")
CUISINES = ("Andhra", "Chettinad", "Kerala", "Sweets & Snacks")
ZERO = Decimal("0")
CENT = Decimal("0.01")
# Days either side read from our database: an order placed before the range
# can be delivered inside it.
MARGIN_DAYS = 14


@dataclass
class Row:
    channel: str                      # smo | website | party
    id: str
    bucket: str                       # completed | cancelled | open
    counted_on: date | None
    placed_at: datetime | None
    customer: str
    phone: str
    kitchen: str
    items: int
    mrp: Decimal
    discount: Decimal
    delivery_fee: Decimal
    tax: Decimal
    tip: Decimal
    total: Decimal
    ppp: Decimal
    payment_status: str
    payment_method: str
    status: str
    sub_channel: str = ""
    address: str = ""
    refunded: Decimal = ZERO
    slot: datetime | None = None
    customer_id: str | None = None    # ours only: opens the customer in the admin
    customer_type: str = ""           # completed orders: "new" or "existing" (mark_customers)
    item_lines: list = field(default_factory=list)

    @property
    def cuisine(self) -> str:
        return cuisine_of(self.kitchen)

    @property
    def phone10(self) -> str:
        return phone10(self.phone)

    @property
    def paid(self) -> bool:
        return self.payment_status in ("paid", "refunded")

    @property
    def kept(self) -> Decimal:
        """What the order kept: total minus any part refund."""
        return self.total - self.refunded

    @property
    def revenue(self) -> Decimal:
        """Revenue: what the order kept, tip included (the website's total paid)."""
        return self.kept


def phone10(raw: str | None) -> str:
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


def cuisine_of(kitchen: str | None) -> str:
    """"Shero Home Food - Andhra" and "Shero Home Food-Andhra-SKID-US-1007 D"
    are both Andhra."""
    name = (kitchen or "").lower()
    if "sweet" in name or "snack" in name:
        return "Sweets & Snacks"
    for cuisine in ("Andhra", "Chettinad", "Kerala"):
        if cuisine.lower() in name:
            return cuisine
    return "Other" if name.strip() else "No kitchen"


def money(value) -> Decimal:
    """An amount from the website, exact (never rounded per order)."""
    return website_orders.money(value)


def cents(value: Decimal) -> Decimal:
    """Rounded once, half up: $174.445 is $174.45, as the website shows it."""
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _eastern(moment: datetime | None) -> date | None:
    if moment is None:
        return None
    moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(website_orders.API_TZ).date()


# --- the two sources, as rows -------------------------------------------------------------

def bucket_of_ours(order: Order) -> str:
    if order.stage in (str(OrderStage.CANCELLED), str(OrderStage.REFUNDED)):
        return "cancelled"
    if order.stage == str(OrderStage.DELIVERED) and order.paid_at is not None:
        return "completed"
    return "open"


def _paid_by(o) -> str:
    """The payment link, and how it was paid once known ("WhatsApp payment link · Card")."""
    from app.services import payment_methods
    how = payment_methods.label(getattr(o, "payment_method", None))
    return "WhatsApp payment link" + (f" · {how}" if how else "")


async def our_rows(session, first: date, last: date) -> list[Row]:
    """Our SMO US orders counted on [first, last] (US Eastern), test ones out."""
    start = datetime.combine(first - timedelta(days=MARGIN_DAYS), datetime.min.time(),
                             website_orders.API_TZ)
    end = datetime.combine(last + timedelta(days=MARGIN_DAYS + 1), datetime.min.time(),
                           website_orders.API_TZ)
    with tenants.use(tenants.US):
        found = (await session.execute(
            select(Order, Customer, Outlet.name)
            .join(Customer, Customer.id == Order.customer_id)
            .outerjoin(Outlet, Outlet.id == Order.outlet_id)
            # delivered_at too: a delivered order counts on the day it was
            # delivered, which can be weeks after it was placed or due.
            .where(or_(Order.created_at.between(start, end), Order.paid_at.between(start, end),
                       Order.slot_starts_at.between(start, end),
                       Order.delivered_at.between(start, end))))).all()
    skus = {str(line.get("retailer_id")) for o, _, _ in found for line in (o.items or [])
            if isinstance(line, dict) and line.get("retailer_id")}
    cost = dict((await session.execute(
        select(MenuItem.retailer_id, MenuItem.cost_price).where(MenuItem.retailer_id.in_(skus))
    )).all()) if skus else {}
    rows = []
    for o, c, kitchen in found:
        if o.marked_test or payments.is_test_payment(o):
            continue
        bucket = bucket_of_ours(o)
        # Delivered: the day it was delivered (owner, 21 Dec 2026), else its slot.
        day = _eastern(o.delivered_at or o.slot_starts_at) if bucket == "completed" \
            else _eastern(o.created_at)
        if day is None or not first <= day <= last:
            continue
        lines = [i for i in (o.items or []) if isinstance(i, dict)]
        ppp = ZERO
        for line in lines:
            unit = line.get("unit_ppp")
            if unit in (None, ""):
                unit = cost.get(str(line.get("retailer_id")))
            if unit not in (None, ""):
                ppp += website_orders.money(unit) * int(line.get("quantity") or 1)
        rows.append(Row(
            channel="smo", id=o.order_number, bucket=bucket, counted_on=day,
            placed_at=o.created_at, customer=c.shown_name or "",
            phone=o.contact_number or c.whatsapp_number or "", kitchen=kitchen or "",
            items=int(o.item_count or sum(int(i.get("quantity") or 1) for i in lines)),
            mrp=Decimal(o.dish_total or 0), discount=Decimal(o.discount or 0),
            delivery_fee=Decimal(o.delivery_fee or 0) + Decimal(o.extra_fees or 0),
            tax=Decimal(o.tax or 0), tip=ZERO, total=Decimal(o.total or 0), ppp=ppp, payment_status=str(o.payment_status or ""),
            payment_method=_paid_by(o), status=str(o.stage),
            address=" ".join(x for x in (o.delivery_address, o.apartment_unit) if x),
            refunded=Decimal(o.refund_amount or 0), slot=o.slot_starts_at,
            customer_id=str(c.id),
            item_lines=[{"name": i.get("name") or "?", "quantity": int(i.get("quantity") or 1)}
                        for i in lines]))
    return rows


def website_row(raw: dict) -> Row | None:
    """One order from the website's Orders API (website or party channel)."""
    try:
        day = date.fromisoformat(str(raw.get("counted_on"))[:10])
    except ValueError:
        day = None
    placed = None
    try:
        placed = datetime.fromisoformat(str(raw.get("placed_at")).replace("Z", "+00:00"))
    except ValueError:
        pass
    who = raw.get("customer") or {}
    return Row(
        channel=str(raw.get("channel") or "website"), id=str(raw.get("id") or ""),
        bucket=str(raw.get("bucket") or "open"), counted_on=day, placed_at=placed,
        customer=str(who.get("name") or ""), phone=str(who.get("phone") or ""),
        kitchen=str(raw.get("kitchen") or ""), items=int(raw.get("items") or 0),
        mrp=money(raw.get("mrp")), discount=money(raw.get("discount")),
        delivery_fee=money(raw.get("delivery_fee")), tax=money(raw.get("tax")),
        tip=money(raw.get("tip")), total=money(raw.get("total")), ppp=money(raw.get("ppp")),
        payment_status=str(raw.get("payment_status") or ""),
        payment_method=str(raw.get("payment_method") or ""), status=str(raw.get("status") or ""),
        sub_channel=str(raw.get("sub_channel") or ""), address=str(who.get("address") or ""))


@dataclass
class Loaded:
    rows: list[Row]
    first: date
    last: date
    website_error: str | None = None
    website_on: bool = True
    reconcile: dict | None = None
    # Phones (last 10 digits) with a completed order before these dates: "smo"
    # from our orders, "web" from the website's website and party channels.
    prior: dict = field(default_factory=lambda: {"smo": set(), "web": set()})


_cache: dict[tuple, tuple] = {}


async def load(session, first: date, last: date, *, with_check: bool = True,
               fresh: bool = False) -> Loaded:
    """Every US order counted on [first, last]: ours, and the website's
    website and party channels when its Orders API is connected. A website
    failure keeps our rows and says so: never a partial total as a whole.
    The website's answers are kept CACHE_SECONDS (its limit is 60 asks a
    minute); ours are read fresh every time. Each completed order is marked
    a new or an existing customer's (mark_customers)."""
    rows = await our_rows(session, first, last)
    if not website_orders.configured():
        prior = await mark_customers(session, rows, first, [])
        return Loaded(rows, first, last, website_on=False, prior=prior)
    key = (first, last, with_check)
    hit = _cache.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < website_orders.CACHE_SECONDS:
        theirs, check, earlier = hit[1], hit[2], hit[3]
    else:
        theirs = []
        try:
            for channel in ("website", "party"):
                theirs += [r for r in (website_row(raw) for raw in
                                       await website_orders.all_orders(first, last, channel))
                           if r is not None and r.counted_on and first <= r.counted_on <= last]
            earlier = await _website_buyers_before(first)
        except website_orders.ApiError as exc:
            prior = await mark_customers(session, rows, first, [])
            return Loaded(rows, first, last, website_error=str(exc), prior=prior)
        except Exception as exc:          # httpx errors, a bad answer: never break the page
            prior = await mark_customers(session, rows, first, [])
            return Loaded(rows, first, last, prior=prior, website_error=(
                f"The website's Orders API could not be reached: {type(exc).__name__}"))
        check = await website_orders.reconcile(session, first, last) if with_check else None
        if check and check.get("error"):
            check = None
        _cache[key] = (time.monotonic(), theirs, check, earlier)
    theirs = [replace(r) for r in theirs]          # the cache's rows stay unmarked
    everything = rows + theirs
    prior = await mark_customers(session, everything, first, earlier)
    return Loaded(everything, first, last, reconcile=check, prior=prior)


# How far back the website's own completed orders are read to tell a new
# customer from an existing one (the website opened in 2026).
HISTORY_DAYS = 400


async def _website_buyers_before(first: date) -> list[str]:
    """Phones (last 10 digits) with a completed website or party order before `first`."""
    start = first - timedelta(days=HISTORY_DAYS)
    phones = []
    for channel in ("website", "party"):
        for raw in await website_orders.all_orders(start, first - timedelta(days=1), channel):
            if raw.get("bucket") == "completed":
                p = phone10(str((raw.get("customer") or {}).get("phone") or ""))
                if p:
                    phones.append(p)
    return phones


async def _our_buyers_before(session, first: date) -> set[str]:
    """Phones with a completed SMO US order (real paid, delivered) delivered before `first`."""
    from sqlalchemy import func

    from app.services import metrics

    start = datetime.combine(first, datetime.min.time(), website_orders.API_TZ)
    with tenants.use(tenants.US):
        found = (await session.execute(
            select(Order.contact_number, Customer.whatsapp_number)
            .join(Customer, Customer.id == Order.customer_id)
            .where(*metrics.real_paid(), Order.stage == str(OrderStage.DELIVERED),
                   func.coalesce(Order.delivered_at, Order.slot_starts_at) < start))).all()
    return {p for contact, wa in found if (p := phone10(contact or wa or ""))}


async def mark_customers(session, rows: list[Row], first: date, website_before: list[str]) -> dict:
    """New customer: the customer's first completed order ever, on any
    channel, matched on the phone's last 10 digits; existing: they had one
    before (before these dates, or earlier in them). An order with no phone
    (a cash sale) cannot be matched, so it counts as new."""
    ours = await _our_buyers_before(session, first)
    theirs = set(website_before)
    seen = ours | theirs
    def when(r: Row) -> datetime:
        moment = r.slot or r.placed_at or datetime.min
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)   # SQLite: naive UTC

    done = sorted((r for r in rows if r.bucket == "completed"), key=lambda r: (r.counted_on, when(r), r.id))
    for r in done:
        key = r.phone10
        r.customer_type = "existing" if key and key in seen else "new"
        if key:
            seen.add(key)
    return {"smo": ours, "web": theirs}


# --- the figures --------------------------------------------------------------------------

@dataclass
class Figures:
    completed: int = 0
    revenue: Decimal = ZERO          # kept, tips included (the website's total paid)
    tips: Decimal = ZERO
    discount: Decimal = ZERO
    delivery_fees: Decimal = ZERO
    tax: Decimal = ZERO
    mrp: Decimal = ZERO
    items: int = 0
    ppp: Decimal = ZERO
    new_customers: int = 0
    existing_customers: int = 0
    new_revenue: Decimal = ZERO        # completed orders' revenue, first-ever orders
    existing_revenue: Decimal = ZERO
    orders: int = 0                   # every order listed: completed, cancelled and open
    cancelled: int = 0
    cancelled_total: Decimal = ZERO
    cancelled_unpaid: int = 0          # of the cancelled: never paid (an expired link), no money taken
    cancelled_unpaid_total: Decimal = ZERO
    open_paid: int = 0
    open_paid_total: Decimal = ZERO
    open_unpaid: int = 0
    open_unpaid_total: Decimal = ZERO

    @property
    def revenue_without_tips(self) -> Decimal:
        return self.revenue - self.tips

    @property
    def average(self) -> Decimal | None:
        return (self.revenue / self.completed).quantize(CENT) if self.completed else None

    @property
    def open(self) -> int:
        return self.open_paid + self.open_unpaid

    @property
    def unexplained(self) -> Decimal:
        """Revenue its parts do not explain: list price - discounts + delivery
        fees + tax + tips should equal it; orders whose own fields do not add
        up (a discount the website did not record, a fee it did not list)
        leave a gap, shown so the sum can be checked."""
        return self.revenue - (self.mrp - self.discount + self.delivery_fees + self.tax + self.tips)

    @property
    def after_kitchens(self) -> Decimal:
        """Revenue left after paying the kitchens."""
        return self.revenue - self.ppp

    def rounded(self) -> "Figures":
        """Every amount rounded once, half up (after adding up exactly)."""
        for name, value in vars(self).items():
            if isinstance(value, Decimal):
                setattr(self, name, cents(value))
        return self

    def add(self, r: Row) -> None:
        self.orders += 1
        if r.bucket == "completed":
            self.completed += 1
            self.revenue += r.revenue
            self.tips += r.tip
            self.discount += r.discount
            self.delivery_fees += r.delivery_fee
            self.tax += r.tax
            self.mrp += r.mrp
            self.items += r.items
            self.ppp += r.ppp
            if r.customer_type == "existing":
                self.existing_customers += 1
                self.existing_revenue += r.revenue
            else:
                self.new_customers += 1
                self.new_revenue += r.revenue
        elif r.bucket == "cancelled":
            self.cancelled += 1
            self.cancelled_total += r.total
            if not r.paid:
                self.cancelled_unpaid += 1
                self.cancelled_unpaid_total += r.total
        elif r.paid:
            self.open_paid += 1
            self.open_paid_total += r.total
        else:
            self.open_unpaid += 1
            self.open_unpaid_total += r.total


@dataclass
class Combined:
    channel: str
    total: Figures
    by_channel: dict[str, Figures]
    by_cuisine: list[dict]
    by_day: list[dict]
    repeat_customers: list[dict]
    orders: int


def pick(rows: list[Row], channel: str) -> list[Row]:
    return rows if channel == "all" else [r for r in rows if r.channel == channel]


def prior_for(prior: dict | None, channel: str) -> set:
    """Earlier buyers for a channel's view: its own channel's, or every channel's for All."""
    prior = prior or {}
    if channel == "smo":
        return set(prior.get("smo", ()))
    if channel in ("website", "party"):
        return set(prior.get("web", ()))
    return set(prior.get("smo", ())) | set(prior.get("web", ()))


def repeat_phones(rows: list[Row], prior: set) -> set[str]:
    """Repeat customers: a completed order in these rows, and 2 or more
    completed orders up to the end of these dates (an earlier one, or two
    here). Matched on the phone's last 10 digits."""
    counts: dict[str, int] = {}
    for r in rows:
        if r.bucket == "completed" and r.phone10:
            counts[r.phone10] = counts.get(r.phone10, 0) + 1
    return {p for p, n in counts.items() if n >= 2 or p in prior}


def combine(rows: list[Row], channel: str, first: date, last: date,
            prior: dict | None = None) -> Combined:
    chosen = pick(rows, channel)
    total = Figures()
    by_channel = {key: Figures() for key in ("smo", "website", "party")}
    cuisine: dict[str, Figures] = {}
    days = {first + timedelta(days=i): {} for i in range((last - first).days + 1)}
    gone: dict[date, list] = {}
    per_day: dict[date, Figures] = {}
    buyers: dict[str, list[Row]] = {}
    for r in chosen:
        total.add(r)
        if r.counted_on:
            per_day.setdefault(r.counted_on, Figures()).add(r)
        by_channel.setdefault(r.channel, Figures()).add(r)
        if r.bucket == "cancelled":
            g = gone.setdefault(r.counted_on, [0, ZERO])
            g[0] += 1
            g[1] += r.total
        if r.bucket != "completed":
            continue
        cuisine.setdefault(r.cuisine, Figures()).add(r)
        d = days.setdefault(r.counted_on, {}).setdefault(r.channel, [0, ZERO])
        d[0] += 1
        d[1] += r.revenue
        if r.phone10:
            buyers.setdefault(r.phone10, []).append(r)
    order = {name: i for i, name in enumerate(CUISINES)}
    by_cuisine = sorted(({"cuisine": k, "orders": f.completed, "revenue": cents(f.revenue),
                          "ppp": cents(f.ppp), "after_kitchens": cents(f.after_kitchens)}
                         for k, f in cuisine.items()),
                        key=lambda x: (order.get(x["cuisine"], 99), x["cuisine"]))
    by_day = []
    for day in sorted(set(days) | set(gone) | set(per_day)):
        per = days.get(day, {})
        cancelled = gone.get(day, [0, ZERO])
        f = per_day.get(day, Figures()).rounded()
        by_day.append({"day": day, "figures": f,
                       "channels": {k: {"orders": v[0], "revenue": cents(v[1])} for k, v in per.items()},
                       "orders": sum(v[0] for v in per.values()),
                       "revenue": cents(sum((v[1] for v in per.values()), ZERO)),
                       "cancelled": cancelled[0], "cancelled_total": cents(cancelled[1])})
    again = repeat_phones(chosen, prior_for(prior, channel))
    repeat = [{"phone": key[-4:], "customer": rs[0].customer or rs[-1].customer,
               "orders": len(rs), "channels": sorted({r.channel for r in rs}),
               "order_ids": [r.id for r in rs]}
              for key, rs in buyers.items() if key in again]
    return Combined(channel=channel, total=total.rounded(),
                    by_channel={k: f.rounded() for k, f in by_channel.items()},
                    by_cuisine=by_cuisine, by_day=by_day, repeat_customers=repeat,
                    orders=len(chosen))


# --- what needs a person -----------------------------------------------------------------

def foreign_script(text: str) -> bool:
    """Letters from another alphabet (an address in Tamil): punctuation such
    as a curly apostrophe ("Scott’s crossing way") does not count."""
    return any(unicodedata.category(ch).startswith("L") and not unicodedata.name(ch, "").startswith("LATIN")
               for ch in text or "")


def looks_like_a_test(r: Row) -> bool:
    """A small order of $1 items, or an address outside the US (written in
    another script, e.g. a Chennai address in Tamil)."""
    small = r.total < 15 and r.items > 0 and r.mrp > 0 and r.mrp / r.items <= 1
    return small or foreign_script(r.address)


def bad_name(name: str) -> bool:
    """A customer name that is a chat reply ("Yes", "Do you deliver?")."""
    text = (name or "").strip()
    return bool(text) and (text.endswith("?") or clean_name(text) is None)


def needs_attention(rows: list[Row], check: dict | None, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    out: list[dict] = []

    def flag(kind: str, r: Row | None, text: str, order: str | None = None, channel: str = "") -> None:
        out.append({"kind": kind, "order": order or (r.id if r else ""),
                    "channel": channel or (r.channel if r else ""), "text": text})

    for r in rows:
        if r.bucket == "cancelled" and r.payment_status == "paid" and r.refunded <= 0:
            flag("cancelled_paid", r, f"Cancelled but paid {r.total:.2f}, no refund recorded")
        placed = r.placed_at if (r.placed_at is None or r.placed_at.tzinfo) else \
            r.placed_at.replace(tzinfo=timezone.utc)
        if r.bucket == "open" and r.payment_status == "expired" and placed and \
                now - placed > timedelta(hours=48):
            flag("expired_open", r, f"Open, payment link expired {r.total:.2f}: close or follow up")
        if looks_like_a_test(r):
            flag("likely_test", r, f"Likely a test order ({r.total:.2f}"
                 + (", address outside the US" if foreign_script(r.address) else ", $1 items")
                 + ")")
        if r.channel == "smo" and bad_name(r.customer):
            flag("bad_name", r, f'Customer name "{r.customer}" is a chat reply: fix it on the Customers page')
        if r.bucket == "open" and r.paid:
            due = r.slot or (datetime.combine(r.counted_on, datetime.min.time(), timezone.utc)
                             if r.counted_on else None)
            if due is not None:
                due = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
                if now - due > timedelta(days=2):
                    flag("overdue", r, f"Paid, still not delivered {(now - due).days} days after its "
                         "delivery day")
    for o in (check or {}).get("only_ours", []):
        flag("sync", None, f"Only in our orders ({o.get('stage')}), not on the website",
             order=o.get("order"), channel="smo")
    for o in (check or {}).get("only_website", []):
        flag("sync", None, f"Only on the website ({o.get('status')}), not in our orders",
             order=o.get("order"), channel="smo")
    for o in (check or {}).get("differ", []):
        # Never paid on our side but open/cancelled on the website is the
        # expired-link case above, not a copy that disagrees.
        real = [p for p in o.get("problems", []) if not p.startswith("never paid")]
        if real:
            flag("sync", None, "Website copy differs: " + "; ".join(real), order=o.get("order"),
                 channel="smo")
    return out


ATTENTION_LABELS = {
    "cancelled_paid": "Cancelled but paid", "expired_open": "Open, payment expired",
    "likely_test": "Likely test order", "bad_name": "Name looks like a reply",
    "sync": "Website copy differs", "overdue": "Paid, overdue",
}


# "All time" starts here: before the first order on any channel. The
# website's API is read in 93-day parts back to it.
ALL_TIME_START = date(2025, 1, 1)


def days_of(rng, today: date | None = None) -> tuple[date, date]:
    """The dashboard's range as Eastern days; all time runs from ALL_TIME_START
    to today (owner, 16 Dec 2026: the KPI row on All time too)."""
    days = website_orders.days_for(rng, today)
    if days is not None:
        return days
    last = rng.last or today or datetime.now(website_orders.API_TZ).date()
    return ALL_TIME_START, last


