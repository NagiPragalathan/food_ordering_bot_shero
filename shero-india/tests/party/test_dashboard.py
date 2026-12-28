"""The Dashboard laid out as SMO India's, on Party Orders' own figures: every
breakdown adds up to its card, uploads stay out of the conversion, the targets
are Party Orders' own, and spend per lead is never worked out on part of a
month's spend."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio

from app.db.models import PartyOrder
from app.party import config, dashboard, reports, rules
from app.party import content as c
from tests.party.test_admin import PAGE, _card
from tests.party.test_marketing_cards import login

TODAY = date(2031, 3, 20)
FIRST, LAST = date(2031, 3, 1), date(2031, 3, 31)
MARCH = "range=custom&from=2031-03-01&to=2031-03-31"
_count = iter(range(10_000))


def at(day: int, month: int = 3, hour: int = 6) -> datetime:
    return datetime(2031, month, day, hour, tzinfo=timezone.utc)


def order(phone: str, came: datetime, paid: datetime | None = None, amount: int = 1000,
          **more) -> PartyOrder:
    n = next(_count)
    return PartyOrder(number=f"PO-DASH-{n}", token=f"dash-{n}", whatsapp_number=phone,
                      created_at=came, last_activity_at=paid or came, paid_at=paid,
                      amount_paid=Decimal(amount) if paid else None, total=Decimal(amount),
                      **{"stage": c.CONFIRMED if paid else c.NEW, **more})


@pytest_asyncio.fixture
async def march(session, cfg):
    """Asha paid in February and again in March; Bala's first order is in
    March, delivered; Chitra's too, its party passed; Deepa only asked; two
    people were uploaded, one of them paid. A test payment never counts."""
    session.add_all([
        order("919876540001", at(1, 2), at(2, 2), 500),
        order("9876540001", at(4), at(5), 2000, event_date=date(2031, 3, 25)),
        order("919876540002", at(4), at(6), 3000, event_date=date(2031, 3, 8), stage=c.DELIVERED,
              delivered_at=at(8), source="Meta ad"),
        order("919876540003", at(6), at(6), 1000, event_date=date(2031, 3, 10)),
        order("919876540004", at(7), stage=c.CART),
        order("919876540005", at(7), source="Upload: May"),
        order("919876540006", at(7), at(9), 4000, source="Upload", event_date=None),
        order("919876540007", at(7), at(9), 9000, test_payment=True),
    ])
    await session.flush()


async def built(session, cfg, first=FIRST, last=LAST, by="paid", *, ads=None, gads=None) -> dict:
    from app.party.admin import _between
    real = [PartyOrder.paid_at.is_not(None), PartyOrder.test_payment.is_(False),
            *_between(first, last, by, cfg.tz)]
    return await dashboard.build(
        session, cfg, first=first, last=last, by=by, real=real,
        came=reports.created_between(first, last, cfg.tz), today=TODAY,
        funnel=await reports.funnel(session, first, last, cfg.tz), gads=gads, ads=ads)


async def test_the_breakdowns_add_up_to_the_cards(session, cfg, march):
    d = await built(session, cfg)
    assert (d["confirmed"], d["revenue"], d["delivered"]) == (4, Decimal("10000.00"), 1)
    assert d["mix"]["new"]["orders"] == 3 and d["mix"]["repeat"]["orders"] == 1  # Asha, by 10 digits
    assert d["mix"]["new"]["revenue"] + d["mix"]["repeat"]["revenue"] == d["revenue"]
    parts = {p["key"]: p["count"] for p in d["status"]["parts"]}
    assert parts == {"delivered": 1, "coming": 2, "late": 1} and len(d["status"]["late"]) == 1
    assert sum(p["amount"] for p in d["status"]["parts"]) == d["revenue"]
    assert sum(r["revenue"] for r in d["cuisines"]) == d["revenue"]
    assert sum(r["orders"] for r in d["cuisines"]) == d["confirmed"]
    assert sum(r["leads"] for r in d["sources"]) == d["leads"] == 7
    assert sum(r["row"].revenue for r in d["days"]) == d["revenue"]
    assert sum(r["row"].leads for r in d["days"]) == d["leads"]
    assert d["days"][0]["day"] > d["days"][-1]["day"]
    assert d["spend"] is None


async def test_conversion_leaves_uploaded_people_out(session, cfg, march):
    d = await built(session, cfg)
    assert (d["leads"], d["uploaded"], d["own_leads"]) == (7, 2, 5)
    assert (d["conversion"].part, d["conversion"].whole) == (3, 5)


async def test_each_lead_is_in_one_funnel(session, cfg, march):
    funnels = (await built(session, cfg))["funnels"]
    assert {k: f["total"] for k, f in funnels.items()} == {"new": 4, "again": 1, "uploaded": 2}
    counts = [s["count"] for s in funnels["new"]["steps"]]
    assert counts == sorted(counts, reverse=True) and counts[-1] == 2     # the test payment is not paid


async def test_by_event_date_an_order_without_one_is_said_to_have_no_day(session, cfg, march):
    d = await built(session, cfg, None, None, "event")
    assert d["confirmed"] == 5 and d["undated"] == 2
    assert sum(r["row"].booked for r in d["days"]) == 3


async def test_typed_spend_is_divided_for_whole_months_only(session, cfg, march):
    cfg.ad_spend = {"2031-03": Decimal("5000")}
    ads = {"months": ["Mar 2031"], "total": Decimal("5000"), "entered": []}
    whole = (await built(session, cfg, ads=ads))["spend"]
    assert whole["cpl"] == Decimal("1000.00") and whole["roas"] is not None
    # A month's spend over a week's leads would be a wrong CPL: none is shown.
    week = (await built(session, cfg, date(2031, 3, 3), date(2031, 3, 9), ads=ads))["spend"]
    assert week["partial"] and week["cpl"] is None and week["roas"] is None
    # ...nor when one of the months has no amount.
    two = (await built(session, cfg, date(2031, 2, 1), LAST, ads=ads))["spend"]
    assert two["partial"] and two["cpl"] is None


async def test_the_page_shows_the_same_figures(session, cfg, march, client):
    login(client, "admin")
    page = client.get(f"{PAGE}?{MARCH}").text
    for label, value in (("Total leads", "7"), ("Confirmed orders", "4"), ("Delivered orders", "1"),
                         ("New orders", "3"), ("Repeat orders", "1"), ("Revenue", rules.show(10000)),
                         ("Average order", rules.show(2500))):
        assert _card(page, label) == value, label
    for part in ("data-order-status", "data-customer-mix", "data-rnr", "data-cuisine-contribution",
                 "data-day-wise", "data-funnels", "data-party-lead-sources", "data-kpi-weeks"):
        assert part in page, part


async def test_ranges_and_the_older_links(session, cfg, march, client):
    login(client, "admin")
    assert "by the day paid" in client.get(PAGE).text
    # From-To without a range is a link from before the ranges: the event date.
    old = client.get(f"{PAGE}?from=2031-03-08&to=2031-03-08").text
    assert "by the event date" in old and _card(old, "Confirmed orders") == "1"
    assert _card(client.get(f"{PAGE}?range=today").text, "Confirmed orders") == "0"
    leads = client.get(f"{PAGE}?tab=orders&view=all&by=lead&from=2031-03-04&to=2031-03-04").text
    assert len(set(re.findall(r"PO-DASH-\d+", leads))) == 2


async def test_an_executive_gets_the_cards_without_spend(session, cfg, march, client):
    login(client, "executive")
    page = client.get(f"{PAGE}?{MARCH}").text
    assert _card(page, "Revenue") == rules.show(10000)
    for hidden in ("Ad spend", "Google Ads", ">CPL<", ">ROAS<", "Cost per order", "#targets"):
        assert hidden not in page, hidden
    assert client.post(f"{PAGE}/targets", data={"target_repeat": "20"}).status_code == 403


async def test_targets_are_saved_and_compared_with(session, cfg, march, client):
    login(client, "admin")
    form = {"month": ["2031-03", "2031-04"], "orders": ["40", ""], "revenue": ["5,00,000", ""],
            "target_conversion": "5%", "target_repeat": ""}
    assert client.post(f"{PAGE}/targets", data=form).status_code == 303
    saved = await config.load(session, fresh=True)
    assert saved.targets == {"2031-03": {"orders": Decimal("40"), "revenue": Decimal("500000")}}
    assert saved.target_conversion == Decimal("5") and saved.target_repeat is None
    run = (await built(session, saved))["rnr"]
    assert run is not None and "40" in client.get(f"{PAGE}?{MARCH}").text

    for bad in ({**form, "orders": ["4.5", ""]}, {**form, "revenue": ["lots", ""]},
                {**form, "target_conversion": "140"}):
        client.post(f"{PAGE}/targets", data=bad)
        assert (await config.load(session, fresh=True)).targets == saved.targets


async def test_open_leads_are_not_a_false_zero_by_the_day_paid(session, cfg, march, client):
    """An unpaid order has no paid date: it is counted on the day it came in."""
    login(client, "admin")
    page = client.get(f"{PAGE}?{MARCH}&by=paid").text
    assert _card(page, "Open leads") == "2"                    # Deepa, and one uploaded
    link = page.split('data-party-stages', 1)[1].split("</div>", 1)[0]
    assert "by=lead" in link
