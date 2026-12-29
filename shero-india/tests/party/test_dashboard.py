"""The Dashboard laid out as SMO India's, on Party Orders' own figures: every
breakdown adds up to its card, uploads stay out of the conversion, the targets
are Party Orders' own, and spend per lead is never worked out on part of a
month's spend."""

from __future__ import annotations

import io
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from openpyxl import load_workbook
from sqlalchemy import select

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


# --- what SMO India's Dashboard has besides (party/dashboard_more.py) ---------------

@pytest_asyncio.fixture
async def dishes(session, cfg, march):
    """A two-dish party menu, and dishes on Asha's March order and in Deepa's cart."""
    from app.party import menu as party_menu
    from app.party import orders
    menu = party_menu.PartyMenu(dishes=[
        party_menu.Dish(code="P1", name="Idli", cuisine="South Indian", sizes=[
            party_menu.Size(label="50 pcs", price=500), party_menu.Size(label="100 pcs", price=900)]),
        party_menu.Dish(code="P2", name="Paneer", cuisine="North Indian", sizes=[
            party_menu.Size(label="Tray", price=700, on_menu=False)])])
    await party_menu.save(session, menu, "test")

    def line(code, quantity, price):
        return {"retailer_id": code, "name": code, "quantity": quantity, "unit_price": price}
    found = {o.whatsapp_number: o for o in (await session.execute(
        select(PartyOrder).where(PartyOrder.created_at >= at(1)))).scalars()}
    asha, chitra, deepa = (found[n] for n in ("9876540001", "919876540003", "919876540004"))
    asha.items = [line("P1-50-pcs", 2, 500), line("P1-100-pcs", 1, 900), line("GONE", 1, 100)]
    asha.dish_total, asha.fulfilment = Decimal(2000), "preparing"
    asha.cuisines, deepa.cuisines = ["South Indian", "North Indian"], ["South Indian"]
    deepa.items, deepa.total = [line("P1-50-pcs", 1, 500)], Decimal(0)
    asha.discount = Decimal(100)
    for order_, minutes in ((asha, 90), (chitra, 30)):
        # A later update, and a note by hand, are not the first kitchen update.
        for after, text in ((minutes, "Preparing (by Meena)"), (minutes + 60, "Packed (by Meena)"),
                            (1, "Assigned to Meena")):
            event = await orders.event(session, order_, "team", text)
            event.at = order_.paid_at + timedelta(minutes=after)
    await session.flush()
    return found


async def test_more_detail(session, cfg, dishes):
    d = await built(session, cfg)
    more = d["more"]
    assert more["unpaid"] == {"count": 2, "amount": Decimal("1500.00"), "closed": 0}
    assert (more["kitchen"]["count"], more["kitchen"]["median"], more["kitchen"]["slowest"]) \
        == (2, 60, 90)
    # To deliver: Asha (preparing), Chitra and the uploaded one have no update.
    assert more["waiting"]["count"] == 3 and more["waiting"]["no_update"] == 2
    assert dict(more["waiting"]["steps"])["Preparing"] == 1
    assert (more["buyers"], more["buyers_new"], more["repeat_customers"]) == (4, 3, 1)
    # Lead conversion is over people, without uploads and test payments.
    assert (more["people_paid"], more["people"]) == (3, 5)
    assert [(r["order"].whatsapp_number, r["why"]) for r in more["stuck"]] \
        == [("919876540003", "Event day passed, not marked delivered")]


async def test_an_event_tomorrow_with_no_kitchen_update_is_stuck(session, cfg, dishes):
    asha = dishes["9876540001"]
    asha.event_date = TODAY + timedelta(days=1)
    await session.flush()
    stuck = (await built(session, cfg))["more"]["stuck"]
    assert asha not in [r["order"] for r in stuck]                 # the kitchen has started
    asha.fulfilment = None
    await session.flush()
    stuck = (await built(session, cfg))["more"]["stuck"]
    assert [r["why"] for r in stuck if r["order"] is asha] \
        == ["Event is tomorrow, no kitchen update yet"]


async def test_the_menu_charts(session, cfg, dishes):
    more = (await built(session, cfg))["more"]
    sold = more["dishes"]
    assert [(r["name"], r["quantity"], r["orders"], r["revenue"]) for r in sold["rows"]] == [
        ("Idli", 3, 1, Decimal("1900.00")), ("GONE", 1, 1, Decimal("100.00"))]
    assert sold["quantity"] == 4 and sum(g["quantity"] for g in sold["cuisines"]) == 4
    assert {r["name"]: r["live"] for r in more["live"]["rows"]} == {
        "South Indian": 1, "North Indian": 0}
    assert [(r["name"], r["count"]) for r in more["chosen"]] == [
        ("South Indian", 2), ("North Indian", 1)]


async def test_marketing_spend_needs_a_whole_spend(session, cfg, dishes):
    cfg.ad_spend = {"2031-03": Decimal("5000")}
    ads = {"months": ["Mar 2031"], "total": Decimal("5000"), "entered": []}
    assert (await built(session, cfg, ads=ads))["more"]["marketing"] == Decimal("5100")
    week = await built(session, cfg, date(2031, 3, 3), date(2031, 3, 9), ads=ads)
    assert week["more"]["marketing"] is None
    assert (await built(session, cfg))["more"]["marketing"] is None


async def test_the_page_has_every_section(session, cfg, dishes, client):
    login(client, "admin")
    page = client.get(f"{PAGE}?{MARCH}").text
    for part in ("data-party-more", "data-party-stuck", "data-party-conversion", "data-menu-live",
                 "data-party-dishes", "data-party-chosen", "data-party-to-deliver",
                 "data-party-recent", "data-kpi-arrange", "data-party-report"):
        assert part in page, part
    assert _card(page, "Not paid") == "2" and _card(page, "Time to kitchen") == "1 h"
    assert _card(page, "Dishes sold") == "4" and _card(page, "Repeat customers") == "1"
    login(client, "executive")
    page = client.get(f"{PAGE}?{MARCH}").text
    assert "data-party-conversion" in page
    for hidden in ("Total marketing spend", "data-kpi-arrange", "Cost per order"):
        assert hidden not in page, hidden


async def test_an_admin_arranges_the_cards_for_everyone(session, cfg, march, client):
    def shown(page):
        return re.findall(r'data-us-card="([^"]+)"', page.split("data-party-kpis", 1)[1])
    login(client, "admin")
    assert shown(client.get(PAGE).text)[:2] == ["ad-spend", "leads"]
    order_ = ["revenue", *(k for k in dashboard.KPI_KEYS if k != "revenue")]
    saved = client.post(f"{PAGE}/kpi-order", json={"order": order_})
    assert saved.json() == {"ok": True, "order": order_}
    assert shown(client.get(PAGE).text)[:2] == ["revenue", "ad-spend"]
    for bad in ({"order": ["revenue", "revenue"]}, {"order": ["nope"]}, {"order": []},
                {"order": [["x"]]}, {}, []):
        assert client.post(f"{PAGE}/kpi-order", json=bad).status_code == 400
    login(client, "executive")
    assert client.post(f"{PAGE}/kpi-order", json={"reset": True}).status_code == 403
    assert shown(client.get(PAGE).text)[:2] == ["revenue", "leads"]          # and no spend cards
    # Kept apart from the party settings the other tabs use.
    assert "kpi_order" not in (await config.load(session, fresh=True)).model_dump()
    login(client, "admin")
    assert client.post(f"{PAGE}/kpi-order", json={"reset": True}).json()["order"] \
        == list(dashboard.KPI_KEYS)


async def test_the_report_adds_up_to_the_cards(session, cfg, dishes, client):
    dishes["9876540001"].customer_name = "=1+1\x07"
    await session.flush()
    login(client, "admin")
    answer = client.get(f"{PAGE}/report.xlsx?{MARCH}&by=paid")
    assert answer.status_code == 200 and "party-report-2031-03-01" in \
        answer.headers["content-disposition"]
    book = load_workbook(io.BytesIO(answer.content))
    summary = {r[0]: r[1] for r in book["Summary"].iter_rows(min_row=9, values_only=True)}
    assert (summary["Total leads"], summary["Confirmed orders"], summary["Revenue"]) == (7, 4, 10000)
    assert "Ad spend" in summary
    head, *rows = book["Orders"].iter_rows(values_only=True)
    paid = head.index("Paid")
    assert len(rows) == 5 and sum(r[paid] for r in rows[:-1]) == rows[-1][paid] == 10000
    names = [cell for cell in book["Orders"]["C"] if cell.value == "=1+1"]
    assert len(names) == 1 and names[0].data_type == "s"                    # text, not a formula
    assert book["Leads"].max_row == 8
    login(client, "executive")
    book = load_workbook(io.BytesIO(client.get(f"{PAGE}/report.xlsx?{MARCH}").content))
    text = " ".join(str(v) for s in book for r in s.iter_rows(values_only=True) for v in r)
    for hidden in ("Ad spend", "ROAS", "CPL"):
        assert not re.search(rf"\b{hidden}\b", text.replace("not in the CPL", "")), hidden


async def test_an_empty_dashboard_and_report(session, cfg, client):
    login(client, "admin")
    assert "Nothing is stuck" in client.get(PAGE).text
    assert client.get(f"{PAGE}/report.xlsx").status_code == 200
