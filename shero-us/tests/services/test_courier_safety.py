"""Courier safety (audit phase 3): a booking whose answer was lost is never
booked twice under the same reference, a late status never moves a booking
back, and the data a courier needs is clean - or the booking says why not."""

from __future__ import annotations

import httpx
import pytest

from app.core.config import settings
from app.integrations.shadowfax import client as sfx
from app.integrations.shiprocket import client as sr
from app.services import dst_crm, order_updates, shadowfax_booking, shiprocket_booking
from tests.services.test_shadowfax_ready import FakeShadowfax, both  # noqa: F401
from tests.services.test_shiprocket_ready import (  # noqa: F401 - fixtures
    FakeShiprocket, _order, connected, kitchen,
)


def _lost(error_class, message="not reachable: ReadTimeout"):
    try:
        raise httpx.ReadTimeout("read timed out")
    except httpx.HTTPError as cause:
        try:
            raise error_class(message) from cause
        except error_class as wrapped:
            return wrapped


async def test_a_lost_shadowfax_answer_is_cancelled_and_never_reused(  # noqa: F811
        session, customer, kitchen, both, monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    kitchen.kitchen_whatsapp = "919840011111"
    order = await _order(session, customer, kitchen)
    real_create = sfx.create_order
    lost = [True]

    async def create(payload):
        if lost.pop() if lost else False:
            raise _lost(sfx.ShadowfaxError)
        return await real_create(payload)
    monkeypatch.setattr(sfx, "create_order", create)
    first = await order_updates.mark_ready(session, order, "shadowfax")
    assert not first.ok and "may have booked" in first.message
    assert fake.cancelled == [order.order_number]            # the possible booking, cancelled
    again = await order_updates.mark_ready(session, order, "shadowfax")
    assert again.ok
    assert fake.created[0]["order_details"]["client_order_id"] == f"{order.order_number}-R2"


async def test_a_refusal_keeps_the_reference(session, customer, kitchen, both,  # noqa: F811
                                             monkeypatch):
    fake = FakeShadowfax(monkeypatch)
    kitchen.kitchen_whatsapp = "919840011111"
    order = await _order(session, customer, kitchen)
    fake.refuse = "Invalid pincode"                            # a 4xx: nothing was booked
    assert not (await order_updates.mark_ready(session, order, "shadowfax")).ok
    fake.refuse = None
    assert (await order_updates.mark_ready(session, order, "shadowfax")).ok
    assert fake.created[0]["order_details"]["client_order_id"] == order.order_number
    assert fake.cancelled == []


async def test_a_lost_shiprocket_answer_moves_to_a_new_reference(  # noqa: F811
        session, customer, kitchen, connected, monkeypatch):
    fake = FakeShiprocket(monkeypatch)
    order = await _order(session, customer, kitchen)
    real_create = sr.create_order
    lost = [True]

    async def create(payload):
        if lost.pop() if lost else False:
            raise _lost(sr.ShiprocketError, "Shiprocket not reachable: ReadTimeout")
        return await real_create(payload)
    monkeypatch.setattr(sr, "create_order", create)
    first = await shiprocket_booking.mark_ready(session, order)
    assert not first.ok and "dashboard" in first.message
    assert (await shiprocket_booking.mark_ready(session, order)).ok
    assert fake.created[0]["order_id"] == f"{order.order_number}-2"


async def test_a_late_status_never_moves_a_booking_back(session, customer, kitchen,  # noqa: F811
                                                        both, monkeypatch):
    FakeShadowfax(monkeypatch)
    kitchen.kitchen_whatsapp = "919840011111"
    order = await _order(session, customer, kitchen)
    assert (await order_updates.mark_ready(session, order, "shadowfax")).ok
    awb, ref = order.courier["awb"], order.order_number
    for status_id in ("ofd", "picked"):                       # "picked" arrives late
        await shadowfax_booking.apply_push(session, {"awb_number": awb, "client_order_id": ref,
                                                     "status_id": status_id})
    assert order.courier["status_id"] == "ofd"
    await shadowfax_booking.apply_push(session, {"awb_number": awb, "client_order_id": ref,
                                                 "status_id": "delivered"})
    # A late return-to-origin after delivery neither shows nor frees the booking.
    await shadowfax_booking.apply_push(session, {"awb_number": awb, "client_order_id": ref,
                                                 "status_id": "rto"})
    assert order.courier["status_id"] == "delivered" and order.courier["awb"] == awb


async def test_a_foreign_number_is_refused_not_cut(session, customer, kitchen, connected,  # noqa: F811
                                                   monkeypatch):
    fake = FakeShiprocket(monkeypatch)
    order = await _order(session, customer, kitchen)
    order.contact_number = "+1 (732) 555-0100"
    result = await shiprocket_booking.mark_ready(session, order)
    assert not result.ok and "not an Indian mobile" in result.message and fake.created == []
    order.contact_number = "098400 12345"
    order.postal_code = "600 041"
    assert (await shiprocket_booking.mark_ready(session, order)).ok
    assert fake.created[0]["billing_phone"] == "9840012345"
    assert fake.created[0]["billing_pincode"] == "600041"


async def test_the_live_site_never_books_on_shadowfax_staging(both, monkeypatch):  # noqa: F811
    monkeypatch.setattr(both, "app_env", "production")           # SMO India's own settings
    assert settings.is_production and sfx.staging()
    with pytest.raises(sfx.ShadowfaxError, match="staging"):
        await sfx.request("GET", "v4/clients/orders/x/track/")


async def test_the_crm_note_names_the_partner_and_keys_by_awb(session, customer, kitchen,  # noqa: F811
                                                              both, monkeypatch):
    FakeShadowfax(monkeypatch)
    queued = []

    async def enqueue(_session, _customer, kind, data, *, dedupe):
        queued.append((data["stage"]["note"], dedupe))
    monkeypatch.setattr(dst_crm, "_enqueue", enqueue)
    monkeypatch.setattr(dst_crm, "in_use", lambda: True)
    kitchen.kitchen_whatsapp = "919840011111"
    order = await _order(session, customer, kitchen)
    assert (await order_updates.mark_ready(session, order, "shadowfax")).ok
    note, key = queued[-1]
    assert note.startswith("Shadowfax rider booked") and key.endswith(order.courier["awb"])
