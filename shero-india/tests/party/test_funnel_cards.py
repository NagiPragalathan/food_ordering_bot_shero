"""The Dashboard's funnel cards (reports.funnel): lead to qualified,
qualified to order, average order value, repeat orders, executive conversion
and response time, retargeting recovery and paid orders by event type, for
the party orders started between the dashboard's dates."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.party import orders, payments, reports, rules
from app.party import content as c

PAGE = "/dst/admin/party"
IST = ZoneInfo("Asia/Kolkata")
IN_RANGE = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
DECEMBER = (date(2026, 12, 1), date(2026, 12, 31))


async def _lead(session, number: str, *, stage: str = c.NEW, reached=(), paid: str | None = None,
                test: bool = False, event_type: str | None = None,
                created: datetime = IN_RANGE, paid_at: datetime | None = None,
                nudges: dict | None = None):
    """A party order started at `created`, that reached `reached` and is at
    `stage`; paid `paid` rupees when given."""
    order = await orders.create(session, number)
    order.created_at = created
    order.stage = stage
    order.stage_times = {s: created.isoformat() for s in (c.NEW, *reached, stage)}
    order.event_type = event_type
    order.nudges_sent = nudges or {}
    if paid is not None:
        order.paid_at = paid_at or created + timedelta(hours=2)
        order.amount_paid = order.total = Decimal(paid)
        order.payment_status, order.test_payment = payments.PAID, test
    await session.flush()
    return order


def _card(result: dict, key: str) -> dict:
    return next(card for card in result["cards"] if card["key"] == key)


def test_the_cards_count_and_say_dash_when_there_is_nothing():
    assert reports.percent(1, 0) == "—" and reports.percent(1, 3) == "33%"
    assert reports.percent(2, 2) == "100%"
    assert reports.duration(None) == "—" and reports.duration(45) == "45 min"
    assert reports.duration(125) == "2 h 5 min" and reports.duration(180) == "3 h"
    assert reports.duration(0.4) == "0 min"


async def test_no_orders_shows_a_dash_on_every_card(session, cfg):
    result = await reports.funnel(session, *DECEMBER, IST)
    assert result["leads"] == 0 and result["event_types"] == []
    assert [card["value"] for card in result["cards"]] == ["—"] * 7


async def test_each_card_counts_as_its_hint_says(session, cfg):
    # A new lead whose silence became a task, closed when they came back: it
    # went to an executive, but the customer closed the task, not the team.
    a = await _lead(session, "919800000001", nudges={f"{c.NEW}:escalated": 1})
    await orders.event(session, a, "team", "For an executive", data={"task": True})
    await orders.event(session, a, "team", "Task closed", data={"minutes": 4000,
                                                                 "by": "the customer"})
    # Reached the menu after one reminder, not paid.
    await _lead(session, "919800000002", stage=c.MENU_VIEWED,
                reached=(c.DETAILS_PENDING, c.LOCATION_PENDING),
                nudges={c.MENU_VIEWED: 1, "feedback:waiting": 1})
    # Paid after two cart reminders.
    await _lead(session, "919800000003", stage=c.CONFIRMED, reached=(c.MENU_VIEWED, c.CART),
                paid="1000", event_type="Birthday", nudges={c.CART: 2})
    # A bulk order an executive quoted in 90 minutes; the number paid before (November).
    await _lead(session, "919800000004", stage=c.CONFIRMED, paid="900",
                created=datetime(2026, 11, 2, tzinfo=timezone.utc), event_type="Puja")
    d = await _lead(session, "919800000004", stage=c.CONFIRMED,
                    reached=(c.MENU_VIEWED, c.CART, c.BULK_REVIEW, c.QUOTE_SENT),
                    paid="3000", event_type="Wedding")
    await orders.event(session, d, "team", "For an executive", data={"task": True})
    await orders.event(session, d, "team", "Task closed", data={"minutes": 90, "by": "Ops"})
    # A test payment: qualified, but not a paid order.
    await _lead(session, "919800000005", stage=c.CONFIRMED, reached=(c.CART,), paid="500",
                test=True, event_type="Birthday")
    await session.flush()

    result = await reports.funnel(session, *DECEMBER, IST)
    assert result["leads"] == 5 and result["paid"] == 2        # November's order is not counted
    assert _card(result, "qualified")["value"] == "80%"         # 4 of 5 reached the menu
    assert "4 of 5 leads" in _card(result, "qualified")["hint"]
    assert _card(result, "converted")["value"] == "50%"         # 2 of the 4 paid for real
    assert _card(result, "aov")["value"] == rules.show(2000)    # (1000 + 3000) / 2
    assert _card(result, "repeat")["value"] == "50%"            # the Wedding's number paid before
    assert _card(result, "executive")["value"] == "50%"         # the new lead and the Wedding
    assert _card(result, "sla")["value"] == "1 h 30 min"        # the customer's close left out
    assert _card(result, "recovery")["value"] == "50%"          # reminded: menu, cart; cart paid
    assert result["event_types"] == [("Birthday", 1), ("Wedding", 1)]

    # The same orders by other dates: only November's.
    november = await reports.funnel(session, date(2026, 11, 1), date(2026, 11, 30), IST)
    assert november["leads"] == 1 and _card(november, "repeat")["value"] == "0%"
    assert november["event_types"] == [("Puja", 1)]


async def test_the_dates_are_the_business_local_days(session, cfg):
    # 30 Nov 19:00 UTC is 1 Dec 00:30 in India: a December lead.
    await _lead(session, "919800000011", created=datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc))
    assert (await reports.funnel(session, *DECEMBER, IST))["leads"] == 1
    assert (await reports.funnel(session, date(2026, 11, 1), date(2026, 11, 30), IST))["leads"] == 0
    assert (await reports.funnel(session, None, None, IST))["leads"] == 1


async def test_past_the_top_event_types_the_rest_are_other(session, cfg):
    for i, kind in enumerate(("Wedding", "Wedding", "Birthday", "Birthday", "Puja", "Office",
                              "Housewarming", "Engagement", None)):
        await _lead(session, f"91980000010{i}", stage=c.CONFIRMED, paid="100", event_type=kind)
    found = (await reports.funnel(session, *DECEMBER, IST))["event_types"]
    assert found[:2] == [("Birthday", 2), ("Wedding", 2)]
    assert len(found) == reports.TOP_EVENT_TYPES + 1 and found[-1] == ("Other", 3)


def test_reminders_sent_leave_the_marks_out():
    from app.db.models import PartyOrder

    order = PartyOrder(nudges_sent={c.CART: 2, c.MENU_VIEWED: 1, f"{c.CART}:escalated": 1,
                                    "feedback:waiting": 1, "bad": "x"})
    assert reports.reminders_sent(order) == 3
    assert reports.reminders_sent(PartyOrder(nudges_sent={})) == 0


async def test_the_dashboard_shows_the_funnel_row(session, cfg, client):
    await _lead(session, "919800000021", stage=c.CONFIRMED, reached=(c.MENU_VIEWED,),
                paid="2500", event_type="Birthday")
    await session.flush()
    page = client.get(f"{PAGE}?from=2026-12-01&to=2026-12-31").text
    assert "data-party-funnel" in page and "Orders started 2026-12-01 to 2026-12-31" in page
    for label in ("Lead → qualified", "Qualified → order", "Average order value",
                  "Repeat order rate", "Executive conversion", "Average response time",
                  "Retargeting recovery", "Paid orders by event type"):
        assert label in page, label
    card = re.search(r'data-party-funnel-card="aov".*?tabular-nums[^>]*>\s*([^<]*?)\s*</div>',
                     page, re.S)
    assert card and card.group(1) == rules.show(2500)
    assert re.search(r"Birthday</span>\s*<span[^>]*>1</span>", page)
    # Other dates: no leads, every card a dash.
    empty = client.get(f"{PAGE}?from=2027-02-01&to=2027-02-02").text
    assert "· 0 leads ·" in empty
    card = re.search(r'data-party-funnel-card="qualified".*?tabular-nums[^>]*>\s*([^<]*?)\s*</div>',
                     empty, re.S)
    assert card and card.group(1) == "—"
