"""The kitchen page's "Dishes at this kitchen" (services/kitchen_dishes.by_section):
every dish with its ON/OFF at that kitchen as Shero USA's system sent it
(PUT /ops/kitchens/{code}/menu), read-only; not in SMO India's POS mode."""

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.admin import router
from app.admin.deps import require_admin
from app.api.routes import ops
from app.core import tenants
from app.core.config import settings
from app.db.models import AdminUser, MenuItem
from app.db.session import get_session
from app.pos import live as pos_live
from sqlalchemy import select

X = "chettinad-sambar-drumstick-sambar"
Y = "chettinad-rasam-tomato-rasam"


@pytest.fixture
def web(session, monkeypatch):
    monkeypatch.setattr(settings, "ops_api_key", "k")
    app = FastAPI()
    app.include_router(router)
    app.include_router(ops.router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    client = TestClient(app, follow_redirects=False)
    client.headers.update({"X-Ops-Key": "k"})
    return client


def rows(html: str) -> dict[str, str]:
    """sku -> status, from the section's list."""
    part = html.split('id="dishes"', 1)[1]
    found = re.findall(r'data-status="(\w+)"[^>]*>.*?<p class="font-mono[^"]*">([^<]+)</p>', part, re.S)
    return {sku: status for status, sku in found}


def test_a_dish_switched_off_by_the_api_shows_off_at_that_kitchen(web, menu, outlet):
    page = web.get(f"/admin/kitchens/{outlet.id}")
    assert page.status_code == 200 and "Dishes at this kitchen" in page.text
    assert rows(page.text)[X] == "on"

    put = web.put("/ops/kitchens/EDISON/menu", json={"items": [{"sku": X, "is_available": False}]})
    assert put.status_code == 200

    page = web.get(f"/admin/kitchens/{outlet.id}").text
    assert rows(page)[X] == "off_here" and rows(page)[Y] == "on"
    assert "Off at this kitchen · 1" in page and 'data-default="off_here"' in page
    assert "PUT /ops/kitchens/EDISON/menu" in page
    assert "OFF at this kitchen" in page and "since " in page


async def test_off_everywhere_is_the_dishes_own_switch(web, session, menu, outlet):
    dish = (await session.execute(select(MenuItem).where(MenuItem.retailer_id == Y))).scalar_one()
    dish.is_available = False
    await session.flush()
    page = web.get(f"/admin/kitchens/{outlet.id}").text
    assert rows(page)[Y] == "off_all" and "Off everywhere · 1" in page
    assert 'data-default="all"' in page          # nothing off here: every dish shows


def test_read_only(web, menu, outlet):
    part = web.get(f"/admin/kitchens/{outlet.id}").text.split('id="dishes"', 1)[1]
    assert "<form" not in part.split("</section>", 1)[0]


def test_not_on_a_new_kitchen(web, menu):
    assert 'id="dishes"' not in web.get("/admin/kitchens/new").text


def test_not_in_pos_mode(web, menu, outlet, monkeypatch):
    monkeypatch.setattr(pos_live, "enabled", lambda: True)
    assert 'id="dishes"' not in web.get(f"/admin/kitchens/{outlet.id}").text
