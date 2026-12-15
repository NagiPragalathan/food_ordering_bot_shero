"""The Dashboard's drop-off funnel and the Customers page's Stage filter count
"reached" one way (services/funnel): a step skipped still counts, the funnel
never goes up, and Converted is a real paid order on both, so a funnel figure,
the Stage dropdown's number and the list it opens are the same."""

from __future__ import annotations

import html as htmllib
import re
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.db.models import Customer, LeadStage, Order, OrderStage, PaymentStatus
from app.services import funnel as rule
from tests.admin.test_dashboard_range import admin  # noqa: F401  (signed-in admin client)

NOW = datetime.now(timezone.utc).isoformat()
S = LeadStage


@pytest.fixture
async def people(session, outlet):
    """Four customers who came in today:
    - Web Cart: went from the greeting to a web cart (no Details / Cuisine stamp);
    - Test Payer: Converted stamp, but the only paid order was marked a test;
    - Real Payer: a real paid order, with only some steps stamped;
    - Just Said Hi: New Enquiry only."""
    def person(n, name, stage, stamps):
        return Customer(whatsapp_number=f"1732555{n:02d}00", name=name, lead_stage=stage,
                        stage_timestamps={s: NOW for s in stamps})
    web = person(11, "Web Cart", S.CART_CREATED, [S.NEW_ENQUIRY, S.CART_CREATED])
    tester = person(12, "Test Payer", S.CONVERTED, [S.NEW_ENQUIRY, S.PAYMENT_LINK_SENT, S.CONVERTED])
    payer = person(13, "Real Payer", S.CONVERTED, [S.NEW_ENQUIRY, S.SLOT_SELECTED, S.CONVERTED])
    hi = person(14, "Just Said Hi", S.NEW_ENQUIRY, [S.NEW_ENQUIRY])
    session.add_all([web, tester, payer, hi])
    await session.flush()
    for n, who, test in ((1, tester, True), (2, payer, False)):
        session.add(Order(order_number=f"FUN-{n}", customer_id=who.id, outlet_id=outlet.id,
                          items=[], item_count=1, dish_total=Decimal("20"), total=Decimal("20"),
                          payment_status=PaymentStatus.PAID, stage=OrderStage.DELIVERED,
                          marked_test=test))
    await session.flush()


EXPECTED = {
    S.NEW_ENQUIRY: 4,
    S.DETAILS_CAPTURED: 3,      # Web Cart went past it; both payers did
    S.CUISINE_SELECTED: 3,
    S.CART_CREATED: 3,
    S.OUTLET_SELECTED: 2,
    S.SLOT_SELECTED: 2,
    S.PAYMENT_LINK_SENT: 2,     # Test Payer had the link; Real Payer paid
    S.CONVERTED: 1,             # a test payment is not a conversion
}


def dashboard_funnel(page: str) -> dict[str, tuple[int, str]]:
    block = page.split("Drop-off funnel", 1)[1].split("data-cuisines-chosen", 1)[0]
    return {stage: (int(n), htmllib.unescape(href)) for href, stage, n in re.findall(
        r'<a href="([^"]+)"[^>]*data-funnel-step>.*?font-medium text-stone-700">([^<]+)</span>'
        r'\s*<span class="tabular-nums text-stone-500">\s*(\d+)', block, re.S)}


def test_the_rule():
    assert rule.reached(S.DETAILS_CAPTURED, {S.CART_CREATED: NOW}, S.CART_CREATED, False)
    assert rule.reached(S.PAYMENT_LINK_SENT, {}, S.PAYMENT_ABANDONED, False)
    assert not rule.reached(S.CONVERTED, {S.CONVERTED: NOW}, S.CONVERTED, False)
    assert rule.reached(S.CONVERTED, {}, S.NEW_ENQUIRY, True)
    assert rule.reached(S.NOT_SERVICEABLE, {}, S.NOT_SERVICEABLE, False)
    assert not rule.reached(S.NOT_SERVICEABLE, {S.CONVERTED: NOW}, S.CONVERTED, True)
    later = "2026-12-02T00:00:00+00:00"
    assert rule.reached_at(S.DETAILS_CAPTURED, {S.CART_CREATED: later, S.SLOT_SELECTED: "2026-12-03"}) == later


def test_the_funnel_counts_skipped_steps_and_never_goes_up(admin, people):  # noqa: F811
    steps = dashboard_funnel(admin.get("/admin/").text)
    assert {k: v[0] for k, v in steps.items()} == {str(k): v for k, v in EXPECTED.items()}
    counts = [steps[str(s)][0] for s in rule.FUNNEL]
    assert all(a >= b for a, b in zip(counts, counts[1:]))


@pytest.mark.parametrize("stage", list(EXPECTED))
def test_each_step_opens_the_customers_it_counted(admin, people, stage):  # noqa: F811
    count, href = dashboard_funnel(admin.get("/admin/").text)[str(stage)]
    assert "at=reached" in href and "date=came" in href
    listing = admin.get(href.split("testserver", 1)[-1]).text
    shown = re.search(r'data-showing>\s*Showing <b[^>]*>(\d+)</b>', listing).group(1)
    assert int(shown) == count == EXPECTED[stage]
    # The Stage dropdown's own number for it is the same.
    assert re.search(rf'<option value="{re.escape(str(stage))}" selected>[^<]*· {count}</option>', listing)
    if stage == S.CONVERTED:
        assert "Real Payer" in listing and "Test Payer" not in listing
