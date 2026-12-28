"""The RNR card (22 Dec 2026) on SMO India's Dashboard, on India's own counts."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from app.admin.routes import dashboard
from app.core import tenants
from app.services import rnr
from tests.admin.test_india_dashboard import admin, december  # noqa: F401
from tests.services.test_rnr import _cell, card_of, check, check_last_month, row, this_month


async def test_smo_india_stays_on_this_month_for_dates_over_two(admin, december, monkeypatch):  # noqa: F811
    today = this_month(monkeypatch, tenants.DST, "Asia/Kolkata")

    async def days(session, first, last):
        assert (first, last) == (today.replace(day=1), today)
        return [row(first, 5, "1234.5")], None
    monkeypatch.setattr(dashboard, "_india_month_days", days)
    past = today.replace(day=1) - timedelta(days=1)
    check(admin.get(f"/dst/admin/?range=custom&from={past.replace(day=1) - timedelta(days=1)}&to={past}").text, today, "₹")
    assert "The dates picked are not within one month" in card_of(admin.get("/dst/admin/?range=all").text)
    check_last_month(admin.get(f"/dst/admin/?range=custom&from={past.replace(day=1)}&to={past}").text, today)


async def test_smo_india_follows_dates_within_a_month(admin, december):  # noqa: F811
    """1-15 Dec of the fixture: 2 booked (paid) orders, 240 + 262 = Rs 502, on
    the days paid - India's own count, as its Booked Orders and Revenue cards."""
    card = card_of(admin.get("/dst/admin/?range=custom&from=2026-12-01&to=2026-12-15").text)
    assert [_cell(card, "actual", m).split()[0] for m in ("orders", "revenue")] == ["2", "₹502.00"]


async def test_its_days_are_india_s_own_counts(session, admin, december):  # noqa: F811
    """1-15 Dec of the fixture: 2 booked orders (one delivered), Rs 502: the
    orders and the revenue count the same orders (28 Dec 2026)."""
    first, last = date(2026, 12, 1), date(2026, 12, 15)
    with tenants.use(tenants.DST):
        by_day, _ = await dashboard._india_month_days(session, first, last)
        got = [line.actual for line in rnr.month(by_day, last, {}).lines]
        assert got == [2, Decimal("502.00")]
