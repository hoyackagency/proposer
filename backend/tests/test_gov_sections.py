"""Gov section definitions and the outline slot on the draft (Phase A: outline, budgets, model-written ids)."""
import json

import pytest
from pydantic import ValidationError

from app.schemas.gov import (
    GovNarrative, GovOutline, GovProposalDraft, OutlineDeliverable, OutlineMilestone, OutlineRole, OutlineWorkPackage,
)
from app.services.document_profiles import (
    GOV_BY_ID, GOV_MODEL_SECTION_IDS, GOV_SECTIONS, TABLE_CELL_BUDGET_CHARS, parse_draft,
)
from tests.test_gov import acme_narrative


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
