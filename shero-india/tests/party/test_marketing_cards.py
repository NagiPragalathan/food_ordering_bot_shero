"""The Party orders page's Discount given card: what the real paid orders in
the selected dates were given off (coupons, quote discounts). No ad spend
card here: this app's logins have no admin/executive role to hide it with."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest_asyncio

from app.db.models import PartyOrder
from app.party import rules
from tests.party.test_admin import PAGE, _card

NOW = datetime.now(timezone.utc)
EVENT = date(2031, 3, 7)


@pytest_asyncio.fixture
async def party_orders(session, cfg):
    """Two real paid orders (discounts 100 + 50), a test payment (discount
    400) and an unpaid one (discount 800): only 150 is discount given."""
    for n, (paid, test, discount) in enumerate(((True, False, "100"), (True, False, "50"),
                                                (True, True, "400"), (False, False, "800"))):
        session.add(PartyOrder(
            number=f"PO-DISC-{n}", token=f"disc-token-{n}", whatsapp_number=f"9198765111{n}0",
            event_date=EVENT, discount=Decimal(discount), total=Decimal("1000"),
            paid_at=NOW if paid else None, amount_paid=Decimal("1000") if paid else None,
            test_payment=test, last_activity_at=NOW))
    await session.flush()


async def test_discount_counts_real_paid_orders_only(session, party_orders, client):
    page = client.get(f"{PAGE}?from=2031-03-07&to=2031-03-07").text
    assert _card(page, "Discount given") == rules.show(150)
    page = client.get(f"{PAGE}?from=2031-04-01&to=2031-04-30").text
    assert _card(page, "Discount given") == rules.show(0)


async def test_no_ad_spend_card_without_roles(session, party_orders, client):
    page = client.get(PAGE).text
    assert "Discount given" in page and "Ad spend" not in page
