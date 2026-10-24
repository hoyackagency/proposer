"""Gov section definitions, the outline slot on the draft and the prompt builders (Phase A: outline, budgets, model-written ids)."""
import json
from os.path import commonprefix

import pytest
from pydantic import ValidationError

from app.schemas.gov import (
    GovNarrative, GovOutline, GovProposalDraft, GovSection, GovTable, OutlineDeliverable, OutlineMilestone, OutlineRole,
    OutlineWorkPackage,
)
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import gov_writer_service as gov, hermes_client, llm_ledger, proposal_writer_service as pws
from app.services.document_profiles import (
    GOV_BY_ID, GOV_MODEL_SECTION_IDS, GOV_RULES, GOV_SECTIONS, TABLE_CELL_BUDGET_CHARS, parse_draft,
)
from app.services.gov_writer_service import outline_prompt, section_tail, shared_prefix, write_outline
from tests.test_gov import acme_narrative

# The inputs of the prompt builders and the section calls, in the shapes the writer passes them.
EVIDENCE = {
    "proposal": "Synthetic Acme RFP Response", "buyer": "Acme Manufacturing (synthetic)", "notes": "",
    "discovery": [{"source": "QA:1", "question": "Synthetic RFP", "answer": "Read PDF attachments from one shared mailbox."}],
    "bid_context": {"reference": "ACME-2026-017"}, "campaign_scope": [], "constraints": None, "target_budget": None,
    "engagement_kind": "implementation",
}
_PRICE_COLUMNS = list(GOV_BY_ID["price_cost"].columns)
PRICE = GovSection(
    id="price_cost", title=GOV_BY_ID["price_cost"].title, content="Pricing basis: fixed price. Total: $18,000.00.",
    table=GovTable(columns=_PRICE_COLUMNS, rows=[dict(zip(_PRICE_COLUMNS, ["P1", "Intake and review pilot", "1 milestone", "$18,000.00", "$18,000.00", "Fixed price", ""]))]),
)
OUTLINE = GovOutline(
    deliverables=[OutlineDeliverable(id="D1", name="Intake and review pilot", requirement_ids=["ACME-R1", "ACME-R2"], milestone="M1")],
    work_packages=[OutlineWorkPackage(name="Intake", summary="Read the shared mailbox into a review queue", requirement_ids=["ACME-R1"])],
    roles=[OutlineRole(role="Delivery lead", responsibility="Owns the schedule")],
    milestones=[OutlineMilestone(id="M1", name="Pilot accepted", timing="Week 6")],
    key_assumptions=["Acme provides mailbox access"],
)


def old_draft_json() -> str:
    """A stored Gov draft from before the outline slot existed: every field the draft had, none for the outline."""
    narrative = acme_narrative()
    draft = GovProposalDraft(
        sections=narrative.sections, assumptions=narrative.assumptions,
        commercial_variant="t_and_m", engagement_kind="implementation", cover={"title": "Synthetic Acme RFP Response"},
    )
    stored = json.loads(draft.model_dump_json())
    stored.pop("outline", None)
    return json.dumps(stored)


def test_the_models_schema_for_a_section_call_does_not_mention_the_outline():
    assert "outline" not in json.dumps(GovNarrative.model_json_schema())


def test_old_drafts_without_an_outline_still_parse_and_new_ones_keep_it():
    old = json.loads(old_draft_json())  # a stored draft from before: no "outline" key
    assert "outline" not in old
    assert parse_draft(old).outline is None
    draft = parse_draft({**old, "outline": GovOutline(deliverables=[OutlineDeliverable(id="D1", name="Pilot")], work_packages=[]).model_dump()})
    assert draft.outline.deliverables[0].id == "D1" and "outline" in json.loads(draft.model_dump_json())


def test_every_model_written_section_has_a_budget_and_the_rest_have_none():
    assert [s.id for s in GOV_SECTIONS if s.budget_chars] == list(GOV_MODEL_SECTION_IDS)
    assert GOV_BY_ID["technical_approach"].budget_chars == 9000 and GOV_BY_ID["price_cost"].budget_chars == 0


def test_the_agreed_budgets_are_in_place():
    assert {s.id: s.budget_chars for s in GOV_SECTIONS if s.budget_chars} == {
        "executive_summary": 3500, "requirements_understanding": 5000, "requirements_matrix": 1500, "technical_approach": 9000,
        "management_staffing": 5000, "schedule_deliverables": 3000, "quality_risk": 3500, "assumptions_exceptions": 4000,
    }
    assert TABLE_CELL_BUDGET_CHARS == 300


def test_a_stored_outline_round_trips_through_the_draft_json():
    outline = GovOutline(
        deliverables=[OutlineDeliverable(id="D1", name="Pilot", requirement_ids=["ACME-R1"], milestone="M1")],
        work_packages=[OutlineWorkPackage(name="Intake", summary="Read the mailbox", requirement_ids=["ACME-R1"])],
        roles=[OutlineRole(role="Delivery lead", responsibility="Owns the schedule")],
        milestones=[OutlineMilestone(id="M1", name="Pilot accepted", timing="Week 6")],
        key_assumptions=["Acme provides mailbox access"],
    )
    stored = json.loads(parse_draft({**json.loads(old_draft_json()), "outline": outline.model_dump()}).model_dump_json())
    assert parse_draft(stored).outline == outline


@pytest.mark.parametrize("model, valid", [
    (OutlineDeliverable, {"id": "D1", "name": "Pilot"}),
    (OutlineWorkPackage, {"name": "Intake", "summary": "Read the mailbox"}),
    (OutlineRole, {"role": "Delivery lead", "responsibility": "Owns the schedule"}),
    (OutlineMilestone, {"id": "M1", "name": "Pilot accepted"}),
    (GovOutline, {"deliverables": [], "work_packages": []}),
])
def test_every_outline_model_forbids_unknown_keys(model, valid):
    model.model_validate(valid)
    with pytest.raises(ValidationError):
        model.model_validate({**valid, "invented": "x"})


def test_all_section_prompts_share_one_prefix_and_differ_only_in_the_tail():
    prefix = shared_prefix(EVIDENCE, PRICE, OUTLINE)
    tails = {sid: section_tail(sid, None) for sid in GOV_MODEL_SECTION_IDS}
    assert all(t.startswith(f"\nSection: {sid}\nReturn only section {sid}.") for sid, t in tails.items())
    assert "Keep content within 9000 characters" in tails["technical_approach"]
    assert "Keep each table cell within 300 characters" in tails["requirements_matrix"] and "table cell" not in tails["executive_summary"]
    assert "Authoritative shared plan" in prefix and '"D1"' in prefix


def test_the_eight_section_prompts_agree_byte_for_byte_up_to_the_marker_line():
    prefix = shared_prefix(EVIDENCE, PRICE, OUTLINE)
    assert shared_prefix(EVIDENCE, PRICE, OUTLINE) == prefix  # the same inputs give the same bytes, so a prompt cache can reuse them
    prompts = {sid: prefix + section_tail(sid, None) for sid in GOV_MODEL_SECTION_IDS}
    assert len(prompts) == 8 and len(set(prompts.values())) == 8
    # Character by character the eight prompts part ways only after "Section: ": nothing per call sits inside the prefix.
    assert commonprefix(list(prompts.values())) == prefix + "\nSection: "
    assert not any(text in prefix for text in ("\nSection: ", "Return only section", "Operator instruction", "Keep content within"))


def test_the_shared_prefix_is_rules_definitions_plan_evidence_price_in_that_order_and_the_plan_is_optional():
    prefix = shared_prefix(EVIDENCE, PRICE, OUTLINE)
    plan = "\nAuthoritative shared plan (cite its ids and names):\n" + OUTLINE.model_dump_json()
    parts = [GOV_RULES + "\nSection definitions:\n", plan, "\nEvidence:\n" + json.dumps(EVIDENCE),
             "\nAuthoritative price section (do not repeat amounts elsewhere):\n" + PRICE.model_dump_json()]
    assert prefix.startswith(parts[0]) and prefix.endswith(parts[3])
    assert [prefix.index(p) for p in parts] == sorted(prefix.index(p) for p in parts)
    definitions = json.loads(prefix[len(parts[0]):prefix.index(plan)])
    assert [d["id"] for d in definitions] == [s.id for s in GOV_SECTIONS]
    assert all(set(d) == {"id", "title", "guidance", "columns"} for d in definitions)  # budgets are per call, so they live in the tail
    bare = shared_prefix(EVIDENCE, PRICE, None)
    assert "Authoritative shared plan" not in bare and bare == prefix.replace(plan, "")


def test_a_section_tail_ends_with_the_operator_instruction_only_when_one_is_given():
    plain = section_tail("technical_approach", None)
    assert "Operator instruction" not in plain and section_tail("technical_approach", "") == plain
    assert section_tail("technical_approach", "Stress the audit trail") == plain + " Operator instruction: Stress the audit trail"


@pytest.mark.parametrize("section_id", GOV_MODEL_SECTION_IDS)
def test_every_model_written_tail_carries_its_own_guidance_and_budget_and_the_cell_sentence_only_with_columns(section_id):
    definition = GOV_BY_ID[section_id]
    tail = section_tail(section_id, None)
    assert f"Preserve the supplied scope and pricing. {definition.guidance}" in tail
    assert f" Keep content within {definition.budget_chars} characters." in tail
    cell = f" Keep each table cell within {TABLE_CELL_BUDGET_CHARS} characters; the Requirement text is copied, not rewritten."
    assert (cell in tail) == bool(definition.columns)


def test_a_section_the_model_does_not_write_has_no_budget_sentence():
    # Reachable through a single-section write; "within 0 characters" would tell the model to write nothing.
    assert "Keep content within" not in section_tail("qualifications_past_performance", None)
    assert "Keep each table cell within 300 characters" in section_tail("qualifications_past_performance", None)
    assert "Keep content within" not in section_tail("appendices", None) and "table cell" not in section_tail("appendices", None)


def test_the_outline_prompt_asks_for_the_shared_plan_from_the_rules_evidence_and_price():
    prompt = outline_prompt(EVIDENCE, PRICE)
    ask = ("Write the shared plan for this proposal: deliverables with ids, work packages, proposed roles (never named people), "
           "milestones and key assumptions, consistent with the evidence and the price section.")
    assert prompt.startswith(GOV_RULES + "\n" + ask + "\n")
    assert "\nSection definitions:\n" in prompt and "\nEvidence:\n" + json.dumps(EVIDENCE) in prompt
    assert prompt.endswith("\nAuthoritative price section (do not repeat amounts elsewhere):\n" + PRICE.model_dump_json())
    assert "Return only section" not in prompt and "Authoritative shared plan" not in prompt


def test_the_outline_call_uses_the_gov_role_the_outline_caller_and_the_requested_effort(monkeypatch):
    seen = []
    monkeypatch.setattr(gov, "_call_json", lambda prompt, model, request, **kw: (seen.append((llm_ledger.current().caller, kw)), OUTLINE)[1])
    out = write_outline(EVIDENCE, PRICE, ProposalWriterRequest(), config={"hermes_profile": "gov-writer"}, reasoning_effort="high")
    assert out is OUTLINE and seen[0][0] == "gov.outline" and seen[0][1]["reasoning_effort"] == "high" and seen[0][1]["role"] == "gov"


def test_the_outline_call_sends_the_outline_prompt_for_the_outline_model_and_leaves_no_scope_behind(monkeypatch):
    seen = []
    monkeypatch.setattr(gov, "_call_json", lambda prompt, model, request, **kw: (seen.append((prompt, model, kw)), OUTLINE)[1])
    write_outline(EVIDENCE, PRICE, ProposalWriterRequest(), config={"hermes_profile": "gov-writer"}, reasoning_effort=None)
    [(prompt, model, kw)] = seen
    assert prompt == outline_prompt(EVIDENCE, PRICE) and model is GovOutline
    assert kw == {"role": "gov", "config": {"hermes_profile": "gov-writer"}, "reasoning_effort": None}
    assert llm_ledger.current().caller == llm_ledger.UNATTRIBUTED


def test_call_json_hands_the_requested_effort_to_the_gateway_call(monkeypatch):
    seen = []
    monkeypatch.setattr(pws, "_prepare_hermes", lambda config: None)
    monkeypatch.setattr(hermes_client, "chat_json", lambda profile, system, user, model_cls, **kw: (seen.append((profile, kw)), model_cls.model_construct())[1])
    call = dict(role="gov", config={"hermes_profile": "gov-writer"})
    gov._call_json("Plan.", GovOutline, ProposalWriterRequest(), reasoning_effort="high", **call)
    gov._call_json("Plan.", GovOutline, ProposalWriterRequest(), reasoning_effort=None, **call)
    gov._call_json("Plan.", GovOutline, ProposalWriterRequest(), **call)
    assert [profile for profile, _ in seen] == ["gov-writer"] * 3
    assert [kw["reasoning_effort"] for _, kw in seen] == ["high", None, None]


@pytest.fixture
def narrative_calls(monkeypatch):
    seen = []

    def fake(prompt, model, request, **kw):
        seen.append({"prompt": prompt, "model": model, "caller": llm_ledger.current().caller, **kw})
        return GovNarrative(sections=[])

    monkeypatch.setattr(gov, "_call_json", fake)
    return seen


def test_a_single_section_write_is_the_shared_prefix_then_the_section_tail(narrative_calls):
    session = object()
    gov._generate_narrative(EVIDENCE, PRICE, ProposalWriterRequest(), "technical_approach", "Stress the audit trail", session=session)
    [call] = narrative_calls
    assert call["prompt"] == shared_prefix(EVIDENCE, PRICE, None) + section_tail("technical_approach", "Stress the audit trail")
    assert "\nSection: technical_approach\nReturn only section technical_approach. Preserve the supplied scope and pricing." in call["prompt"]
    # The scripted test gateway reads the section id this way.
    assert call["prompt"].split("Return only section ", 1)[1].split(".", 1)[0].strip() == "technical_approach"
    assert (call["caller"], call["role"], call["model"], call["session"]) == ("gov.narrative", "gov", GovNarrative, session)


def test_the_full_write_is_the_shared_prefix_then_the_all_sections_sentence(narrative_calls):
    gov._generate_narrative(EVIDENCE, PRICE, ProposalWriterRequest(), session=object())
    [call] = narrative_calls
    assert call["prompt"] == shared_prefix(EVIDENCE, PRICE, None) + "\nReturn all core sections and applicable optional sections."
    assert "Return only section" not in call["prompt"] and call["caller"] == "gov.narrative"
