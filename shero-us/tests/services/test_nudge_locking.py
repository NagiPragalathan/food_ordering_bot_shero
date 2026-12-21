"""The nudge run saves after each customer. The live databases are SQLite,
which has one writer: a batch of sends inside one transaction kept every
other request waiting until it failed with "database is locked"."""

from __future__ import annotations

from datetime import timedelta

from app.db.models import Customer, LeadStage
from app.db.session import _engine_options
from app.services.nudges import config, runner
from tests.services.test_nudges import NOW, phone, switch_on  # noqa: F401 - fixture

NEW = LeadStage.NEW_ENQUIRY.value


async def _three_due(session):
    await switch_on(session)
    data = (await config.load(session)).model_dump()
    for rule in data["rules"]:
        if rule["stage"] == NEW:
            rule.update(active=True, message="shero_nudge_cart", wait_hours=6, no_response_hours=24)
    await config.save(session, data, "test")
    entered = (NOW - timedelta(hours=7)).isoformat()
    people = [Customer(whatsapp_number=f"1732555020{n}", name=f"Lead {n}", lead_stage=NEW,
                       stage_timestamps={NEW: entered}) for n in range(3)]
    session.add_all(people)
    await session.flush()
    return people


async def test_each_customer_is_saved_before_the_next_send(session, phone, monkeypatch):  # noqa: F811
    await _three_due(session)
    saved_when_sending = []
    commits = []
    real_commit = session.commit

    async def commit():
        commits.append(len(phone.nudges()))
        await real_commit()
    monkeypatch.setattr(session, "commit", commit)

    real_customer = runner.Run.customer

    async def customer(self, *args, **kwargs):
        # What was already saved when this customer's turn began.
        saved_when_sending.append(len(commits))
        return await real_customer(self, *args, **kwargs)
    monkeypatch.setattr(runner.Run, "customer", customer)

    counts = await runner.run(session, NOW)
    assert counts.get("sent") == 3 and len(phone.nudges()) == 3
    assert saved_when_sending == [0, 1, 2]              # one save between each
    assert len(commits) == 3


async def test_one_customer_failing_does_not_stop_or_spoil_the_rest(session, phone, monkeypatch):  # noqa: F811
    people = await _three_due(session)
    real_customer = runner.Run.customer

    async def customer(self, person, *args, **kwargs):
        if person.id == people[1].id:
            raise RuntimeError("this one breaks")
        return await real_customer(self, person, *args, **kwargs)
    monkeypatch.setattr(runner.Run, "customer", customer)

    counts = await runner.run(session, NOW)
    assert counts.get("sent") == 2 and len(phone.nudges()) == 2


def test_sqlite_waits_for_the_writer_instead_of_failing_at_once():
    assert _engine_options("sqlite+aiosqlite:///x.db") == {"connect_args": {"timeout": 30}}
