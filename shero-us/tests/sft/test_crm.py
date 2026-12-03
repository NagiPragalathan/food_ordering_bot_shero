"""SFT leads in Zoho: Lead Source, tags, notes and tasks (app/sft/crm.py)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core.exceptions import IntegrationError
from app.db.models import SftEvent
from app.integrations.zoho import crm as zcrm
from app.sft import content as c
from app.sft import config, crm, leads
from tests.sft.conftest import NUMBER, say


class FakeZoho:
    def __init__(self) -> None:
        self.created: list[tuple[str, dict]] = []
        self.updated: list[tuple[str, str, dict]] = []
        self.posts: list[tuple[str, dict]] = []
        self.refuse_source = False
        self.found: dict[str, list[dict]] = {}       # module -> what a phone search finds
        self.records: dict[str, dict] = {}           # id -> the record itself

    async def search(self, module, criteria):
        return list(self.found.get(module, []))

    async def get_record(self, module, record_id):
        return self.records.get(record_id)

    async def create_record(self, module, fields):
        if self.refuse_source and "Lead_Source" in fields:
            raise IntegrationError("zoho", "invalid", payload={
                "code": "INVALID_DATA", "details": {"api_name": "Lead_Source"}})
        self.created.append((module, fields))
        return "5001"

    async def update_record(self, module, record_id, fields):
        self.updated.append((module, record_id, fields))
        return record_id

    async def post(self, path, json=None, **kw):
        self.posts.append((path, json))
        return {"data": [{"status": "success", "details": {"id": "n1"}}]}

    def paths(self, part: str) -> list[dict]:
        return [body for path, body in self.posts if part in path]


@pytest.fixture
def zoho(monkeypatch):
    fake = FakeZoho()
    from app.integrations.zoho import client

    monkeypatch.setattr(client, "zoho_client", fake)
    monkeypatch.setattr(crm, "zoho_client", fake)
    monkeypatch.setattr("app.integrations.zoho.engagement.zoho_client", fake)
    monkeypatch.setattr(zcrm, "zoho_client", fake)
    monkeypatch.setattr(crm, "connected", lambda: True)
    return fake


FOOD = {"id": "7007", "Lead_Source": "WhatsApp", "Lead_Status": "Cart Created",
        "Description": None}                 # the ordering bot's record for the number


async def _brochure_lead(session, cfg, source_text="SFT"):
    await say(session, cfg, source_text)
    await say(session, cfg, "Priya Raman")
    await say(session, cfg, button=c.B_BUSINESS, title="Start food business")
    await say(session, cfg, button=c.B_DETAILS, title="View course details")
    return await leads.get(session, NUMBER)


async def test_a_new_number_becomes_an_sft_lead_with_its_source(session, cfg, rec, zoho):
    lead = await _brochure_lead(session, cfg, "SFT web")
    assert await crm.run(session) == 1
    module, fields = zoho.created[0]
    assert module == "Leads" and fields["Lead_Source"] == "SFT - Website"
    assert fields["First_Name"] == "Priya" and fields["Last_Name"] == "Raman"
    assert fields["Phone"] == f"+{NUMBER}"
    assert lead.zoho_id == "5001" and lead.zoho_created and not lead.crm_dirty


async def test_tags_tell_sft_leads_apart(session, cfg, rec, zoho):
    lead = await _brochure_lead(session, cfg)
    await crm.run(session)
    added = {t["name"] for body in zoho.paths("/add_tags") for t in body["tags"]}
    assert added == {"SFT", "SFT Brochure Sent", "SFT Goal Business", "SFT via WhatsApp"}
    assert all(len(t) <= 25 for t in added)

    await say(session, cfg, "yes")                       # now Payment Pending
    zoho.posts.clear()
    await crm.run(session)
    assert [t["name"] for b in zoho.paths("/add_tags") for t in b["tags"]] == ["SFT Payment Pending"]
    assert [t["name"] for b in zoho.paths("/remove_tags") for t in b["tags"]] == ["SFT Brochure Sent"]
    assert "SFT Payment Pending" in lead.zoho_tags


async def test_the_timeline_goes_as_one_note(session, cfg, rec, zoho):
    await _brochure_lead(session, cfg)
    await crm.run(session)
    notes = zoho.paths("/Notes")
    assert len(notes) == 1
    note = notes[0]["data"][0]
    assert note["Note_Title"] == "SFT: Brochure Sent"
    assert "Interested → Brochure Sent" in note["Note_Content"]
    assert "Goal: Start a food business" in note["Note_Content"]
    pending = (await session.execute(select(SftEvent).where(SftEvent.crm_pending.is_(True)))
               ).scalars().all()
    assert pending == []


async def test_a_question_for_the_team_becomes_a_high_priority_task(session, cfg, rec, zoho):
    await _brochure_lead(session, cfg)
    await say(session, cfg, button=c.B_ASK, title="Ask a question")
    await say(session, cfg, "Can I join from Toronto?")
    await crm.run(session)
    task = zoho.paths("/Tasks")[0]["data"][0]
    assert task["Priority"] == "High" and task["$se_module"] == "Leads"
    assert task["What_Id"] == {"id": "5001"} and "Answer, then hand back" in task["Subject"]
    assert "Toronto" in task["Description"]
    added = {t["name"] for body in zoho.paths("/add_tags") for t in body["tags"]}
    assert "SFT With Team" in added
    note = zoho.paths("/Notes")[-1]["data"][0]
    assert note["Note_Title"] == "SFT: needs the team" or "question" in note["Note_Title"]


async def test_a_food_customers_record_is_never_used(session, cfg, rec, zoho):
    """SFT and the ordering bot keep apart: the number is a food customer in
    Zoho too, and SFT still makes its own Lead and writes nothing on theirs."""
    zoho.found = {"Leads": [FOOD], "Contacts": [dict(FOOD, id="8008")]}
    lead = await _brochure_lead(session, cfg)
    await crm.run(session)
    assert zoho.created and zoho.created[0][1]["Lead_Source"] == "SFT - WhatsApp"
    assert lead.zoho_id == "5001" and lead.zoho_created
    touched = [path for path, _ in zoho.posts if "7007" in path or "8008" in path]
    assert touched == [] and all(rid == "5001" for _, rid, _ in zoho.updated)
    assert zoho.paths("/5001/actions/add_tags")


async def test_an_sft_record_zoho_already_has_is_kept(session, cfg, rec, zoho):
    sft_lead = {"id": "6006", "Lead_Source": "SFT - Instagram", "Lead_Status": "SFT - New"}
    zoho.found = {"Leads": [FOOD, sft_lead]}
    lead = await _brochure_lead(session, cfg)
    await crm.run(session)
    assert zoho.created == [] and lead.zoho_id == "6006" and lead.zoho_created
    assert zoho.updated[-1][1] == "6006"
    assert zoho.updated[-1][2]["Lead_Status"] == "SFT - Brochure Sent"


async def test_a_lead_put_on_a_food_customers_record_moves_to_its_own(session, cfg, rec, zoho):
    """What an older version did: the SFT lead shared the ordering bot's
    record. The next sync takes SFT's tags off it and gives the lead its own
    SFT Lead, with the timeline so far as a note."""
    lead = await _brochure_lead(session, cfg)
    await crm.run(session)
    lead.zoho_id, lead.zoho_module, lead.zoho_created = "7007", "Leads", False
    lead.zoho_tags = ["SFT", "SFT Brochure Sent", "SFT Goal Business"]
    zoho.records["7007"] = FOOD
    zoho.created.clear()
    zoho.posts.clear()
    assert not lead.crm_dirty
    assert await crm.run(session) == 1                   # due though nothing changed
    removed = zoho.paths("/Leads/7007/actions/remove_tags")
    assert {t["name"] for t in removed[0]["tags"]} == {"SFT", "SFT Brochure Sent",
                                                     "SFT Goal Business"}
    assert [p for p, _ in zoho.posts if "7007" in p and "remove_tags" not in p] == []
    assert zoho.created[0][1]["Lead_Source"] == "SFT - WhatsApp"
    assert lead.zoho_id == "5001" and lead.zoho_created
    [note] = [b["data"][0] for b in zoho.paths("/Notes")]          # on its own Lead
    assert crm.MOVED in note["Note_Content"] and "Stage: Brochure Sent" in note["Note_Content"]
    assert await crm.run(session) == 0                   # moved once, then left alone


async def test_a_move_zoho_refuses_is_tried_again(session, cfg, rec, zoho, monkeypatch):
    lead = await _brochure_lead(session, cfg)
    await crm.run(session)
    lead.zoho_id, lead.zoho_module, lead.zoho_created = "7007", "Leads", False
    zoho.records["7007"] = FOOD
    zoho.created.clear()
    zoho.posts.clear()
    real_create = zoho.create_record

    async def down(*a, **k):
        raise IntegrationError("zoho", "503")

    monkeypatch.setattr(zoho, "create_record", down)
    assert await crm.run(session) == 0
    assert lead.zoho_id is None and lead.crm_dirty               # still due
    monkeypatch.setattr(zoho, "create_record", real_create)
    lead.crm_next_try_at = None
    assert await crm.run(session) == 1
    assert lead.zoho_id == "5001"
    assert crm.MOVED in zoho.paths("/Notes")[0]["data"][0]["Note_Content"]


async def test_a_shared_record_that_is_sfts_own_is_kept(session, cfg, rec, zoho):
    lead = await _brochure_lead(session, cfg)
    await crm.run(session)
    lead.zoho_id, lead.zoho_module, lead.zoho_created = "6006", "Contacts", False
    zoho.records["6006"] = {"id": "6006", "Lead_Source": "SFT - WhatsApp"}
    zoho.created.clear()
    assert await crm.run(session) == 1
    assert zoho.created == [] and lead.zoho_id == "6006" and lead.zoho_created
    assert await crm.run(session) == 0


async def test_a_missing_lead_source_option_is_dropped_not_fatal(session, cfg, rec, zoho):
    zoho.refuse_source = True
    lead = await _brochure_lead(session, cfg)
    await crm.run(session)
    assert lead.zoho_id == "5001" and "Lead_Source" not in zoho.created[0][1]
    assert lead.crm_error.startswith("Lead Source")


async def test_zoho_down_is_retried_later(session, cfg, rec, zoho, monkeypatch):
    async def down(*a, **k):
        raise IntegrationError("zoho", "503")

    monkeypatch.setattr(zoho, "create_record", down)
    lead = await _brochure_lead(session, cfg)
    assert await crm.run(session) == 0
    assert lead.crm_dirty and lead.crm_attempts == 1 and lead.crm_next_try_at is not None
    assert await crm.run(session) == 0                        # not due again yet


async def test_nothing_goes_when_zoho_is_not_connected(session, cfg, rec):
    await _brochure_lead(session, cfg)
    assert await crm.run(session) == 0


async def test_test_chat_leads_never_go_to_zoho(session, cfg, rec, zoho):
    lead = await _brochure_lead(session, cfg)
    lead.source = "Test chat"
    assert await crm.run(session) == 0 and zoho.created == []


async def test_prepare_adds_the_sft_lead_sources(session, cfg, zoho, monkeypatch):
    added = []

    async def fields(module):
        return [{"api_name": "Lead_Source", "id": "f1",
                 "pick_list_values": [{"actual_value": "SFT - WhatsApp"}]}]

    async def add(module, field_id, options):
        added.extend(options)

    monkeypatch.setattr(zoho, "list_fields", fields, raising=False)
    monkeypatch.setattr(zoho, "add_picklist_options", add, raising=False)
    missing = await crm.prepare(session)
    assert "SFT - WhatsApp" not in missing and "SFT - Meta Ad" in missing
    assert "SFT - Instagram" in added


# --- Zoho Free: no tags, no room for custom fields -----------------------------------
def _no_tags_on_this_plan(zoho, monkeypatch):
    """Zoho Free's answer to add_tags (a 403 NOT_SUPPORTED_FEATURE)."""
    real_post = zoho.post
    calls = []

    async def post(path, json=None, **kw):
        if "_tags" in path:
            calls.append(path)
            raise IntegrationError(
                "zoho", 'POST add_tags returned 403: {"code":"NOT_SUPPORTED_FEATURE",'
                '"message":"your edition doesn\'t support this feature"}', status_code=403,
                payload={"code": "NOT_SUPPORTED_FEATURE", "status": "error"})
        return await real_post(path, json=json, **kw)

    monkeypatch.setattr(zoho, "post", post)
    return calls


async def test_a_plan_without_tags_still_syncs_with_lead_status_and_notes(session, cfg, rec,
                                                                         zoho, monkeypatch):
    calls = _no_tags_on_this_plan(zoho, monkeypatch)
    lead = await _brochure_lead(session, cfg)
    assert await crm.run(session) == 1                   # not a failure
    assert lead.crm_error is None and not lead.crm_dirty and lead.zoho_tags == []
    assert zoho.created[0][1]["Lead_Status"] == "SFT - Brochure Sent"
    assert zoho.paths("/Notes")                          # the timeline went
    assert (await config.load(session, fresh=True)).zoho_no_tags
    # Remembered: the next change doesn't ask Zoho for tags again.
    await say(session, cfg, "yes")                       # Payment Pending
    await crm.run(session)
    assert len(calls) == 1
    assert zoho.updated[-1][2]["Lead_Status"] == "SFT - Payment Pending"


async def test_lead_statuses_follow_the_funnel():
    assert crm.statuses() == ["SFT - New", "SFT - Contacted", "SFT - Interested",
                              "SFT - Brochure Sent", "SFT - Questions", "SFT - Payment Pending",
                              "SFT - Enrolled", "SFT - Nurture", "SFT - Lost"]


async def test_prepare_adds_the_lead_statuses_and_tries_tags_again(session, cfg, zoho,
                                                                  monkeypatch):
    added: dict[str, list[str]] = {}

    async def fields(module):
        return [{"api_name": "Lead_Source", "id": "f1", "pick_list_values": []},
                {"api_name": "Lead_Status", "id": "f2",
                 "pick_list_values": [{"actual_value": "Contacted"},
                                      {"actual_value": "SFT - New"}]}]

    async def add(module, field_id, options):
        added[field_id] = list(options)

    monkeypatch.setattr(zoho, "list_fields", fields, raising=False)
    monkeypatch.setattr(zoho, "add_picklist_options", add, raising=False)
    data = cfg.model_dump(mode="json")
    data["zoho_no_tags"] = True
    await config.save(session, data, "t")
    result = await crm.prepare(session)
    assert "SFT - New" not in added["f2"] and "SFT - Enrolled" in added["f2"]
    assert "SFT - Enrolled" in result and "SFT - WhatsApp" in result
    assert not (await config.load(session, fresh=True)).zoho_no_tags


async def test_a_missing_lead_status_option_is_dropped_with_a_hint(session, cfg, rec, zoho,
                                                                  monkeypatch):
    async def create(module, fields):
        if "Lead_Status" in fields:
            raise IntegrationError("zoho", "invalid", payload={
                "code": "INVALID_DATA", "details": {"api_name": "Lead_Status"}})
        zoho.created.append((module, fields))
        return "5001"

    monkeypatch.setattr(zoho, "create_record", create)
    lead = await _brochure_lead(session, cfg)
    await crm.run(session)
    assert lead.zoho_id == "5001" and "Lead_Status" not in zoho.created[0][1]
    assert lead.crm_error.startswith("Lead Status 'SFT - Brochure Sent'")
