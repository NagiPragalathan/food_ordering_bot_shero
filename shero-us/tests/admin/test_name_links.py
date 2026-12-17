"""Owner, 17 Dec 2026: a name typed wrongly in the chat must be correctable from
any list. Every customer name on the lists links to the Customers page with
the person's Edit tab open (ui.name_link); Party and SFT names open their own
edit boxes."""

from __future__ import annotations

import pytest

from tests.admin.test_order_edit import NUMBER, _order, _slot, admin, sender  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_names_on_the_lists_open_the_edit_tab(admin, session, customer, outlet):
    await _order(session, customer, outlet, slot=await _slot(session, outlet, 2))
    link = f"/admin/customers?customer={customer.id}&amp;edit=1"
    for page in ("/admin/orders", "/admin/deliveries"):
        html = admin.get(page).text
        assert link in html and "data-edit-name" in html, page
    # The Customers page opens that link on the Edit tab, the name box ready.
    html = admin.get(f"/admin/customers?customer={customer.id}&edit=1").text
    assert "params.get('edit') !== '1'" in html and "#tab-edit" in html


async def test_the_sft_lead_page_opens_its_edit_box_from_a_name(admin, session):
    from app.sft import leads
    lead = await leads.create(session, "15551777000", profile_name="Typed wrong")
    await session.flush()
    shut = admin.get(f"/admin/sft/leads/{lead.id}").text
    opened = admin.get(f"/admin/sft/leads/{lead.id}?edit=1").text
    assert "data-sft-edit>" in shut and "data-sft-edit open>" in opened
