"""Meta's ad list (lead -> campaign) is kept on disk: a restart or a Meta
refusal ("User request limit reached", 17 Dec 2026) reuses the last good
list; with none at all the dashboard says the split is unavailable instead
of counting every ad lead as this business's."""

from __future__ import annotations

import pytest

from app.core import tenants
from app.core.config import settings
from app.services import ad_spend


@pytest.fixture
def meta(monkeypatch, tmp_path):
    with tenants.use(tenants.DST):
        monkeypatch.setattr(settings, "meta_ads_account_id", "act_278974773282719")
        monkeypatch.setattr(settings, "meta_ads_token", "test-token-000000")
    monkeypatch.setattr(ad_spend, "AD_MAP_DIR", str(tmp_path / "cache"))
    ad_spend._cache.clear()
    ad_spend._ad_map_missing.clear()
    yield tmp_path
    ad_spend._cache.clear()
    ad_spend._ad_map_missing.clear()


def refuse(monkeypatch):
    async def limited(account):
        raise RuntimeError("Meta: User request limit reached")
    monkeypatch.setattr(ad_spend, "_fetch_ads", limited)


async def test_a_refusal_after_a_restart_reuses_the_list_kept_on_disk(meta, monkeypatch):
    async def ads(account):
        return [{"id": "111", "campaign": {"name": "IN_SMO_Chennai"}}]
    monkeypatch.setattr(ad_spend, "_fetch_ads", ads)
    with tenants.use(tenants.DST):
        assert await ad_spend.ad_campaigns() == {"111": "IN_SMO_Chennai"}
        ad_spend._cache.clear()                     # a restart: memory gone, disk kept
        refuse(monkeypatch)
        assert await ad_spend.ad_campaigns() == {"111": "IN_SMO_Chennai"}
        assert ad_spend.ad_map_missing() is False


async def test_with_nothing_kept_a_refusal_says_the_split_is_unknown(meta, monkeypatch):
    refuse(monkeypatch)
    with tenants.use(tenants.DST):
        assert await ad_spend.ad_campaigns() == {}
        assert ad_spend.ad_map_missing() is True


async def test_the_dashboard_says_unavailable_not_a_wrong_count(meta, monkeypatch, session):
    from datetime import datetime, timezone

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.admin import router
    from app.admin.deps import require_admin
    from app.db.models import AdminUser, Customer
    from app.db.session import get_session

    day = datetime(2026, 12, 5, 6, tzinfo=timezone.utc)
    for n in range(3):
        session.add(Customer(whatsapp_number=f"9198400022{n:02d}", name=f"L{n}", created_at=day,
                             lead_source="Meta Ad", ad_id="111",
                             stage_timestamps={"New Enquiry": day.isoformat()}))
    await session.flush()
    with tenants.use(tenants.DST):
        monkeypatch.setattr(settings, "meta_ads_campaign_match", "IN_SMO")

    async def spend(account, params):
        return [{"campaign_name": "IN_SMO_Chennai", "spend": "300.00", "account_currency": "INR"}]
    monkeypatch.setattr(ad_spend, "_fetch", spend)
    refuse(monkeypatch)
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(tenants.TenantPathMiddleware)
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[require_admin] = lambda: AdminUser(
        email="ops@shero.test", name="Ops", password_hash="x", is_active=True)
    html = TestClient(app).get("/dst/admin/?range=custom&from=2026-12-01&to=2026-12-15").text
    card = html.split('data-us-card="leads"', 1)[1].split("</table>", 1)[0]
    assert "campaign split unavailable (Meta)" in card
    assert "from our campaigns" not in card
