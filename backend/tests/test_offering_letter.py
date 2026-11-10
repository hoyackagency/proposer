"""A proposal's offering supplies the short-letter structure and its past-work facts when the request has none."""

import json

import pytest
from sqlmodel import Session

from app.models import Campaign, Client, Proposal
from app.schemas.company_profile import CompanyProfile, ExperienceEntry
from app.schemas.proposal_writer import LetterStructure, ProposalWriterInputRequest, ProposalWriterRequest
from app.services import company_profile, experience, write_jobs
from app.services.offering_letter import offering_letter_structure

STRUCTURE = {
    "version": 1,
    "can_do_mode": "direct",
    "moves": [{"id": "can_do", "instruction": "Open with a confident can-do."},
              {"id": "past_work", "instruction": "One sourced past-work sentence."}],
    "capability_fallback": {"claim": "We build this kind of system.", "source": "profile"},
}


def entry(id, offerings=(), active=True, name=None, may=False):
    return ExperienceEntry(id=id, title=f"Title {id}", client_type=f"Type {id}", client_name=name, may_name_client=may,
                           summary=f"Summary {id}.", offerings=list(offerings), active=active)


@pytest.fixture
def world(db_session):
    session = db_session
    owner = Client(company_name="Co")
    session.add(owner)
    campaign = Campaign(name="Greenfield", kind="offering", offering_key="greenfield",
                        structure_json=json.dumps(STRUCTURE))
    session.add(campaign)
    session.commit()
    proposal = Proposal(client_id=owner.id, title="T", offering_id=campaign.id)
    session.add(proposal)
    session.commit()
    return session, proposal, campaign


def set_profile(session, entries):
    company_profile.save_profile(session, CompanyProfile(past_performance=entries))


def test_offering_structure_used_when_request_has_none(world):
    session, proposal, _ = world
    set_profile(session, [entry("a", ["greenfield"])])
    structure = offering_letter_structure(session, proposal)
    assert isinstance(structure, LetterStructure)
    assert [m.id for m in structure.moves] == ["can_do", "past_work"]
    assert structure.capability_fallback.claim == "We build this kind of system."
    assert structure.sourced_experience[0].name == "Title a"
    assert structure.sourced_experience[0].detail == "Type a"


def test_request_structure_wins_over_offering(world):
    session, proposal, _ = world
    own = LetterStructure.model_validate({**STRUCTURE, "moves": [{"id": "close", "instruction": "x"}]})
    payload = ProposalWriterInputRequest(input_text="notes", short_upwork_summary=True, letter_structure=own)
    request, _def = write_jobs.prepare(session, proposal.id, "write_from_input", payload)
    assert [m.id for m in request.letter_structure.moves] == ["close"]


def test_prepare_fills_structure_from_offering_when_short_summary(world):
    session, proposal, _ = world
    set_profile(session, [entry("a", ["greenfield"])])
    request, _def = write_jobs.prepare(session, proposal.id, "write_from_input",
                                       ProposalWriterInputRequest(input_text="notes", short_upwork_summary=True))
    assert request.letter_structure is not None
    request, _def = write_jobs.prepare(session, proposal.id, "write_from_input",
                                       ProposalWriterInputRequest(input_text="notes"))
    assert request.letter_structure is None


def test_sourced_experience_only_matching_active_entries_max_five(world):
    session, proposal, _ = world
    entries = [entry(f"m{i}", ["greenfield"]) for i in range(7)]
    entries += [entry("other", ["audit"]), entry("off", ["greenfield"], active=False)]
    set_profile(session, entries)
    names = [s.name for s in offering_letter_structure(session, proposal).sourced_experience]
    assert names == [f"Title m{i}" for i in range(5)]


def test_client_name_never_leaks_without_permission(world):
    session, proposal, _ = world
    set_profile(session, [entry("a", ["greenfield"], name="Secret Corp", may=False),
                          entry("b", ["greenfield"], name="Open Corp", may=True)])
    structure = offering_letter_structure(session, proposal)
    assert "Secret Corp" not in structure.model_dump_json()


def test_no_offering_returns_none_and_prepare_unchanged(world):
    session, proposal, campaign = world
    proposal.offering_id = None
    session.add(proposal)
    session.commit()
    assert offering_letter_structure(session, proposal) is None
    request, _def = write_jobs.prepare(session, proposal.id, "write_from_input",
                                       ProposalWriterInputRequest(input_text="n", short_upwork_summary=True))
    assert request.letter_structure is None
    campaign.structure_json = "{}"
    proposal.offering_id = campaign.id
    session.add_all([proposal, campaign])
    session.commit()
    assert offering_letter_structure(session, proposal) is None


def test_prompt_block_lists_offering_entries_first():
    profile = CompanyProfile(past_performance=[entry("plain"), entry("tagged", ["greenfield"])])
    block = experience.prompt_block(profile, None, "greenfield")
    line = next(l for l in block.splitlines() if l.startswith("- tagged:"))
    assert block.index("- tagged:") < block.index("- plain:")
    assert "(offering match)" in line
    assert "(offering match)" not in experience.prompt_block(profile, None)


def test_run_input_records_offering_key(world):
    from app.services import proposal_writer_service as pws

    session, proposal, _ = world
    payload = pws._writer_run_input_payload(ProposalWriterRequest(), proposal, None, None, "completed",
                                            offering_key="greenfield")
    assert payload["offering_key"] == "greenfield"
    assert pws._writer_run_input_payload(ProposalWriterRequest(), proposal, None, None, "completed")["offering_key"] is None
