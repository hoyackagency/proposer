# backend/tests/test_exhibits_writer.py
import json

import pytest
from sqlmodel import Session, SQLModel, create_engine

import app.services.proposal_writer_service as pws
from app.models import Client, Proposal, QARecord
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalWriterRequest
from app.services import exhibits as ex

FIXED_SETTINGS = {"llm_provider": "openai", "llm_model": "gpt-5.6-sol", "reasoning_effort": "medium", "default_weekly_hours": 15}
FAKE_LLM = {"provider": "openai", "model_name": "fake", "model_string": "openai/fake", "reasoning_effort": "medium", "anthropic_effort": "high", "supports_reasoning_effort": False, "thinking": None}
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
    monkeypatch.setattr(pws, "_configure_crewai_provider_env", lambda _provider: None)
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
