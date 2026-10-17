# backend/tests/test_exhibits_writer.py
import json

import pytest
from sqlmodel import Session, SQLModel, create_engine

import app.services.proposal_writer_service as pws
from app.models import Client, Proposal, QARecord
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalWriterRequest
from app.services import exhibits as ex

# A pre-WS8 agent config row: the resolver ignores its model keys, and they stay because the prompt renders this dict
# verbatim and test_engine_pricing_writer pins that prompt's fingerprint.
FIXED_SETTINGS = {"llm_provider": "openai", "llm_model": "gpt-5.6-sol", "reasoning_effort": "medium", "default_weekly_hours": 15}
FAKE_LLM ={"provider": "hermes", "hermes_profile": "test-profile", "model_name": "test-profile", "model_string": "openai/hermes-agent",
            "base_url": "http://gateway.test:8643/p/test-profile/v1", "api_key": "test-hermes-key", "timeout": 900.0, "model_used": "hermes/test-profile"}
WRITER_TABLE = {"title": "Capacity options", "intro": "Two staffing options.", "columns": ["Team", "Finish"], "rows": [["6 people", "Mar 31, 2027"], ["4 people", "May 31, 2027"]]}


def cost_model() -> PricingCostModel:
    return PricingCostModel(
        billing_rate=150, recommended_weekly_hours=20, total_hours=20, total_budget=3000,
        milestones=[dict(milestone="M1", scope="Pilot", hours=20, estimate=3000, tasks=[dict(task="Map workflow", hours=8), dict(task="Build", hours=12, notes="Includes tests")])],
    )


def writer_draft(exhibits=None) -> ProposalDraft:
    return ProposalDraft(
        overview_objectives="Plan the pilot.", issues_you_face="Manual entry.", solutions_that_define_success="Automate intake.",
        scope_limitations=["Hosting excluded."], pricing="Rendered.", executive_summary="Pat, thank you. Hoyack is the right partner. The next step is to approve this proposal.",
        adversarial_estimate_notes=["internal"], research_plan=[], pricing_model=cost_model(), exhibits=exhibits or [],
    )


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


def seed(session: Session) -> Proposal:
    client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Pilot")
    session.add(proposal)
    session.commit()
    session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes", question="Notes", answer="Intake pilot."))
    session.commit()
    return proposal


def run(session, monkeypatch, request: ProposalWriterRequest, exhibits=None) -> dict:
    seen = {}

    def fake_writer(proposal, client, qa, pricing, req, run_id=None):
        seen["request"] = req
        return writer_draft(exhibits)

    monkeypatch.setattr(pws, "_run_crewai_writer", fake_writer)
    result = pws.run_proposal_writer(session, seed(session).id, request)
    assert result.status == "completed"
    return json.loads(result.output_json)


def test_flag_off_drops_exhibits_and_keeps_the_key_out(session, monkeypatch) -> None:
    output = run(session, monkeypatch, ProposalWriterRequest(force_llm=True), exhibits=[WRITER_TABLE])
    assert "exhibits" not in output


def test_flag_on_puts_the_computed_exhibit_first_then_writer_tables(session, monkeypatch) -> None:
    output = run(session, monkeypatch, ProposalWriterRequest(force_llm=True, include_exhibits=True), exhibits=[WRITER_TABLE])
    titles = [e["title"] for e in output["exhibits"]]
    assert titles == ["Milestone task breakdown", "Capacity options"]
    assert output["exhibits"][0]["source"] == "computed" and output["exhibits"][1]["source"] == "writer"
    assert output["exhibits"][0]["rows"][1] == ["M1", "Build", "12", "Includes tests"]


def test_a_writer_table_with_dollars_is_dropped_and_noted(session, monkeypatch) -> None:
    bad = {**WRITER_TABLE, "title": "Comparison", "rows": [["4 people", "$676,868"], ["6 people", "Mar 31, 2027"]]}
    output = run(session, monkeypatch, ProposalWriterRequest(force_llm=True, include_exhibits=True), exhibits=[bad])
    assert [e["title"] for e in output["exhibits"]] == ["Milestone task breakdown"]
    assert any(note.startswith('Exhibit "Comparison" was dropped:') and "currency" in note for note in output["adversarial_estimate_notes"])


def test_writer_cannot_claim_a_computed_source_and_extra_tables_are_capped(session, monkeypatch) -> None:
    tables = [{**WRITER_TABLE, "title": f"T{i}", "source": "computed"} for i in range(8)]
    output = run(session, monkeypatch, ProposalWriterRequest(force_llm=True, include_exhibits=True), exhibits=tables)
    assert len(output["exhibits"]) == 1 + ex.MAX_WRITER_EXHIBITS
    assert {e["source"] for e in output["exhibits"][1:]} == {"writer"}
    assert any('Exhibit "T6" was dropped' in note for note in output["adversarial_estimate_notes"])


def test_malformed_writer_exhibits_never_force_the_fallback(session, monkeypatch) -> None:
    raw = {**writer_draft().model_dump(), "exhibits": ["junk", {"title": "No columns"}, WRITER_TABLE]}
    monkeypatch.setattr(pws, "_run_crewai_writer", lambda *a, **k: ProposalDraft.model_validate(raw))
    result = pws.run_proposal_writer(session, seed(session).id, ProposalWriterRequest(force_llm=True, include_exhibits=True))
    output = json.loads(result.output_json)
    assert result.status == "completed"
    assert [e["title"] for e in output["exhibits"]] == ["Milestone task breakdown", "Capacity options"]
    assert any('Exhibit "No columns" was dropped' in note for note in output["adversarial_estimate_notes"])


def test_the_prompt_rule_is_added_only_with_the_flag() -> None:
    assert "exhibits" in pws.EXHIBITS_WRITER_RULE and "dollar" in pws.EXHIBITS_WRITER_RULE
    assert pws._writer_exhibits_instruction(ProposalWriterRequest()) == ""
    assert pws._writer_exhibits_instruction(ProposalWriterRequest(include_exhibits=True)) == pws.EXHIBITS_WRITER_RULE


def test_regenerating_pricing_rebuilds_the_computed_exhibit_and_keeps_writer_tables(session, monkeypatch) -> None:
    run(session, monkeypatch, ProposalWriterRequest(force_llm=True, include_exhibits=True), exhibits=[WRITER_TABLE])
    proposal_id = session.exec(__import__("sqlmodel").select(Proposal)).one().id
    new_model = PricingCostModel(
        billing_rate=150, recommended_weekly_hours=20, total_hours=30, total_budget=4500,
        milestones=[dict(milestone="M1", scope="Pilot", hours=30, estimate=4500, tasks=[dict(task="Redesign intake", hours=30)])],
    )
    monkeypatch.setattr(pws, "_run_crewai_pricing_modeler", lambda *a, **k: new_model)
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest

    pws.regenerate_proposal_section(session, proposal_id, ProposalSectionRegenerateRequest(section_key="pricing"))
    output = json.loads(pws._latest_writer_run(session, proposal_id).output_json)
    assert output["exhibits"][0]["rows"] == [["M1", "Redesign intake", "30", ""]]
    assert output["exhibits"][1]["title"] == "Capacity options"
from fastapi.testclient import TestClient

from app.core.db import get_session
from app.main import app
from app.schemas.proposal_writer import Exhibit, ProposalDraftUpdate


def saved_output(session, proposal_id) -> dict:
    return json.loads(pws._latest_writer_run(session, proposal_id).output_json)


def test_update_draft_saves_valid_exhibits_and_keeps_them_across_other_edits(session, monkeypatch) -> None:
    run(session, monkeypatch, ProposalWriterRequest(force_llm=True))
    proposal_id = session.exec(__import__("sqlmodel").select(Proposal)).one().id
    pws.update_latest_proposal_draft(session, proposal_id, ProposalDraftUpdate(exhibits=[Exhibit(**WRITER_TABLE)]))
    assert saved_output(session, proposal_id)["exhibits"][0]["title"] == "Capacity options"
    pws.update_latest_proposal_draft(session, proposal_id, ProposalDraftUpdate(issues_you_face="Edited."))
    after = saved_output(session, proposal_id)
    assert after["issues_you_face"] == "Edited." and after["exhibits"][0]["title"] == "Capacity options"
    pws.update_latest_proposal_draft(session, proposal_id, ProposalDraftUpdate(exhibits=[]))
    assert "exhibits" not in saved_output(session, proposal_id)


def test_update_draft_rejects_an_invalid_exhibit_and_saves_nothing(session, monkeypatch) -> None:
    run(session, monkeypatch, ProposalWriterRequest(force_llm=True))
    proposal_id = session.exec(__import__("sqlmodel").select(Proposal)).one().id
    before = pws._latest_writer_run(session, proposal_id).id
    bad = Exhibit(**{**WRITER_TABLE, "rows": [["4 people", "$5,000"]]})
    with pytest.raises(ex.ExhibitValidationError) as caught:
        pws.update_latest_proposal_draft(session, proposal_id, ProposalDraftUpdate(exhibits=[bad]))
    assert any("currency" in p for p in caught.value.problems)
    assert pws._latest_writer_run(session, proposal_id).id == before


def test_patch_route_returns_422_for_invalid_exhibits(session, monkeypatch) -> None:
    run(session, monkeypatch, ProposalWriterRequest(force_llm=True))
    proposal_id = session.exec(__import__("sqlmodel").select(Proposal)).one().id
    app.dependency_overrides[get_session] = lambda: session
    try:
        response = TestClient(app).patch(f"/api/v1/proposals/{proposal_id}/agents/draft", json={"exhibits": [{**WRITER_TABLE, "rows": [["a", "b", "c"]]}]})
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 422
    assert "row 1" in json.dumps(response.json())


def test_exhibits_are_not_a_regenerable_section(session, monkeypatch) -> None:
    run(session, monkeypatch, ProposalWriterRequest(force_llm=True, include_exhibits=True))
    proposal_id = session.exec(__import__("sqlmodel").select(Proposal)).one().id
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest

    with pytest.raises(ValueError):
        pws.regenerate_proposal_section(session, proposal_id, ProposalSectionRegenerateRequest(section_key="exhibits"))


def test_writer_intro_whitespace_is_collapsed_not_dropped(session, monkeypatch) -> None:
    table = {**WRITER_TABLE, "intro": "Two staffing\noptions.\n# Executive Summary"}
    output = run(session, monkeypatch, ProposalWriterRequest(force_llm=True, include_exhibits=True), exhibits=[table])
    assert output["exhibits"][1]["intro"] == "Two staffing options. # Executive Summary"


def test_non_object_writer_exhibits_are_noted(session, monkeypatch) -> None:
    raw = {**writer_draft().model_dump(), "exhibits": ["a string table", None, WRITER_TABLE]}
    monkeypatch.setattr(pws, "_run_crewai_writer", lambda *a, **k: ProposalDraft.model_validate(raw))
    result = pws.run_proposal_writer(session, seed(session).id, ProposalWriterRequest(force_llm=True, include_exhibits=True))
    output = json.loads(result.output_json)
    assert [e["title"] for e in output["exhibits"]] == ["Milestone task breakdown", "Capacity options"]
    assert any('Exhibit "a string table" was dropped' in n for n in output["adversarial_estimate_notes"])
    assert any('Exhibit "(not an object)" was dropped' in n for n in output["adversarial_estimate_notes"])


def test_include_exhibits_is_recorded_on_the_run_and_restored(session, monkeypatch) -> None:
    run(session, monkeypatch, ProposalWriterRequest(force_llm=True, include_exhibits=True))
    proposal_id = session.exec(__import__("sqlmodel").select(Proposal)).one().id
    latest = pws._latest_writer_run(session, proposal_id)
    assert json.loads(latest.input_json)["include_exhibits"] is True
    assert pws._writer_request_from_run(latest).include_exhibits is True
