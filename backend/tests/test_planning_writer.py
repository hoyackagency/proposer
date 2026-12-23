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

FIXED_SETTINGS = {"hermes_profile": "proposal-writer", "default_weekly_hours": 15}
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
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_SETTINGS)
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
    context = pws._proposal_context(proposal, client, [], None, ProposalWriterRequest(engagement_kind="audit"), planning_block="PLANNING BLOCK", session=session)
    assert "Engagement kind: planning (audit)" in context
    assert "Selected pricing method: fixed_price" in context
    assert "Planning engagement rules:" in context
    assert "the only price in the document is the planning fixed fee" in context
    assert "PLANNING BLOCK" in context
    plain = pws._proposal_context(proposal, client, [], None, ProposalWriterRequest(), session=session)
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


import re

import app.services.planning_writer_service as planning_writer
from app.models import Campaign
from app.services.commercial import hourly_terms_sentence
from tests.settings_fixtures import HOYACK_SETTINGS
from app.services.planning_writer_service import (
    UNEXPECTED_PRICE_REASON, allowed_amounts, planning_payment_terms, pricing_allowed_amounts,
    render_planning_pricing_markdown, unexpected_amounts,
)

FAKE_LLM = {"provider": "hermes", "hermes_profile": "test-profile", "model_name": "test-profile", "model_string": "openai/hermes-agent",
            "base_url": "http://gateway.test:8643/p/test-profile/v1", "api_key": "test-hermes-key", "timeout": 900.0, "model_used": "hermes/test-profile"}


@pytest.fixture
def fake_llm(monkeypatch):
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request, role="writer", **_: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    monkeypatch.setattr(planning_writer, "_size_scope_with_llm", lambda context, request, kind, **_: saas_scope(engagement_kind=kind))
    monkeypatch.setattr(planning_writer, "_write_narrative_with_llm", lambda context, request, **_: narrative())
    yield monkeypatch


def dollar_amounts(text: str) -> set[float]:
    return {float(m.replace(",", "")) for m in re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)", text)}


def test_greenfield_run_prices_from_the_catalog_and_stores_the_table(session, fake_llm) -> None:
    proposal = seed(session)
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", force_llm=True))
    assert run.status == "completed"
    assert run.model_used == "hermes/test-profile"
    output = json.loads(run.output_json)
    table = output["planning_table"]
    assert table["fixed_fee"] == 15000 and table["billed_hours"] == 100 and table["tier"] == "sprint"
    assert table["catalog_version"]
    assert output["planning_scope"]["functional_areas"] == 8
    assert output["pricing_model"]["total_budget"] == 15000
    assert "$15,000" in output["pricing"] and "$150/hr" in output["pricing"]
    assert IMPLEMENTATION_PRICING_NOTE in output["pricing"]
    assert "Payment terms:" in output["pricing"]
    assert dollar_amounts(output["pricing"]) <= {15000, 150, 3000, 12000}
    assert "| Deliverable group | Deliverables | Hours |" in output["pricing"]
    assert "Code planning" in output["pricing"] and "Review and iteration" in output["pricing"]
    record = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).one()
    assert record.model_type == "planning_fixed"
    assert record.total_project_budget == 15000 and record.estimated_hours == 100 and record.hourly_rate == 150
    assert json.loads(record.value_outputs_json)["fixed_fee"] == 15000
    assert json.loads(record.value_inputs_json)["ux_views"] == 12
    stored_input = json.loads(run.input_json)
    assert stored_input["engagement_kind"] == "greenfield" and stored_input["pricing_method"] == "fixed_price"
    assert stored_input["pricing_model_id"] == str(record.id)
    assert stored_input["hermes_profile"] == "test-profile"  # the resolved profile; the request named none
    assert pws._writer_request_from_run(run).engagement_kind == "greenfield"


def test_executive_summary_is_strengthened_and_signed(session, fake_llm) -> None:
    proposal = seed(session)
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    summary = json.loads(run.output_json)["executive_summary"]
    assert summary.endswith("https://calendly.com/hoyack")
    assert "thank you" in summary.lower()
    # A planning proposal's summary is the same letter to the named contact: the greeting is on a line of its own.
    assert summary.startswith("Pat,\n\nThank you. Hoyack is the right partner.")


def test_extra_dollar_figure_marks_the_run_needs_review(session, fake_llm) -> None:
    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", lambda context, request, **_: narrative(solutions_that_define_success="Implementation will be about $4,200."))
    proposal = seed(session)
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    assert run.status == "needs_review"
    assert run.error_message.startswith(f"{UNEXPECTED_PRICE_REASON}: solutions_that_define_success: $4,200")
    assert json.loads(run.output_json)["planning_table"]["fixed_fee"] == 15000
    assert json.loads(run.input_json)["review_reasons"] == ["solutions_that_define_success: $4,200"]
    assert json.loads(run.input_json)["hermes_profile"] == "test-profile"  # the model wrote this draft
    assert session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).one().model_type == "planning_fixed"


def test_incoherent_sizing_fails_the_run_without_fallback(session, fake_llm) -> None:
    fake_llm.setattr(planning_writer, "_size_scope_with_llm", lambda context, request, kind, **_: saas_scope(prototype=True, ux_views=0))
    proposal = seed(session)
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    assert run.status == "failed"
    assert "PlanningPricingError" in run.error_message and "prototype" in run.error_message
    assert run.model_used == "planning-failed"
    assert run.output_json == "{}"
    assert json.loads(run.input_json)["hermes_profile"] is None  # a failed run keeps the request's value
    assert session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).first() is None


def test_scope_override_skips_the_sizing_model_and_tier_override_wins(session, fake_llm) -> None:
    def explode(context, request, kind, **_):
        raise AssertionError("sizing model must not run when a scope override is supplied")
    fake_llm.setattr(planning_writer, "_size_scope_with_llm", explode)
    proposal = seed(session)
    request = ProposalWriterRequest(engagement_kind="greenfield", planning_tier="poc", planning_scope_override=saas_scope())
    run = pws.run_proposal_writer(session, proposal.id, request)
    assert run.status == "completed"
    table = json.loads(run.output_json)["planning_table"]
    assert table["tier"] == "poc" and table["tier_source"] == "requested" and table["billed_hours"] == 48
    assert json.loads(run.input_json)["planning_scope_override"]["ux_views"] == 12


def test_billing_rate_comes_from_override_then_proposal_then_client(session, fake_llm) -> None:
    proposal = seed(session, billing_rate_override=175)
    assert json.loads(pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield")).output_json)["planning_table"]["billing_rate"] == 175
    assert json.loads(pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", billing_rate_override=250)).output_json)["planning_table"]["billing_rate"] == 250
    plain = seed(session)
    assert json.loads(pws.run_proposal_writer(session, plain.id, ProposalWriterRequest(engagement_kind="greenfield")).output_json)["planning_table"]["billing_rate"] == 150


def test_non_round_rate_formats_cleanly(session, fake_llm) -> None:
    proposal = seed(session, billing_rate_override=137.5)
    request = ProposalWriterRequest(engagement_kind="greenfield", planning_tier="poc", planning_scope_override=PlanningScopeInputs(engagement_kind="greenfield", functional_areas=1, has_ux=False))
    run = pws.run_proposal_writer(session, proposal.id, request)
    assert run.status == "completed"
    pricing = json.loads(run.output_json)["pricing"]
    assert "$2,200" in pricing and "$137.50/hr" in pricing
    assert "$440" in pricing and "$1,760" in pricing
    assert dollar_amounts(pricing) == {2200, 137.5, 440, 1760}


def test_constraint_payment_terms_override_the_deposit_split(session, fake_llm) -> None:
    proposal = seed(session)
    request = ProposalWriterRequest(engagement_kind="greenfield", adversarial_constraints="No deposit; invoice on substantial completion, net 30.")
    run = pws.run_proposal_writer(session, proposal.id, request)
    pricing = json.loads(run.output_json)["pricing"]
    assert "will not invoice a project deposit" in pricing
    assert "20% of the fixed planning fee" not in pricing
    assert pricing.count("Payment terms:") == 1


def test_rendered_pricing_survives_sanitizer_and_updraft_patterns(session, fake_llm) -> None:
    proposal = seed(session)
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    output = json.loads(run.output_json)
    assert pws._remove_internal_language(output["pricing"]) == output["pricing"]
    assert re.search(r"100[ -]?(hours?|h)\b", run.output_json.lower()) is None
    assert "100-hour" not in run.output_json


def test_audit_run_uses_the_remediation_note(session, fake_llm) -> None:
    fake_llm.setattr(planning_writer, "_size_scope_with_llm", lambda context, request, kind, **_: PlanningScopeInputs(engagement_kind=kind, functional_areas=3, repos_or_locations=2, approx_loc_k=300))
    proposal = seed(session)
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="audit"))
    output = json.loads(run.output_json)
    assert "Remediation is not priced here." in output["pricing"]
    assert output["planning_table"]["engagement_kind"] == "audit"
    assert "Findings report" in output["pricing"]


def test_planning_kind_wins_over_thunderstaff_campaign(session, fake_llm) -> None:
    campaign = Campaign(name="TS", variant="thunderstaff_subscription")
    session.add(campaign)
    session.commit()
    proposal = seed(session, campaign_ids_json=json.dumps([str(campaign.id)]))
    # SQLite cannot look a Campaign up by its string id (Postgres can); pin the lookup so the
    # campaign still resolves to the Thunderstaff variant and the planning branch has to win.
    fake_llm.setattr(pws, "_proposal_campaigns", lambda _proposal: [campaign])
    seen: dict[str, str] = {}

    def capture(context, request, **_):
        seen["context"] = context
        return narrative()

    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", capture)
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    assert run.status == "completed"
    assert json.loads(run.output_json)["planning_table"]["fixed_fee"] == 15000
    assert "subscription_pricing" not in json.loads(run.output_json)
    assert "ThunderStaff subscription engagement" not in seen["context"]
    assert "Preserve Hoyack's founder-led, practical style." in seen["context"]
    assert "Planning engagement rules:" in seen["context"]


def test_no_engagement_kind_never_enters_the_planning_path(session, fake_llm, monkeypatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("planning path must not run without a planning engagement_kind")
    monkeypatch.setattr(planning_writer, "run_planning_writer", explode)
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *args, **kwargs: narrative(pricing_model=None))
    proposal = seed(session)
    for request in (ProposalWriterRequest(), ProposalWriterRequest(engagement_kind="implementation", pricing_method="t_and_m")):
        run = pws.run_proposal_writer(session, proposal.id, request)
        assert run.status == "completed"
        assert "planning_table" not in json.loads(run.output_json)


def test_regenerating_pricing_on_a_planning_draft_reprices_deterministically(session, fake_llm) -> None:
    proposal = seed(session)
    first = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    assert json.loads(first.output_json)["planning_table"]["fixed_fee"] == 15000
    fake_llm.setattr(planning_writer, "_size_scope_with_llm", lambda context, request, kind, **_: saas_scope(ux_views=40))
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing", instruction="More views."))
    stored = json.loads(regenerated.output_json)
    assert regenerated.status == "section-regenerated"
    assert stored["planning_table"]["fixed_fee"] == 22500 and stored["pricing_model"]["total_budget"] == 22500
    assert "$22,500" in stored["pricing"]
    assert stored["overview_objectives"] == narrative().overview_objectives


def test_regenerating_pricing_after_a_manual_edit_stays_deterministic(session, fake_llm) -> None:
    proposal = seed(session)
    pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", billing_rate_override=175))
    pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited by hand."))
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing"))
    stored = json.loads(regenerated.output_json)
    assert stored["planning_table"]["fixed_fee"] == 17500 and stored["planning_table"]["billing_rate"] == 175
    assert stored["overview_objectives"] == "Edited by hand."
    assert "$17,500" in stored["pricing"]
    rows = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).all()
    assert len(rows) == 2 and {row.model_type for row in rows} == {"planning_fixed"}
    # A second regeneration, now derived from the section-regenerated run, still carries the planning identity.
    again = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="executive_summary"))
    assert json.loads(again.output_json)["planning_table"]["fixed_fee"] == 17500
    assert json.loads(again.input_json)["engagement_kind"] == "greenfield"
    assert {row.model_type for row in session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).all()} == {"planning_fixed"}


def test_regenerating_a_narrative_section_keeps_the_planning_table(session, fake_llm) -> None:
    proposal = seed(session)
    pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", lambda context, request, **_: narrative(overview_objectives="Regenerated overview."))
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
    stored = json.loads(regenerated.output_json)
    assert stored["overview_objectives"] == "Regenerated overview."
    assert stored["planning_table"]["fixed_fee"] == 15000


def test_render_and_price_check_helpers_directly() -> None:
    table = price_planning_scope(saas_scope(), 150, rules=RULES)
    commercial = HOYACK_SETTINGS.commercial
    text = render_planning_pricing_markdown(table, planning_payment_terms(table, hourly_terms_sentence(commercial), commercial))
    assert "| Fixed planning fee | $15,000 |" in text
    assert "| Billed hours | 100 |" in text
    assert "| Timeline | 2 weeks |" in text
    assert "| Engagement | Greenfield planning sprint |" in text
    assert allowed_amounts(table, commercial) == {15000, 3000, 12000}
    assert pricing_allowed_amounts(table, commercial) == {15000, 3000, 12000, 150}
    clean = narrative(pricing=text)
    assert unexpected_amounts(clean, allowed_amounts(table, commercial), pricing_allowed_amounts(table, commercial)) == []
    dirty = narrative(pricing=text, executive_summary="Budget $9,999 later.", scope_limitations=["Cap at $5,000."])
    assert unexpected_amounts(dirty, allowed_amounts(table, commercial), pricing_allowed_amounts(table, commercial)) == ["scope_limitations: $5,000", "executive_summary: $9,999"]
    rate_leak = narrative(pricing=text, overview_objectives="At $150 an hour this fits.")
    assert unexpected_amounts(rate_leak, allowed_amounts(table, commercial), pricing_allowed_amounts(table, commercial)) == ["overview_objectives: $150"]


def test_extra_dollar_figure_in_a_regenerated_section_marks_the_run_needs_review(session, fake_llm) -> None:
    proposal = seed(session)
    assert pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield")).status == "completed"
    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", lambda context, request, **_: narrative(overview_objectives="Implementation will run about $48,000 after planning."))
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
    assert regenerated.status == "needs_review"
    assert regenerated.error_message == f"{UNEXPECTED_PRICE_REASON}: overview_objectives: $48,000"
    stored = json.loads(regenerated.output_json)
    assert stored["overview_objectives"] == "Implementation will run about $48,000 after planning."
    assert stored["planning_table"]["fixed_fee"] == 15000
    carried = json.loads(regenerated.input_json)
    assert carried["review_reasons"] == ["overview_objectives: $48,000"]
    assert carried["engagement_kind"] == "greenfield"
    # The merged run is what the UI and the document read, so the flag has to sit on it.
    assert pws._latest_writer_run(session, proposal.id).id == regenerated.id
    assert pws.latest_proposal_draft(session, proposal.id).overview_objectives == stored["overview_objectives"]


def test_regeneration_flagged_only_on_an_unmerged_field_saves_a_clean_run(session, fake_llm) -> None:
    proposal = seed(session)
    pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", lambda context, request, **_: narrative(overview_objectives="Regenerated overview.", solutions_that_define_success="Implementation will be about $4,200."))
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
    assert regenerated.status == "section-regenerated" and regenerated.error_message is None
    stored = json.loads(regenerated.output_json)
    assert stored["overview_objectives"] == "Regenerated overview."
    assert stored["solutions_that_define_success"] == narrative().solutions_that_define_success
    assert json.loads(regenerated.input_json)["review_reasons"] == []
    # The fresh run was flagged on the field that was not merged; only the saved draft decides the status.
    source = session.get(AgentRun, UUID(json.loads(regenerated.input_json)["source_regeneration_run_id"]))
    assert source.status == "needs_review"


def test_update_latest_draft_output_is_unchanged_for_thunderstaff_drafts(session) -> None:
    """Thunderstaff extras were dropped on edit before planning existed; they still are."""
    proposal = seed(session)
    raw = {**narrative().model_dump(), "subscription_pricing": {"monthly_shown": 1953.73}, "roi": None}
    original = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json="{}", output_json=json.dumps(raw), model_used="fake", status="completed")
    session.add(original)
    session.commit()
    updated = pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited."))
    assert updated.output_json == narrative().model_copy(update={"overview_objectives": "Edited."}).model_dump_json()
    assert json.loads(updated.input_json) == {"edited_from_run_id": str(original.id), "edit_fields": ["overview_objectives"]}


def test_manual_edit_rechecks_the_planning_price_guard(session, fake_llm) -> None:
    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", lambda context, request, **_: narrative(issues_you_face="Implementation is roughly $40,000."))
    proposal = seed(session)
    flagged = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    assert flagged.status == "needs_review"
    still = pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited a different field."))
    assert still.status == "needs_review"
    assert still.error_message == f"{UNEXPECTED_PRICE_REASON}: issues_you_face: $40,000"
    assert json.loads(still.input_json)["review_reasons"] == ["issues_you_face: $40,000"]
    cleaned = pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(issues_you_face="No figures here."))
    assert cleaned.status == "edited" and cleaned.error_message is None
    assert json.loads(cleaned.input_json)["review_reasons"] == []
    assert json.loads(cleaned.output_json)["planning_table"]["fixed_fee"] == 15000


def test_regenerating_a_narrative_section_reuses_the_stored_scope(session, fake_llm) -> None:
    proposal = seed(session)
    first = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))

    def explode(context, request, kind, **_):
        raise AssertionError("regenerating a narrative section must not re-size the plan")

    fake_llm.setattr(planning_writer, "_size_scope_with_llm", explode)
    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", lambda context, request, **_: narrative(overview_objectives="Regenerated overview."))
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
    stored = json.loads(regenerated.output_json)
    assert stored["overview_objectives"] == "Regenerated overview."
    assert stored["planning_table"] == json.loads(first.output_json)["planning_table"]
    rows = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).all()
    assert len(rows) == 2 and {row.model_type for row in rows} == {"planning_fixed"}
    merged_input = json.loads(regenerated.input_json)
    assert merged_input["pricing_model_id"] in {str(row.id) for row in rows}
    assert merged_input["planning_scope_override"] is None


def test_planning_run_without_any_rate_fails_instead_of_guessing(session, fake_llm) -> None:
    from app.services.commercial import BILLING_RATE_MISSING, BillingRateMissing
    from tests.settings_fixtures import seed_hoyack_settings, with_commercial

    seed_hoyack_settings(session)
    with_commercial(session, default_billing_rate=None)  # no organization default either (step 5: it is a setting)
    client = Client(company_name="No Rate Co", contact_name="Pat", billing_rate=None)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Planning")
    session.add(proposal)
    session.commit()
    with pytest.raises(BillingRateMissing, match=BILLING_RATE_MISSING):
        pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    assert session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).first() is None
    assert session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).first() is None
    ok = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", billing_rate_override=150))
    assert ok.status == "completed"
    assert json.loads(ok.output_json)["planning_table"]["billing_rate"] == 150


def test_narrative_regeneration_keeps_the_previous_pricing_row_and_rejects_a_bad_stored_scope(session, fake_llm) -> None:
    proposal = seed(session)
    first = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield"))
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="issues_you_face"))
    assert json.loads(regenerated.input_json)["pricing_model_id"] == json.loads(first.input_json)["pricing_model_id"]
    broken = json.loads(regenerated.output_json)
    broken["planning_scope"]["functional_areas"] = 0
    session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=regenerated.input_json, output_json=json.dumps(broken), model_used="fake", status="edited"))
    session.commit()
    with pytest.raises(ValueError, match="stored planning scope is invalid"):
        pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="issues_you_face"))


def test_client_deal_source_stays_out_of_both_writer_context_paths(session) -> None:
    proposal = seed(session)
    client = session.get(Client, proposal.client_id)
    client.source, client.source_id = "upwork", "~021234567890"
    for excerpt_chars in (None, 500):
        context = pws._proposal_context(proposal, client, [], None, ProposalWriterRequest(), excerpt_chars=excerpt_chars, session=session)
        assert "~021234567890" not in context and '"source"' not in context


def short_planning_summary() -> str:
    return (
        "The eight feature areas give us a useful orchestrator to plan, and the exception paths are where these projects usually go sideways. "
        "We’ll settle requirements and review loops before building, with acceptance checks for the happy path and the oddball cases. "
        "Want to set up a quick video intro, or would you rather I send the detailed proposal?"
    )


def test_short_planning_preserves_request_fee_voice_and_regeneration(session, fake_llm) -> None:
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest

    proposal = seed(session, upwork_safe=True, notes="short-planning-job")
    contexts = []

    def fake_narrative(context, request, **_):
        contexts.append(context)
        assert request.short_bid is True
        return narrative(executive_summary=short_planning_summary())

    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", fake_narrative)
    request = ProposalWriterRequest(engagement_kind="greenfield", short_bid=True, force_llm=True)
    run = pws.run_proposal_writer(session, proposal.id, request)
    output = json.loads(run.output_json)
    stored_input = json.loads(run.input_json)
    assert run.status == "completed"
    assert output["short_bid"] is True and stored_input["short_bid"] is True
    assert output["executive_summary"] == short_planning_summary()
    assert output["planning_table"]["fixed_fee"] == 15000
    assert "$15,000" in output["pricing"] and "| Deliverable group |" in output["pricing"]
    assert pws.short_bid_summary_instruction(proposal) in contexts[-1]
    assert "only the exact fixed planning fee of $15,000" in contexts[-1]
    assert pws._writer_request_from_run(run).short_bid is True

    regenerated = pws.regenerate_proposal_section(
        session, proposal.id, ProposalSectionRegenerateRequest(section_key="executive_summary"),
    )
    regenerated_output = json.loads(regenerated.output_json)
    assert regenerated_output["short_bid"] is True
    assert regenerated_output["executive_summary"] == short_planning_summary()
    assert regenerated_output["planning_table"]["fixed_fee"] == 15000
    assert json.loads(regenerated.input_json)["short_bid"] is True
    assert pws._writer_request_from_run(regenerated).short_bid is True
    assert pws.short_bid_summary_instruction(proposal) in contexts[-1]


def test_upwork_summary_planning_keeps_full_document_mode(session, fake_llm) -> None:
    proposal = seed(session, upwork_safe=True, notes="upwork-summary-planning-job")
    contexts = []

    def fake_narrative(context, request, **_):
        contexts.append(context)
        assert request.short_upwork_summary is True
        assert request.short_bid is None
        return narrative(executive_summary=short_planning_summary())

    fake_llm.setattr(planning_writer, "_write_narrative_with_llm", fake_narrative)
    request = ProposalWriterRequest(
        engagement_kind="greenfield", short_upwork_summary=True, force_llm=True
    )
    run = pws.run_proposal_writer(session, proposal.id, request)
    output = json.loads(run.output_json)
    stored_input = json.loads(run.input_json)
    assert run.status == "completed"
    assert output["short_upwork_summary"] is True
    assert output.get("short_bid", False) is False
    assert stored_input["short_upwork_summary"] is True
    assert "short_bid" not in stored_input
    assert output["executive_summary"] == short_planning_summary()
    assert output["planning_table"]["fixed_fee"] == 15000
    assert "$15,000" in output["pricing"] and "| Deliverable group |" in output["pricing"]
    assert pws.short_bid_summary_instruction(proposal) in contexts[-1]
    assert pws._writer_request_from_run(run).short_upwork_summary is True


@pytest.mark.parametrize("amount", ["$48,000", "$3,000"])
def test_short_planning_summary_rejects_implementation_or_non_fee_amounts(session, fake_llm, amount) -> None:
    proposal = seed(session, upwork_safe=True)
    fake_llm.setattr(
        planning_writer,
        "_write_narrative_with_llm",
        lambda context, request, **_: narrative(
            executive_summary=f"The later implementation figure is {amount}. Would you like the detailed proposal document already prepared?",
        ),
    )
    run = pws.run_proposal_writer(
        session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", short_bid=True, force_llm=True),
    )
    assert run.status == "needs_review"
    assert f"executive_summary: {amount}" in run.error_message
    assert json.loads(run.output_json)["planning_table"]["fixed_fee"] == 15000
    assert json.loads(run.input_json)["short_bid"] is True


def test_short_planning_writer_prompt_allows_only_the_fee_in_summary(session, monkeypatch) -> None:
    from app.services import llm_tasks

    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    proposal = seed(session, upwork_safe=True, notes="short-planning-prompt")
    sent = []
    monkeypatch.setattr(
        llm_tasks,
        "run_sequence",
        lambda profile, tasks, *, timeout, prior=None: sent.extend(tasks) or {
            "memo": "Bounded planning scope.", "write": narrative().model_dump_json(),
        },
    )
    context = pws.short_bid_summary_instruction(proposal) + "\nThe fixed planning fee is exactly $15,000."
    planning_writer._write_narrative_with_llm(
        context, ProposalWriterRequest(engagement_kind="greenfield", short_bid=True), session=session,
    )
    prompt = {task.name: task.description for task in sent}["write"]
    assert "executive_summary may state only the exact fixed planning fee" in prompt
    assert "Never write a dollar amount, an hour total, a phase duration or an implementation price anywhere" not in prompt
    assert "The executive_summary must thank the client" not in prompt
    assert context in prompt


# Updraft 16.3 (D-FPP2): a planning-only engagement the client asked for is billed at its real hours.
import math

from app.services import write_jobs


def audit_scope(**overrides) -> PlanningScopeInputs:
    base = dict(engagement_kind="audit", functional_areas=5, repos_or_locations=1, rationale="One repository to audit.")
    base.update(overrides)
    return PlanningScopeInputs(**base)


def test_actual_hours_planning_request_is_billed_at_real_hours_end_to_end(session, fake_llm) -> None:
    fake_llm.setattr(planning_writer, "_size_scope_with_llm", lambda context, request, kind, **_: audit_scope(engagement_kind=kind))
    proposal = seed(session)
    run = write_jobs.run_write(session, proposal.id, "write_from_input", {
        "input_text": "Audit our one Python repository and report findings.",
        "engagement_kind": "audit",
        "planning_billing": "actual_hours",
        "force_llm": True,
    })
    assert run.status == "completed", run.error_message
    output = json.loads(run.output_json)
    table = output["planning_table"]
    assert table["billing_mode"] == "actual_hours"
    assert table["raw_hours"] == 32.2  # intake 4 + FRD 4 + inventory 8 + findings 12, plus 15% review
    assert table["billed_hours"] == math.ceil(table["raw_hours"]) == 33  # the catalog's POC rounding bills 40
    assert table["fixed_fee"] == table["billed_hours"] * 150 == 4950
    assert "whole hours" in table["rounding_note"] and "sprint" not in table["rounding_note"]
    assert output["pricing_model"]["total_budget"] == 4950 and output["pricing_model"]["total_hours"] == 33
    stored_input = json.loads(run.input_json)
    assert stored_input["planning_billing"] == "actual_hours"
    assert stored_input["engagement_kind"] == "audit"
    assert pws._writer_request_from_run(run).planning_billing == "actual_hours"


def small_script_scope(**overrides) -> PlanningScopeInputs:
    """The job 2119657152489131855 shape: 59.8 raw hours, 100 h at the catalog sprint floor, 60 h actual."""
    base = dict(engagement_kind="greenfield", functional_areas=5, has_ux=False, external_integrations=0, research_items=4, rationale="A small script.")
    base.update(overrides)
    return PlanningScopeInputs(**base)


def test_planning_billing_is_validated_and_blank_is_none() -> None:
    assert ProposalWriterRequest(planning_billing="actual_hours").planning_billing == "actual_hours"
    assert ProposalWriterRequest(planning_billing=" ").planning_billing is None
    assert ProposalWriterRequest().planning_billing is None
    with pytest.raises(ValidationError):
        ProposalWriterRequest(engagement_kind="audit", planning_billing="hourly")


def test_writer_request_rebuilds_planning_billing_from_a_stored_run() -> None:
    stored = AgentRun(proposal_id=UUID(int=1), agent_name="proposal_writer", input_json=json.dumps({
        "engagement_kind": "greenfield", "planning_billing": "actual_hours", "pricing_method": "fixed_price",
    }))
    request = pws._writer_request_from_run(stored)
    assert request.planning_billing == "actual_hours"
    assert pws._planning_request_fields(request)["planning_billing"] == "actual_hours"
    assert "planning_billing" not in pws._planning_request_fields(ProposalWriterRequest(engagement_kind="greenfield"))
    assert pws._planning_request_fields(ProposalWriterRequest(planning_billing="actual_hours")) == {}
    # The mode is recovered from the stored table when the input dropped it (with or without engagement_kind).
    actual = price_planning_scope(small_script_scope(), 150, rules=RULES, billing="actual_hours")
    draft = PlanningDraft(**narrative().model_dump(), planning_table=actual, planning_scope=small_script_scope())
    for input_json in ({"edited_from_run_id": "x"}, {"engagement_kind": "greenfield"}):
        derived = AgentRun(proposal_id=UUID(int=1), agent_name="proposal_writer", input_json=json.dumps(input_json), output_json=draft.model_dump_json())
        assert pws._writer_request_from_run(derived).planning_billing == "actual_hours"
    # A run without the key, over a catalog table or an older table with no billing_mode, rebuilds with None.
    catalog = price_planning_scope(small_script_scope(), 150, rules=RULES)
    older = json.loads(PlanningDraft(**narrative().model_dump(), planning_table=catalog, planning_scope=small_script_scope()).model_dump_json())
    older["planning_table"].pop("billing_mode")
    for output_json in (PlanningDraft(**narrative().model_dump(), planning_table=catalog, planning_scope=small_script_scope()).model_dump_json(), json.dumps(older)):
        for input_json in ({"edited_from_run_id": "x"}, {"engagement_kind": "greenfield"}):
            run = AgentRun(proposal_id=UUID(int=1), agent_name="proposal_writer", input_json=json.dumps(input_json), output_json=output_json)
            rebuilt = pws._writer_request_from_run(run)
            assert rebuilt.engagement_kind == "greenfield" and rebuilt.planning_billing is None


def test_regenerating_an_actual_hours_draft_keeps_the_mode(session, fake_llm) -> None:
    fake_llm.setattr(planning_writer, "_size_scope_with_llm", lambda context, request, kind, **_: small_script_scope(engagement_kind=kind))
    proposal = seed(session)
    first = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", planning_billing="actual_hours"))
    table = json.loads(first.output_json)["planning_table"]
    assert table["billing_mode"] == "actual_hours" and table["billed_hours"] == 60 and table["fixed_fee"] == 9000
    from app.schemas.proposal_writer import ProposalSectionRegenerateRequest
    regenerated = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing"))
    stored = json.loads(regenerated.output_json)
    assert stored["planning_table"]["billing_mode"] == "actual_hours"
    assert stored["planning_table"]["billed_hours"] == 60 and stored["planning_table"]["fixed_fee"] == 9000
    assert stored["pricing_model"]["total_budget"] == 9000 and "$9,000" in stored["pricing"]
    assert json.loads(regenerated.input_json)["planning_billing"] == "actual_hours"
    # An edit, then a regeneration derived from the edited run, still never falls back to the 100-hour floor.
    pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited by hand."))
    again = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing"))
    again_table = json.loads(again.output_json)["planning_table"]
    assert again_table["billing_mode"] == "actual_hours" and again_table["fixed_fee"] == 9000
    assert json.loads(again.input_json)["planning_billing"] == "actual_hours"


def test_planning_billing_without_an_engagement_kind_never_enters_the_planning_path(session, fake_llm, monkeypatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("planning path must not run without a planning engagement_kind")
    monkeypatch.setattr(planning_writer, "run_planning_writer", explode)
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *args, **kwargs: narrative(pricing_model=None))
    proposal = seed(session)
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(planning_billing="actual_hours"))
    assert run.status == "completed"
    assert "planning_table" not in json.loads(run.output_json)
