"""Planning-engagement writer path with the LLM stages faked.

The Hoyack path is pinned by tests/test_golden_hoyack.py; nothing here may
require editing that file.
"""

import json
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlmodel import Session, SQLModel, create_engine, select

import app.services.proposal_writer_service as pws
from app.models import AgentRun, Client, PricingModel, Proposal, QARecord
from app.schemas.planning import PlanningScopeInputs
from app.schemas.proposal_writer import PlanningDraft, ProposalDraft, ProposalDraftUpdate, ProposalWriterRequest
from app.services.pricing.planning import IMPLEMENTATION_PRICING_NOTE, PlanningRules, price_planning_scope

FIXED_SETTINGS = {"llm_provider": "openai", "llm_model": "gpt-5.6-sol", "reasoning_effort": "medium", "default_weekly_hours": 15}
RULES = PlanningRules(5.0, 100, 16, 1000, (1000.0, 100000.0), "test-catalog")


def saas_scope(**overrides) -> PlanningScopeInputs:
    base = dict(engagement_kind="greenfield", functional_areas=8, has_ux=True, ux_views=12, prototype=True, external_integrations=3, research_items=2, compliance_or_nfr=True, rationale="Eight areas named in the brief.")
    base.update(overrides)
    return PlanningScopeInputs(**base)


def narrative(**overrides) -> ProposalDraft:
    base = dict(
        overview_objectives="Plan the orchestrator before any build is priced.",
        issues_you_face="Milestones M1-M4 cannot be priced honestly before requirements exist.",
        solutions_that_define_success="FRD, UX spec, prototype, backend and database specs, code planning, PRDs, story points.",
        scope_limitations=["Implementation is scoped and priced after planning."],
        pricing="Rendered from the planning table.",
        executive_summary="Pat, thank you. Hoyack is the right partner. The next step is to approve this proposal.",
        adversarial_estimate_notes=["internal"],
        research_plan=[],
    )
    base.update(overrides)
    return ProposalDraft(**base)


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _key: FIXED_SETTINGS)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


def seed(session: Session, **proposal_kwargs) -> Proposal:
    client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Planning", **proposal_kwargs)
    session.add(proposal)
    session.commit()
    session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes", question="Notes", answer="Build a small orchestrator with M1-M4."))
    session.commit()
    session.refresh(proposal)
    return proposal


def test_pricing_method_is_forced_to_fixed_price_for_planning_kinds() -> None:
    assert ProposalWriterRequest(engagement_kind="greenfield").pricing_method == "fixed_price"
    assert ProposalWriterRequest(engagement_kind="audit", pricing_method="auto").pricing_method == "fixed_price"
    assert ProposalWriterRequest(engagement_kind="implementation", pricing_method="t_and_m").pricing_method == "t_and_m"
    assert ProposalWriterRequest(pricing_method="t_and_m").pricing_method == "t_and_m"
    with pytest.raises(ValidationError, match="fixed_price"):
        ProposalWriterRequest(engagement_kind="greenfield", pricing_method="t_and_m")
    with pytest.raises(ValidationError):
        ProposalWriterRequest(engagement_kind="rewrite")


def test_planning_context_states_the_engagement_and_rules(session) -> None:
    proposal = seed(session)
    client = session.get(Client, proposal.client_id)
    context = pws._proposal_context(proposal, client, [], None, ProposalWriterRequest(engagement_kind="audit"), planning_block="PLANNING BLOCK")
    assert "Engagement kind: planning (audit)" in context
    assert "Selected pricing method: fixed_price" in context
    assert "Planning engagement rules:" in context
    assert "the only price in the document is the planning fixed fee" in context
    assert "PLANNING BLOCK" in context
    plain = pws._proposal_context(proposal, client, [], None, ProposalWriterRequest())
    assert "Engagement kind" not in plain and "Planning engagement rules" not in plain


def test_writer_request_round_trips_planning_fields_through_run_input() -> None:
    scope = saas_scope()
    run = AgentRun(proposal_id=UUID(int=1), agent_name="proposal_writer", input_json=json.dumps({
        "engagement_kind": "brownfield", "planning_tier": "sprint", "planning_scope_override": scope.model_dump(), "pricing_method": "fixed_price",
    }))
    request = pws._writer_request_from_run(run)
    assert request.engagement_kind == "brownfield"
    assert request.planning_tier == "sprint"
    assert request.planning_scope_override == scope
    assert request.pricing_method == "fixed_price"
    assert pws._planning_request_fields(ProposalWriterRequest()) == {}
    assert pws._planning_request_fields(request)["engagement_kind"] == "brownfield"


def test_planning_draft_satisfies_the_shared_draft_reader_contract() -> None:
    table = price_planning_scope(saas_scope(), 150, rules=RULES)
    draft = PlanningDraft(**narrative().model_dump(), planning_table=table, planning_scope=saas_scope())
    reread = ProposalDraft.model_validate_json(draft.model_dump_json())
    assert reread.pricing == draft.pricing
    assert json.loads(draft.model_dump_json())["planning_table"]["fixed_fee"] == 15000
    assert ProposalDraft.model_json_schema() == json.loads((Path(__file__).parent / "golden" / "hoyack_draft_schema.json").read_text())


def test_writer_request_recovers_planning_kind_from_a_stored_table() -> None:
    table = price_planning_scope(saas_scope(tier="poc"), 150, rules=RULES)
    draft = PlanningDraft(**narrative().model_dump(), planning_table=table, planning_scope=saas_scope(tier="poc"))
    run = AgentRun(proposal_id=UUID(int=1), agent_name="proposal_writer", input_json=json.dumps({"edited_from_run_id": "x"}), output_json=draft.model_dump_json())
    request = pws._writer_request_from_run(run)
    assert request.engagement_kind == "greenfield" and request.planning_tier == "poc" and request.pricing_method == "fixed_price"
    hoyack = AgentRun(proposal_id=UUID(int=1), agent_name="proposal_writer", input_json="{}", output_json=narrative().model_dump_json())
    assert pws._writer_request_from_run(hoyack).engagement_kind is None
    assert pws._inherited_request_fields(hoyack) == {}
    assert pws._inherited_request_fields(run)["engagement_kind"] == "greenfield"


def test_update_latest_draft_preserves_planning_fields(session) -> None:
    proposal = seed(session)
    table = price_planning_scope(saas_scope(), 150, rules=RULES)
    draft = PlanningDraft(**narrative().model_dump(), planning_table=table, planning_scope=saas_scope())
    session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"engagement_kind": "greenfield", "billing_rate_override": 175}), output_json=draft.model_dump_json(), model_used="fake", status="completed"))
    session.commit()
    updated = pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited."))
    stored = json.loads(updated.output_json)
    assert stored["overview_objectives"] == "Edited."
    assert stored["planning_table"]["fixed_fee"] == 15000
    assert stored["planning_scope"]["functional_areas"] == 8
    carried = json.loads(updated.input_json)
    assert carried["edit_fields"] == ["overview_objectives"]
    assert carried["engagement_kind"] == "greenfield" and carried["pricing_method"] == "fixed_price" and carried["billing_rate_override"] == 175
    assert pws._writer_request_from_run(updated).engagement_kind == "greenfield"


def test_update_latest_draft_output_is_unchanged_for_hoyack_drafts(session) -> None:
    proposal = seed(session)
    hoyack = narrative()
    original = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json="{}", output_json=hoyack.model_dump_json(), model_used="fake", status="completed")
    session.add(original)
    session.commit()
    updated = pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited."))
    expected = hoyack.model_copy(update={"overview_objectives": "Edited."}).model_dump_json()
    assert updated.output_json == expected
    assert json.loads(updated.input_json) == {"edited_from_run_id": str(original.id), "edit_fields": ["overview_objectives"]}
