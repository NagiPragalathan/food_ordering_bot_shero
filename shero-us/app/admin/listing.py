"""Search, filters and pages for the admin's list screens.

Filters live in the URL (?q=...&status=...&page=2), so a filtered view can be
bookmarked, shared and reloaded. `url_with` builds the link for one change
- a tab, a sort, the next page - keeping every other filter as it is.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import Request

from app.sft import periods


def url_with(request: Request, **changes) -> str:
    """This page's URL with some query parameters changed.

    A value of None or "" removes the parameter. Any change other than
    `page` drops the page number, so a new filter never opens on page 7.
    """
    params = dict(request.query_params)
    if any(key != "page" for key in changes):
        params.pop("page", None)
    for key, value in changes.items():
        if value is None or value == "":
            params.pop(key, None)
        else:
            params[key] = str(value)
    query = urlencode(params)
    return request.url.path + (f"?{query}" if query else "")


def day_range(request: Request, tz: str) -> periods.Range:
    """The page's From/To date filter (?from=&to=, both days included, local to `tz`).

    Neither set means every date ("all"); a bad date is ignored."""
    q = request.query_params if dates_on() else {}
    first, last = q.get("from"), q.get("to")
    return periods.resolve(periods.CUSTOM if (first or last) else "all", first, last,
                           tz=tz, default="all")


def dates_on() -> bool:
    """Do this business's order pages have the date filter? Every business
    (SMO India first; SMO US since 15 Dec, the owner's ask)."""
    return True


# The Orders page's "Dates by": which day of an order the From/To filter reads.
# "Lead came in": the order's customer first messaged in these dates (owner,
# 16 Dec 2026: every dated page offers the day the lead came in).
ORDER_DATE_BASES = {"delivery": "Delivery day", "delivered": "Delivered", "ordered": "Ordered",
                    "paid": "Paid", "lead": "Lead came in"}


def day_shortcuts(rng: periods.Range, url_with) -> list[tuple[str, str, bool]]:
    """Today and Tomorrow (in the range's timezone) as one-tap filters:
    (label, link, selected). A selected shortcut's link clears the filter."""
    today = datetime.now(ZoneInfo(rng.tz)).date()
    out = []
    for label, day in (("Today", today), ("Tomorrow", today + timedelta(days=1))):
        on = rng.first == day and rng.last == day
        clear = {"from": None, "to": None}
        link = url_with(**clear) if on else url_with(**{"from": day.isoformat(), "to": day.isoformat()})
        out.append((label, link, on))
    return out


def choice(value: str | None, allowed: set[str] | dict, default: str) -> str:
    """A filter value from the URL, or the default if it is not one we know."""
    return value if value is not None and value in allowed else default


# Rows per page a reader can choose (with the list's own size), where a list offers it.
SIZES = (25, 50, 100)


@dataclass(frozen=True)
class Page:
    """One page of a list: which rows to fetch, and what the pager shows."""

    number: int
    size: int
    total: int
    # With a rows-per-page choice (?per=): the list's own size, and the choices.
    default: int = 0
    sizes: tuple[int, ...] = ()

    @classmethod
    def of(cls, requested: int | str | None, size: int, total: int,
           per: Request | str | int | None = None) -> "Page":
        """`per` (the request, or its ?per= value) lets the reader choose how
        many rows a page holds; without it the list keeps its fixed size."""
        default, sizes = size, ()
        if per is not None:
            sizes = tuple(sorted({*SIZES, default}))
            asked = per.query_params.get("per") if isinstance(per, Request) else per
            try:
                size = int(asked) if int(asked or 0) in sizes else default
            except (TypeError, ValueError):
                size = default
        try:
            number = int(requested or 1)
        except (TypeError, ValueError):
            number = 1
        last = max(1, -(-total // size))           # ceiling division
        return cls(number=min(max(1, number), last), size=size, total=total,
                   default=default, sizes=sizes)

    @property
    def per(self) -> int | None:
        """The ?per= to carry on this list's links: only a size that was chosen."""
        return self.size if self.sizes and self.size != self.default else None

    @property
    def window(self) -> list[int | None]:
        """The page numbers the pager shows: the first, the last and those
        around this one, with None where pages are left out (1 … 4 5 6 … 20)."""
        pages = self.pages
        keep = {1, pages, self.number - 1, self.number, self.number + 1}
        if self.number <= 3:
            keep |= {2, 3, 4}
        if self.number >= pages - 2:
            keep |= {pages - 3, pages - 2, pages - 1}
        shown: list[int | None] = []
        before = 0
        for n in sorted(k for k in keep if 1 <= k <= pages):
            if n - before == 2:
                shown.append(before + 1)       # a gap of one page: show the page
            elif n - before > 2:
                shown.append(None)
            shown.append(n)
            before = n
        return shown

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // self.size))

    @property
    def offset(self) -> int:
        return (self.number - 1) * self.size

    @property
    def first(self) -> int:
        return 0 if self.total == 0 else self.offset + 1

    @property
    def last(self) -> int:
        return min(self.total, self.offset + self.size)

    @property
    def has_prev(self) -> bool:
        return self.number > 1

    @property
    def has_next(self) -> bool:
        return self.number < self.pages


def ago(when: datetime | None, now: datetime | None = None) -> str:
    """'just now', '5 min ago', '3 h ago', '2 days ago', or a date."""
    if when is None:
        return "never"
    now = now or datetime.now(timezone.utc)
    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)   # SQLite: naive UTC
    seconds = int((now - when).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    if seconds < 7 * 86400:
        days = seconds // 86400
        return f"{days} day{'s' if days > 1 else ''} ago"
    return when.strftime("%d %b %Y")
