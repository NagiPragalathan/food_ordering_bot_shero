"""Party Orders > Customers: Delete and Forget a number, so the bot treats its
next message as a brand-new lead (customer_admin.delete_number)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select

from app.db.models import (Conversation, Customer, InboundMessage, NudgeLead, PartyEvent,
                           PartyOrder, WelcomeMenuChat)
from app.party import orders
from app.services import crm_sync, customer_admin
from app.core.exceptions import IntegrationError
from tests.party.conftest import NUMBER, to_link
from tests.party.test_editing import PAGE, _flash

NOW = datetime.now(timezone.utc)


async def _count(session, model, *where) -> int:
    return int(await session.scalar(select(func.count()).select_from(model).where(*where)))


async def _remembered(session) -> dict:
    """What the bots remember about NUMBER."""
    return {
        "party_orders": await _count(session, PartyOrder, PartyOrder.whatsapp_number == NUMBER),
        "customer": await _count(session, Customer, Customer.whatsapp_number == NUMBER),
        "welcome_menu": await _count(session, WelcomeMenuChat,
                                     WelcomeMenuChat.whatsapp_number == NUMBER),
    }


async def _also_a_food_customer(session) -> Customer:
    """The same number in the ordering bot: a chat, a nudge, the welcome menu
    sent this morning, and the message log."""
    customer = Customer(whatsapp_number=NUMBER, name="Priya")
    session.add(customer)
    await session.flush()
    session.add_all([
        Conversation(customer_id=customer.id, step="cuisine_menu", context={}),
        NudgeLead(customer_id=customer.id, stage="cuisine_menu"),
        WelcomeMenuChat(whatsapp_number=NUMBER, menu_sent_at=NOW),
        InboundMessage(provider_message_id="wamid.test-delete-1", whatsapp_number=NUMBER,
                       payload={"text": "Hi"}),
    ])
    await session.flush()
    return customer


async def test_delete_forgets_the_number_so_the_next_hi_is_a_new_lead(
        session, cfg, rec, client, dishes, kitchen):
    order = await to_link(session, cfg)
    customer = await _also_a_food_customer(session)
    assert await _count(session, PartyEvent, PartyEvent.party_id == order.id)
    assert await _remembered(session) == {"party_orders": 1, "customer": 1, "welcome_menu": 1}

    page = client.get(f"{PAGE}?tab=customers").text
    assert "data-party-customer-delete" in page and "party-confirm-dialog" in page
    assert "data-party-customer-forget" not in page        # Zoho is not connected here

    response = client.post(f"{PAGE}/customers/delete", data={"number": NUMBER, "q": ""})
    assert response.status_code == 303
    said = _flash(response)
    assert said.startswith(f"Deleted Priya (+{NUMBER}): 1 party order, 0 food orders, their chat.")
    assert "Zoho was not changed" in said and "brand-new lead" in said

    assert await _remembered(session) == {"party_orders": 0, "customer": 0, "welcome_menu": 0}
    assert await _count(session, PartyEvent, PartyEvent.party_id == order.id) == 0
    assert await _count(session, NudgeLead, NudgeLead.customer_id == customer.id) == 0
    assert await _count(session, Conversation, Conversation.customer_id == customer.id) == 0
    # The log of what arrived stays: it stops a Gallabox retry being answered twice.
    assert await _count(session, InboundMessage, InboundMessage.whatsapp_number == NUMBER) >= 1
    assert await orders.current(session, NUMBER) is None
    assert "No party customers yet." in client.get(f"{PAGE}?tab=customers").text


async def test_a_party_only_number_is_deleted_too(session, cfg, rec, client, dishes, kitchen):
    await to_link(session, cfg)
    response = client.post(f"{PAGE}/customers/delete", data={"number": f"+{NUMBER}"})
    assert _flash(response).startswith(f"Deleted Priya (+{NUMBER}): 1 party order.")
    assert await _remembered(session) == {"party_orders": 0, "customer": 0, "welcome_menu": 0}


async def test_a_number_that_really_paid_stays(session, cfg, rec, client, dishes, kitchen):
    order = await to_link(session, cfg)
    order.paid_at, order.amount_paid, order.test_payment = NOW, Decimal("250"), False
    await session.flush()
    page = client.get(f"{PAGE}?tab=customers").text
    assert "Has paid orders" in page and "data-party-customer-delete" not in page

    response = client.post(f"{PAGE}/customers/delete", data={"number": NUMBER})
    said = _flash(response)
    assert said.startswith("Not deleted:") and "1 paid party order" in said
    assert await _remembered(session) == {"party_orders": 1, "customer": 0, "welcome_menu": 0}


async def test_a_test_payment_does_not_keep_the_number(session, cfg, rec, client, dishes, kitchen):
    order = await to_link(session, cfg)
    order.paid_at, order.amount_paid, order.test_payment = NOW, Decimal("250"), True
    await session.flush()
    assert "data-party-customer-delete" in client.get(f"{PAGE}?tab=customers").text
    response = client.post(f"{PAGE}/customers/delete", data={"number": NUMBER})
    assert _flash(response).startswith("Deleted Priya")
    assert await _remembered(session) == {"party_orders": 0, "customer": 0, "welcome_menu": 0}


async def test_forget_also_deletes_the_zoho_lead(session, cfg, rec, client, dishes, kitchen,
                                                 monkeypatch):
    await to_link(session, cfg)
    await _also_a_food_customer(session)
    monkeypatch.setattr(customer_admin, "zoho_connected", lambda: True)
    asked = []

    async def forget_in_zoho(customer):
        asked.append(customer.whatsapp_number)
        return 2

    monkeypatch.setattr(customer_admin, "forget_in_zoho", forget_in_zoho)
    assert "data-party-customer-forget" in client.get(f"{PAGE}?tab=customers").text

    response = client.post(f"{PAGE}/customers/delete",
                           data={"number": NUMBER, "forget": "1"})
    said = _flash(response)
    assert asked == [NUMBER]
    assert "Also 2 Lead/Contact records in Zoho" in said and "brand-new lead" in said
    assert await _remembered(session) == {"party_orders": 0, "customer": 0, "welcome_menu": 0}


async def test_when_zoho_fails_nothing_is_deleted(session, cfg, rec, client, dishes, kitchen,
                                                  monkeypatch):
    await to_link(session, cfg)
    await _also_a_food_customer(session)
    monkeypatch.setattr(customer_admin, "zoho_connected", lambda: True)

    async def broken(customer):
        raise crm_sync.ZOHO_ERRORS[0]("zoho", "down")

    monkeypatch.setattr(customer_admin, "forget_in_zoho", broken)
    response = client.post(f"{PAGE}/customers/delete",
                           data={"number": NUMBER, "forget": "1"})
    assert "nothing was deleted" in _flash(response)
    assert await _remembered(session) == {"party_orders": 1, "customer": 1, "welcome_menu": 1}


async def test_the_customers_page_delete_also_clears_party_orders_and_the_menu_note(
        session, cfg, rec, client, dishes, kitchen):
    """The SMO Customers page's Delete goes through the same delete_number."""
    await to_link(session, cfg)
    customer = await _also_a_food_customer(session)
    response = client.post(f"/dst/admin/customers/{customer.id}/delete")
    said = _flash(response)
    assert said.startswith("Deleted Priya with 0 order(s), 1 party order and 0 address(es).")
    assert await _remembered(session) == {"party_orders": 0, "customer": 0, "welcome_menu": 0}


def test_no_number_is_refused(client):
    response = client.post(f"{PAGE}/customers/delete", data={"number": ""})
    assert _flash(response) == "No number was given."


assert IntegrationError is crm_sync.ZOHO_ERRORS[0]
