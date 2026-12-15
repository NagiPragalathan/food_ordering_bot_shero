"""The shero.us website's Orders API: the dashboard card, the connector's
pass-through, and the order-by-order check of the website's SMO copy against
our own SMO US orders. The API is faked with an httpx MockTransport."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import router
from app.admin.deps import require_admin
from app.core import tenants
from app.core.config import settings
from app.db.models import AdminUser, Customer, Order, OrderStage, PaymentStatus
from app.db.session import get_session
from app.services import website_orders as wo
from app.sft import periods

KEY = "shk_test_000000000000"


@pytest.fixture
def api(monkeypatch):
    """The Orders API set up and faked: `api.answer(path, params) -> (status, body)`."""
    monkeypatch.setattr(settings, "shero_orders_api_key", KEY)
    wo._cache.clear()
    calls: list[tuple[str, dict]] = []

    class Fake:
        answer = staticmethod(lambda path, params: (200, {}))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        path = request.url.path.split("/orders-api", 1)[1]
        params = dict(request.url.params)
        calls.append((path, params))
        status, body = Fake.answer(path, params)
        return httpx.Response(status, json=body)

    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(wo.httpx, "AsyncClient", client)
    Fake.calls = calls
    return Fake


def test_ranges_are_asked_in_parts_of_93_days():
    parts = wo.chunks(date(2026, 1, 1), date(2026, 7, 19))
    assert [(a.isoformat(), b.isoformat()) for a, b in parts] == [
        ("2026-01-01", "2026-04-03"), ("2026-04-04", "2026-07-05"), ("2026-07-06", "2026-07-19")]
    assert sum((b - a).days + 1 for a, b in parts) == 200


async def test_no_key_no_card(monkeypatch):
    monkeypatch.setattr(settings, "shero_orders_api_key", "")
    assert await wo.summary(periods.resolve("30", tz="America/New_York")) is None


async def test_smo_india_never_gets_the_card(api):
    with tenants.use(tenants.DST):
        assert await wo.summary(periods.resolve("30", tz="Asia/Kolkata")) is None
    assert api.calls == []


async def test_summary_adds_up_the_parts_and_reads_only_the_website_channel(api):
    api.answer = lambda path, params: (200, {
        "completed": {"orders": 2, "items": 5, "mrp": 40.5, "discount": 4, "total_paid": "50.25"},
        "cancelled": {"orders": 1, "items": 1, "mrp": 9, "discount": 0, "total_paid": 10},
        "open_orders": 3})
    rng = periods.resolve("custom", "2026-01-01", "2026-04-10", tz="America/New_York")
    got = await wo.summary(rng)
    assert [p["channel"] for _, p in api.calls] == ["website", "website"]
    assert got.completed.orders == 4 and got.completed.total_paid == Decimal("100.50")
    assert got.cancelled.orders == 2 and got.open_orders == 6
    assert got.average == Decimal("25.125")


async def test_all_time_asks_for_a_range(api):
    got = await wo.summary(periods.resolve("all", tz="America/New_York"))
    assert got.needs_range and api.calls == []


async def test_a_refused_key_says_what_to_do(api):
    api.answer = lambda path, params: (401, {"error": {"code": "invalid_api_key", "message": "x"}})
    got = await wo.summary(periods.resolve("30", tz="America/New_York"))
    assert "refused" in got.error and "Shero tech" in got.error


def _ours(number, stage="Delivered", total="20.00", slot=None, test=False, phone="1732555" + "0142"):
    at = datetime(2026, 12, 10, 18, tzinfo=timezone.utc)
    return wo.Ours(order_number=number, stage=stage, total=Decimal(total), paid_at=at,
                   created_at=at, slot_starts_at=slot or at, phone_last4=phone[-4:],
                   marked_test=test)


def _theirs(number, bucket="completed", status="delivered", total=20, day="2026-12-10",
            phone="••••0142"):
    return {"id": number, "channel": "smo", "status": status, "bucket": bucket, "total": total,
            "counted_on": day, "customer": {"phone": phone}}


def test_compare_pairs_orders_and_names_every_difference():
    ours = [_ours("SMO-1"), _ours("SMO-2", total="25.00"), _ours("SMO-3", stage="Cancelled"),
            _ours("SMO-4"), _ours("SMO-5", test=True), _ours("SMO-6", phone="17325559999")]
    theirs = [_theirs("smo-1"), _theirs("SMO-2"), _theirs("SMO-3"), _theirs("SMO-7"),
              _theirs("SMO-6"), _theirs("SMO-8", day="2026-11-01")]
    got = wo.compare(ours, theirs, date(2026, 12, 1), date(2026, 12, 12))
    assert got["matched"] == 4 and got["matched_clean"] == 1
    assert [o["order"] for o in got["only_ours"]] == ["SMO-4"]          # SMO-5 is a test order
    assert [o["order"] for o in got["only_website"]] == ["SMO-7"]       # SMO-8 is out of range
    problems = {d["order"]: d["problems"] for d in got["differ"]}
    assert problems["SMO-2"] == ["total: ours 25.00, website 20.00"]
    assert problems["SMO-3"][0].startswith("status: ours Cancelled (cancelled), website delivered")
    assert problems["SMO-6"] == ["customer phone differs"]


def test_test_payments_and_unpaid_orders_are_only_a_problem_if_the_website_counts_them():
    # 15 Dec live run: two test-page orders (nobody charged) were listed as
    # "only ours", and three expired-link orders the website counts as open or
    # cancelled were listed as "only the website's".
    sim = _ours("SMO-T")
    sim.test_payment = True
    unpaid_quiet = _ours("SMO-U1", stage="Pending Payment")
    unpaid_quiet.paid = False
    unpaid_counted = _ours("SMO-U2", stage="Cancelled", total="31.85")
    unpaid_counted.paid = False
    got = wo.compare([sim, unpaid_quiet, unpaid_counted],
                     [_theirs("SMO-U2", bucket="cancelled", status="cancelled", total=31.85)],
                     date(2026, 12, 1), date(2026, 12, 12))
    assert got["only_ours"] == [] and got["only_website"] == []
    assert got["differ"] == [{"order": "SMO-U2", "problems": [
        "never paid (ours: Cancelled), the website counts it as cancelled 31.85"]}]


def test_compare_counts_a_completed_order_on_its_eastern_delivery_day():
    # Delivered at 03:00 UTC on 11 Dec = 22:00 on 10 Dec in New York.
    late = _ours("SMO-9", slot=datetime(2026, 12, 11, 3, tzinfo=timezone.utc))
    got = wo.compare([late], [_theirs("SMO-9", day="2026-12-11")],
                     date(2026, 12, 1), date(2026, 12, 12))
    assert got["differ"] == [{"order": "SMO-9", "problems": ["day: ours 2026-12-10, website 2026-12-11"]}]


async def test_reconcile_reads_our_paid_orders_and_every_page_of_theirs(api, session, outlet):
    paid = datetime(2026, 12, 9, 17, tzinfo=timezone.utc)
    for n, (stage, status) in enumerate(((OrderStage.DELIVERED, PaymentStatus.PAID),
                                         (OrderStage.PENDING_PAYMENT, PaymentStatus.LINK_SENT))):
        person = Customer(whatsapp_number=f"1732555{n}142", name=f"Rec {n}", created_at=paid)
        session.add(person)
        await session.flush()
        session.add(Order(order_number=f"SMO-R{n}", customer_id=person.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal("30"), total=Decimal("33.50"),
                          payment_status=status, stage=stage, created_at=paid,
                          paid_at=paid if status == PaymentStatus.PAID else None,
                          slot_starts_at=paid))
    await session.flush()

    def answer(path, params):
        assert path == "/v1/orders" and params["channel"] == "smo"
        if params["offset"] == "0":
            return 200, {"orders": [_theirs("SMO-R0", total=33.5, day="2026-12-09")],
                         "has_more": True}
        return 200, {"orders": [_theirs("SMO-X", day="2026-12-09")], "has_more": False}

    api.answer = answer
    got = await wo.reconcile(session, date(2026, 12, 1), date(2026, 12, 12))
    assert got["matched"] == 1 and got["matched_clean"] == 1 and got["differ"] == []
    assert got["only_ours"] == []                           # the unpaid order is not compared
    assert [o["order"] for o in got["only_website"]] == ["SMO-X"]
    assert len(api.calls) == 2


async def test_reconcile_without_a_key_says_so(session, monkeypatch):
    monkeypatch.setattr(settings, "shero_orders_api_key", "")
    got = await wo.reconcile(session, date(2026, 12, 1), date(2026, 12, 2))
    assert "not connected" in got["error"]


def _client(session) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True, role="admin")
    return TestClient(app, follow_redirects=False)


def test_dashboard_shows_the_website_cards(api, session):
    api.answer = lambda path, params: (200, {
        "completed": {"orders": 17, "items": 109, "mrp": 1119.33, "discount": 150.16,
                      "total_paid": 1207.73},
        "cancelled": {"orders": 2, "items": 12, "mrp": 124.85, "discount": 10.99,
                      "total_paid": 156.33},
        "open_orders": 5})
    html = _client(session).get("/admin/?range=custom&from=2026-12-01&to=2026-12-12").text
    assert 'data-tile-group="website"' in html and "data-website-orders" in html
    block = html.split('data-tile-group="website"', 1)[1]
    assert "$1207.73" in block and "$150.16" in block and "2 / 5" in block
    assert "01 Dec – 12 Dec 2026, US Eastern days" in block


def test_dashboard_has_no_website_group_without_a_key(session, monkeypatch):
    monkeypatch.setattr(settings, "shero_orders_api_key", "")
    html = _client(session).get("/admin/?range=30").text
    assert 'data-tile-group="website"' not in html
