"""The reorder funnel (services/reorder_funnel.py): how far customers who
already paid get with their next order, in the dates."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from app.db.models import Customer, Order, OrderStage, PaymentStatus
from app.services import reorder_funnel
from app.sft import periods


def utc(d, h=6):
    return datetime(2026, 12, d, h, tzinfo=timezone.utc)


def stamps(**days):
    names = {"cuisine": "Cuisine Selected", "cart": "Cart Created", "outlet": "Outlet Selected",
             "slot": "Slot Selected", "link": "Payment Link Sent"}
    return {names[k]: utc(d).isoformat() for k, d in days.items()}


async def person(session, phone, stamp, paid_days, test_days=()):
    c = Customer(whatsapp_number=phone, name=phone, stage_timestamps=stamp, created_at=utc(1, 1))
    session.add(c)
    await session.flush()
    for n, d in enumerate(list(paid_days) + list(test_days)):
        session.add(Order(order_number=f"R-{phone}-{n}", customer_id=c.id, items=[], item_count=1,
                          dish_total=Decimal("100"), total=Decimal("100"), currency="INR",
                          payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          paid_at=utc(d), marked_test=d in test_days))
    await session.flush()


async def test_reorder_steps_count_after_the_first_payment_and_in_the_dates(session):
    # Came back on 10 Dec and got to the kitchen step (no cuisine stamp: the web menu).
    await person(session, "919800000001", stamps(cart=10, outlet=10), [1])
    # Reordered on 11 Dec: every step.
    await person(session, "919800000002", stamps(cart=1), [1, 11])
    # Paid once; every stamp is from the first order: not back.
    await person(session, "919800000003", stamps(cuisine=1, cart=1, link=1), [1])
    # Came back, but before these dates.
    await person(session, "919800000004", stamps(link=3), [1])
    # Never paid: a new lead, not a reorder.
    await person(session, "919800000005", stamps(cart=10), [])
    # First order inside the dates: its steps (stamped up to the payment) are not a reorder.
    await person(session, "919800000007", stamps(cart=8, link=8), [8])
    # Second order a test: no reorder; its stamps are still a try.
    await person(session, "919800000006", stamps(slot=12), [1], test_days=[12])

    rng = periods.resolve("custom", "2026-12-05", "2026-12-15", tz="Asia/Kolkata")
    rows = {r["stage"]: r["count"] for r in await reorder_funnel.counts(session, rng)}
    assert rows == {"Came back to order again": 3, "Built a new cart": 3, "Picked a kitchen": 3,
                    "Picked a delivery slot": 2,
                    "Got a payment link": 1, "Paid again (reordered)": 1}


async def test_all_time_counts_every_return(session):
    await person(session, "919800000004", stamps(link=3), [1])
    await person(session, "919800000002", stamps(cart=1), [1, 11])
    rows = await reorder_funnel.counts(session, periods.resolve("all", None, None, tz="Asia/Kolkata"))
    assert [(r["stage"], r["count"]) for r in rows][::5] == [("Came back to order again", 2), ("Paid again (reordered)", 1)]
    assert rows[0]["percent"] == 100 and rows[-1]["percent"] == 50


async def test_each_step_names_its_customers_and_who_stopped_there(session):
    """Owner, 17 Dec 2026: each step with what it means and the actual
    customers in it, those who stopped there first."""
    await person(session, "919800000001", stamps(cart=10, outlet=10), [1])      # stops at kitchen
    await person(session, "919800000002", stamps(cart=1), [1, 11])              # paid again
    rng = periods.resolve("custom", "2026-12-05", "2026-12-15", tz="Asia/Kolkata")
    rows = {r["stage"]: r for r in await reorder_funnel.counts(session, rng)}
    kitchen = rows["Picked a kitchen"]
    assert kitchen["meaning"].startswith("Those who went on to pick a kitchen")
    assert [p["phone"] for p in kitchen["people"]] == ["0001", "0002"]          # stopped here first
    assert kitchen["stopped_here"] == 1 and kitchen["people"][0]["stopped"] == kitchen["step"]
    assert [p["phone"] for p in rows["Paid again (reordered)"]["people"]] == ["0002"]
    assert "already paid for an order before" in rows["Came back to order again"]["meaning"]
