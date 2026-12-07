"""The minute-ly settings refresh (services/settings_store.apply_overrides)
stays quiet: modules' own rows are not overrides, and anything unknown is
warned about once, not 1,440 times a day."""

from __future__ import annotations

from app.db.models import AppSetting
from app.services import settings_store


def test_every_modules_own_setting_is_known():
    import importlib
    keys = set()
    for module, name in (("app.sft.config", "KEY"), ("app.services.nudges.config", "KEY"),
                         ("app.services.nudges.crm", "SETUP_KEY"),
                         ("app.services.loyalty", "KEY"), ("app.services.payouts", "KEY"),
                         ("app.pos.keys", "SETTING"), ("app.party.config", "KEY")):
        try:
            keys.add(getattr(importlib.import_module(module), name))
        except ModuleNotFoundError:          # Party Orders lives in the India app only
            continue
    assert keys and keys <= settings_store.MODULE_SETTINGS


async def test_the_refresh_warns_once_and_never_about_module_rows(session, monkeypatch):
    warned = []
    monkeypatch.setattr(settings_store, "_warned", set())
    monkeypatch.setattr(settings_store.log, "warning",
                        lambda event, **kw: warned.append((event, kw.get("key"))))
    session.add_all([AppSetting(key="NUDGE_RULES", value="{}", is_secret=False),
                     AppSetting(key="NOT_A_SETTING_ANY_MORE", value="x", is_secret=False)])
    await session.flush()
    for _ in range(3):                                      # three minutes of refreshes
        await settings_store.apply_overrides(session)
    assert warned == [("setting_not_editable_ignored", "NOT_A_SETTING_ANY_MORE")]
