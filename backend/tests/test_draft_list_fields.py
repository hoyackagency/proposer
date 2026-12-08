"""A model that answers a list field with one string still gives a draft (staging UAT 2026-12-08:
gemma4 wrote adversarial_estimate_notes as a paragraph and both writes failed validation)."""

from app.schemas.proposal_writer import ProposalDraft


def draft(**fields) -> ProposalDraft:
    values = {
        "overview_objectives": "o",
        "issues_you_face": "i",
        "solutions_that_define_success": "s",
        "scope_limitations": ["none"],
        "pricing": "p",
        "executive_summary": "e",
        "adversarial_estimate_notes": ["n"],
    }
    values.update(fields)
    return ProposalDraft.model_validate(values)


def test_a_paragraph_becomes_one_note():
    notes = draft(adversarial_estimate_notes="The timeline is tight given the security requirements.")
    assert notes.adversarial_estimate_notes == ["The timeline is tight given the security requirements."]


def test_a_bulleted_string_becomes_one_item_per_line():
    limits = draft(scope_limitations="- No data migration\n* No mobile app\n\n3. No training")
    assert limits.scope_limitations == ["No data migration", "No mobile app", "No training"]


def test_research_plan_and_empty_strings():
    assert draft(research_plan="Check Clio API limits").research_plan == ["Check Clio API limits"]
    assert draft(adversarial_estimate_notes="  ").adversarial_estimate_notes == []


def test_lists_pass_through_and_items_are_strings():
    assert draft(scope_limitations=["a", 2]).scope_limitations == ["a", "2"]
