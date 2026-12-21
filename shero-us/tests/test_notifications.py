"""The team's notifications (core/alerts.py, services/notify.py, the bell and
its page): which log lines become one, whose bell they go to, and that a
repeat adds to the count instead of a new line."""

from __future__ import annotations

import contextlib

import pytest
import structlog

from app.core import alerts, tenants
from app.core.logging import configure_logging
from app.services import notify
from tests.sft.test_admin import admin  # noqa: F401 - the fixture


@pytest.fixture(autouse=True)
def empty_queue():
    alerts.QUEUE.clear()
    yield
    alerts.QUEUE.clear()


@pytest.fixture
def saved(session, monkeypatch):
    """flush() saving into the test database, whichever business."""
    @contextlib.asynccontextmanager
    async def scope():
        yield session

    monkeypatch.setattr(notify, "session_scope", scope)
    return session


# --- which log lines are notifications --------------------------------------------------
def test_a_listed_event_is_a_notification_with_ids_only():
    got = alerts.entry("shadowfax_booking_failed", "error",
                       {"order_number": "DST-261204-AB12C", "error": "pincode not serviceable",
                        "whatsapp_number": "919840012345", "number_tail": "2345",
                        "text": "what the customer wrote"})
    assert (got["area"], got["kind"], got["level"]) == ("smo", "delivery", "urgent")
    assert got["title"] == "Shadowfax booking failed"
    assert got["detail"] == "Order: DST-261204-AB12C · Error: pincode not serviceable"
    assert "9840012345" not in str(got) and "customer wrote" not in str(got)
    assert got["ref"] == "shadowfax_booking_failed:DST-261204-AB12C"


@pytest.mark.parametrize("event, level, area, kind", [
    ("payment_amount_mismatch", "error", "smo", "money"),
    ("sft_paid_twice", "warning", "sft", "money"),
    ("sft_attention_raised", "info", "sft", "people"),
    ("payment_success", "info", "smo", "people"),
    ("some_new_job_failed", "error", "smo", "system"),       # not listed: every error is one
    ("sft_nudge_failed", "error", "sft", "system"),
])
def test_what_each_event_becomes(event, level, area, kind):
    got = alerts.entry(event, level, {})
    assert (got["area"], got["kind"]) == (area, kind)


def test_talk_to_us_reaches_the_team_bell():
    # Gallabox has no API to put a chat in an agent's inbox, so the bell (and
    # its browser push) is how the team learns a customer is waiting for them.
    got = alerts.entry("handed_over_to_agent", "info",
                       {"customer_id": "c-123", "key": "main_menu"})
    assert (got["kind"], got["title"]) == ("people", "A customer asked to talk to the team")
    assert got["ref"] == "handed_over_to_agent:c-123" and got["detail"] == "Step: main_menu"
    assert notify.link_for(got) == "/admin/customers"


async def test_the_handover_calls_no_gallabox_route(monkeypatch):
    from app.integrations.gallabox.client import GallaboxClient

    called = []

    async def post(self, *a, **k):
        called.append(a)
        return {}

    monkeypatch.setattr(GallaboxClient, "post", post)
    assert await GallaboxClient().handover_to_agent("15550001111", note="x") == {}
    assert called == []


@pytest.mark.parametrize("event, level", [
    ("image_fetch_failed", "warning"), ("upstream_call", "info"), ("whatsapp_sent", "info"),
    ("notification_save_failed", "warning"),
])
def test_ordinary_lines_are_not_notifications(event, level):
    assert alerts.entry(event, level, {}) is None


def test_money_is_always_urgent_and_a_new_order_is_not():
    assert alerts.entry("sft_paid_twice", "warning", {})["level"] == "urgent"
    assert alerts.entry("payment_success", "info", {})["level"] == "info"


def test_the_log_itself_queues_them():
    configure_logging()
    assert alerts.capture in structlog.get_config()["processors"]
    log = structlog.get_logger("test")
    with tenants.use(tenants.DST):
        log.error("shiprocket_booking_failed", order_number="DST-1", error="no rider")
    log.info("upstream_call", service="gallabox")
    assert [(e["tenant"], e["event"]) for e in alerts.QUEUE] == [("dst", "shiprocket_booking_failed")]


def test_a_broken_log_line_never_breaks_logging(monkeypatch):
    class Unprintable:
        def __str__(self):
            raise RuntimeError("no text")

    line = {"event": "some_job_failed", "level": "error", "error": Unprintable()}
    assert alerts.capture(None, "error", line) is line           # shown without that field
    assert alerts.QUEUE.pop()["detail"] == ""
    # Whatever goes wrong inside, the log line passes through and nothing is raised.
    monkeypatch.setattr(alerts, "entry", lambda *a: 1 / 0)
    assert alerts.capture(None, "error", {"event": "x"}) == {"event": "x"}
    assert alerts.capture(None, "error", {"event": object()}) is not None
    assert not alerts.QUEUE


@pytest.mark.parametrize("error, shown", [
    # What Gallabox answered, echoing the customer's number: only its message is kept.
    ('[gallabox] POST /messages/whatsapp returned 421: {"status":"MISDIRECTED_REQUEST",'
     '"message":"User opted out of marketing template message","recipient":{"phone":"919840012345",'
     '"name":"Priya Raman"}}',
     "[gallabox] POST /messages/whatsapp returned 421: User opted out of marketing template message"),
    ('Shiprocket refused: {"message":"Invalid phone 9840012345 for priya@example.com"}',
     "Shiprocket refused: Invalid phone [number] for [email]"),
    ("network error calling https://api.x.test/v1/contacts/+1 (732) 555-0101: timed out",
     "network error calling https://api.x.test/v1/contacts/[number]: timed out"),
    ("database is locked", "database is locked"),
    ("pincode 600119 is not serviceable", "pincode 600119 is not serviceable"),     # 6 digits: kept
    ('{"error":"truncated body with 919840012345 and no closing', ""),
])
def test_an_error_never_carries_a_phone_number_or_an_email(error, shown):
    got = alerts.entry("nudge_send_failed", "warning", {"template": "smo_m1_08", "error": error})
    assert got["detail"] == "Template: smo_m1_08" + (f" · Error: {shown}" if shown else "")
    for secret in ("9840012345", "Priya", "priya@", "555-0101"):
        assert secret not in str(got)


def test_a_zero_is_shown_and_an_empty_value_is_not():
    got = alerts.entry("payment_amount_mismatch", "error",
                       {"order_number": "US-1", "paid": 0, "expected": "42.50", "reason": ""})
    assert got["detail"] == "Order: US-1 · Paid: 0 · Expected: 42.50"


# --- saving ----------------------------------------------------------------------------
async def test_a_repeat_adds_to_the_count_until_it_is_read(saved):
    for _ in range(3):
        alerts.QUEUE.append(alerts.entry("sft_paid_twice", "warning", {"lead_id": "L1"}))
    alerts.QUEUE.append(alerts.entry("payment_success", "info", {"order_number": "US-1"}))
    assert await notify.flush() == 4
    rows, by_kind = await notify.listing(saved, "sft")
    assert [(r.event, r.count, r.level) for r in rows] == [("sft_paid_twice", 3, "urgent")]
    assert by_kind == {"money": 1}
    assert await notify.unread(saved, "sft") == {"unread": 1, "urgent": 1}
    assert await notify.unread(saved, "smo") == {"unread": 1, "urgent": 0}

    # Read, then it happens again: a new line, not the read one's count.
    assert await notify.mark_read(saved, "sft", "Ops") == 1
    alerts.QUEUE.append(alerts.entry("sft_paid_twice", "warning", {"lead_id": "L1"}))
    await notify.flush()
    rows, _ = await notify.listing(saved, "sft", show="all")
    assert sorted((r.count, r.read_by) for r in rows) == [(1, None), (3, "Ops")]


async def test_where_a_notification_leads(saved):
    alerts.QUEUE.extend([
        alerts.entry("payment_amount_mismatch", "error", {"order_number": "US-261204-AB 1"}),
        alerts.entry("sft_attention_raised", "info", {"lead_id": "5b79f5d1-8273"}),
    ])
    await notify.flush()
    links = {r.event: r.link for r in (await notify.listing(saved, "smo"))[0]}
    links.update({r.event: r.link for r in (await notify.listing(saved, "sft"))[0]})
    assert links == {"payment_amount_mismatch": "/admin/orders?q=US-261204-AB%201",
                     "sft_attention_raised": "/admin/sft/leads/5b79f5d1-8273"}


async def test_a_failed_save_loses_the_entries_not_the_job(monkeypatch):
    @contextlib.asynccontextmanager
    async def broken():
        raise RuntimeError("database is locked")
        yield

    monkeypatch.setattr(notify, "session_scope", broken)
    alerts.QUEUE.append(alerts.entry("some_job_failed", "error", {}))
    alerts.QUEUE.append(alerts.entry("some_job_failed", "error", {}))
    # Kept for the next pass (as one entry that happened twice)...
    assert await notify.flush() == 0
    assert [(e["tries"], e["times"]) for e in alerts.QUEUE] == [(1, 2)]
    assert await notify.flush() == 0 and [e["tries"] for e in alerts.QUEUE] == [2]
    # ...and given up on after MAX_TRIES, so the queue never grows for ever.
    assert await notify.flush() == 0 and not alerts.QUEUE


async def test_a_burst_of_one_error_is_one_write(saved):
    for _ in range(300):
        alerts.QUEUE.append(alerts.entry("integration_error", "error", {"error": "gallabox is down"}))
    writes = []
    real = notify.save

    async def counted(session, entry, times=1):
        writes.append(times)
        return await real(session, entry, times)

    notify_save, notify.save = notify.save, counted
    try:
        assert await notify.flush() == 300
    finally:
        notify.save = notify_save
    assert writes == [300]
    rows = await notify.system_errors(saved)
    assert [(r["times"], r["urgent"]) for r in rows] == [(300, True)]


# --- each business has its own -----------------------------------------------------------
def test_whose_bells_a_business_has():
    # SMO US: its orders, SFT and Party Orders
    assert list(notify.areas()) == ["smo", "sft", "party"]
    with tenants.use(tenants.DST):
        assert list(notify.areas()) == ["smo"]                    # SMO India: no SFT, no party
        assert notify.area("sft") == "smo"
        assert notify.area("party") == "smo"


def test_party_events_have_their_own_bell():
    from app.core import alerts

    assert alerts.area_of("party_needs_executive") == "party"
    assert alerts.area_of("sft_paid") == "sft"
    assert alerts.area_of("payment_amount_mismatch") == "smo"     # an everyday order's


async def test_the_page_the_bell_and_marking_read(admin, saved):  # noqa: F811
    alerts.QUEUE.extend([
        alerts.entry("shadowfax_booking_failed", "error", {"order_number": "US-1", "error": "no rider"}),
        alerts.entry("payment_success", "info", {"order_number": "US-2"}),
        alerts.entry("sft_attention_raised", "info", {"lead_id": "abc"}),
    ])
    # The bell only reads: nothing is saved until the scheduler's pass.
    assert admin.get("/admin/notifications/count").json() == {"unread": 0, "urgent": 0}
    assert len(alerts.QUEUE) == 3
    await notify.flush()
    assert admin.get("/admin/notifications/count").json() == {"unread": 2, "urgent": 1}
    assert admin.get("/admin/notifications/count?area=sft").json() == {"unread": 1, "urgent": 0}

    page = admin.get("/admin/notifications").text
    assert "Shadowfax booking failed" in page and "New paid order" in page
    assert "An SFT lead needs the team" not in page               # SFT's is not Orders'
    assert "data-bell" in page
    only_money = admin.get("/admin/notifications?kind=money").text
    assert "All caught up." in only_money

    sft = admin.get("/admin/notifications?area=sft").text
    assert "An SFT lead needs the team" in sft and "data-sft-sidebar" in sft
    assert "Shadowfax booking failed" not in sft

    # Open: marked read, and on to the order.
    row = (await notify.listing(saved, "smo", kind="delivery"))[0][0]
    opened = admin.post("/admin/notifications/read",
                        data={"area": "smo", "one": str(row.id), "go": row.link})
    assert opened.status_code == 303 and opened.headers["location"] == "/admin/orders?q=US-1"
    assert admin.get("/admin/notifications/count").json() == {"unread": 1, "urgent": 0}
    # Never a redirect off the admin.
    row = (await notify.listing(saved, "smo"))[0][0]
    away = admin.post("/admin/notifications/read",
                      data={"area": "smo", "one": str(row.id), "go": "//evil.example"})
    assert "evil" not in away.headers["location"]
    # Mark all: only this area's.
    admin.post("/admin/notifications/read", data={"area": "smo"})
    assert admin.get("/admin/notifications/count?area=sft").json()["unread"] == 1


def test_every_page_has_the_bell(admin):  # noqa: F811
    assert 'data-bell-count="http://testserver/admin/notifications/count"' in admin.get("/admin/orders").text
    assert "notifications/count?area=sft" in admin.get("/admin/sft?tab=leads").text
    assert 'data-bell-count="http://testserver/dst/admin/notifications/count"' in \
        admin.get("/dst/admin/orders").text


# --- the bot's own errors: for the developers, never the business ------------------------
HANDOVER = ('[gallabox] POST /conversations/assign returned 404: <!DOCTYPE html> <html lang="en"> '
            '<head> <meta charset="utf-8"> <title>Error</title> </head> <body> <pre>Cannot POST '
            '/devapi/conversations/assign</pre> </body> </html>')


def test_an_error_page_is_never_shown_as_it_came():
    """Production, 8 Dec 2026: a notification showed Gallabox's whole HTML
    error page."""
    got = alerts.entry("handover_failed", "error", {"error": HANDOVER})
    assert got["detail"] == "Error: [gallabox] POST /conversations/assign returned 404 (an error page)"
    assert "<" not in got["detail"] and "DOCTYPE" not in got["detail"]


async def test_a_technical_error_is_kept_but_never_on_the_dashboard(admin, saved):  # noqa: F811
    alerts.QUEUE.extend([
        alerts.entry("handover_failed", "error", {"error": HANDOVER}),
        alerts.entry("sft_nudge_job_failed", "error", {"error": "database is locked"}),
        alerts.entry("shadowfax_booking_failed", "error", {"order_number": "US-1", "error": "no rider"}),
    ])
    await notify.flush()
    # The bell and the page: what the team can act on, and nothing else.
    assert admin.get("/admin/notifications/count").json() == {"unread": 1, "urgent": 1}
    assert admin.get("/admin/notifications/count?area=sft").json() == {"unread": 0, "urgent": 0}
    for path in ("/admin/notifications", "/admin/notifications?show=all",
                 "/admin/notifications?kind=system", "/admin/notifications?area=sft&show=all"):
        page = admin.get(path).text
        assert "handover" not in page.lower() and "follow-up job failed" not in page
        assert "Bot &amp; system" not in page and "Bot & system" not in page
    assert "Shadowfax booking failed" in admin.get("/admin/notifications").text
    # "Mark all as read" does not touch them: they are still there for the developers.
    admin.post("/admin/notifications/read", data={"area": "smo"})
    admin.post("/admin/notifications/read", data={"area": "sft"})
    errors = await notify.system_errors(saved)
    assert sorted((e["event"], e["area"], e["read"]) for e in errors) == [
        ("handover_failed", "Orders", False),
        ("sft_nudge_job_failed", "Shero Food Training", False)]
    assert all("<" not in e["detail"] for e in errors)
