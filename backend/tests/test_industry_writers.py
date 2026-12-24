"""The note about the kind of work reaches every text that is written, and no estimate, size or price. The answers about the
kind of work are never read as terms agreed with the client."""
# ruff: noqa: F401,F811

import json
from types import SimpleNamespace

import pytest

from app.models import Client, QARecord
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import gov_writer_service as gov
from app.services import llm_tasks
from app.services import planning_writer_service as planning
from app.services import proposal_writer_service as pws
from app.services.adversarial import revision
from app.services.document_profiles import GOV_RULES
from app.services.industries.content import INDUSTRIES
from app.services.industries.notes import writer_note
from app.services.proposal_definition import compose_definition
from tests.settings_fixtures import ACME, CLIENT_ORG
from tests.test_exhibits_writer import cost_model, writer_draft
from tests.test_gov import acme_narrative
from tests.test_gov_sections import EVIDENCE, OUTLINE, PRICE
from tests.test_industries import proposal_on, sign_in_on
from tests.test_planning_writer import narrative, saas_scope

RATE = dict(billing_rate_override=150)


@pytest.fixture
def writers(monkeypatch, sign_in_on):
    """No gateway: the prompts of every step are kept by the name of the step."""
    sent = {}

    def sequence(profile, tasks, *, timeout, prior=None):
        sent.update({task.name: task.description for task in tasks})
        return {task.name: (cost_model() if task.name == "pricing" else writer_draft()).model_dump_json() for task in tasks}

    def size(context, request, kind, **_):
        sent["size"] = context
        return saas_scope(engagement_kind=kind)

    def story(context, request, **_):
        sent["story"] = context
        return narrative()

    def call(prompt, model, request, **_):
        section = prompt.rsplit("\nSection: ", 1)[-1].split("\n", 1)[0] if model is gov.GovNarrative else None
        sent[section or "outline"] = prompt
        return acme_narrative(section_id=section) if section else OUTLINE

    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *_a, **_k: {
        "provider": "hermes", "hermes_profile": "test", "model_name": "test", "model_string": "test", "base_url": "http://gateway.test",
        "api_key": "test", "timeout": 9.0, "model_used": "hermes/test"})
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    monkeypatch.setattr(llm_tasks, "run_sequence", sequence)
    monkeypatch.setattr(planning, "_size_scope_with_llm", size)
    monkeypatch.setattr(planning, "_write_narrative_with_llm", story)
    monkeypatch.setattr(gov, "_call_json", call)
    return sent


def answer(session, proposal, key, text, question="?"):
    session.add(QARecord(proposal_id=proposal.id, section="kind_of_work", question_key=key, question=question, answer=text))
    session.commit()


def write_all(session, proposal, sent):
    """Every prompt of an ordinary, a planning and a formal write."""
    client = session.get(Client, proposal.client_id)
    pws._run_writer_tasks(proposal, client, [], None, ProposalWriterRequest(**RATE), session=session)
    pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", **RATE))
    request = ProposalWriterRequest(**RATE)
    gov._generate_narrative(EVIDENCE, PRICE, request, session=session, note=gov.trade_note(session, proposal, request))
    return dict(sent)


def test_the_note_is_in_every_text_that_is_written_and_in_no_estimate_size_or_price(db_session, writers):
    proposal = proposal_on(db_session, "mssp")
    prompts = write_all(db_session, proposal, writers)
    note = INDUSTRIES["mssp"].note
    without = {"estimate", "pricing", "size"}
    assert without | {"writer", "story", "outline"} < set(prompts)
    assert {name for name, prompt in prompts.items() if note not in prompt} == without
    assert all(prompt.count(note) == 1 for name, prompt in prompts.items() if name not in without)
    assert prompts["outline"].startswith(f"{GOV_RULES}\nKind of work: ")
    # A planning proposal has a fixed price. The ordinary one here is charged by the hour.
    covers = "Name the quantity the price covers"
    assert covers in prompts["story"] and covers not in prompts["writer"]


@pytest.mark.parametrize("template, organization", [("general", CLIENT_ORG), ("mssp", ACME)])
def test_a_proposal_without_a_kind_of_work_is_written_as_before(db_session, writers, template, organization):
    prompts = write_all(db_session, proposal_on(db_session, template, organization), writers)
    assert not [name for name, prompt in prompts.items() if "Kind of work: " in prompt or "Numbers not known yet" in prompt]
    assert prompts["outline"] == gov.outline_prompt(EVIDENCE, PRICE)


@pytest.mark.parametrize("raw", [{"template_key": "gov", "sections": []}, {"template_key": "default"}])
def test_the_revision_after_a_review_reads_the_note_too(db_session, writers, raw):
    origin = SimpleNamespace(input_json=json.dumps({"evidence": EVIDENCE}))

    def context(proposal):
        return revision.writer_context(db_session, proposal, db_session.get(Client, proposal.client_id), [], None,
                                       ProposalWriterRequest(pricing_method="fixed_price", **RATE), raw, origin).text

    proposal = proposal_on(db_session, "mssp")
    note = writer_note(db_session, proposal, fixed_price=True)
    assert "Name the quantity the price covers" in note and context(proposal).count(note) == 1
    assert "Kind of work: " not in context(proposal_on(db_session, "general"))


AGREED = "We agreed on a monthly cap of 80 hours, month to month."


def test_an_answer_about_the_work_is_no_term_also_not_from_a_saved_brief(db_session, sign_in_on):
    proposal = proposal_on(db_session, "msp")
    answer(db_session, proposal, "driver.coverage_hours", AGREED, "Hours?")
    answer(db_session, proposal, "goal", "Payment is due in 30 days", "Goal?")
    rows = [row for row in db_session.exec(pws.select(QARecord).where(QARecord.proposal_id == proposal.id))]
    assert pws.discovery_text(proposal, rows) == "Payment is due in 30 days"
    brief = compose_definition(db_session, proposal.id).text
    assert AGREED in brief
    saved = QARecord(proposal_id=proposal.id, section="notes", question_key="meeting_notes", question="Notes", answer=brief)
    found = pws.discovery_text(proposal, [saved])
    assert "due in 30 days" in found and AGREED not in found
    # What the client really agreed to is still read, whatever the question was.
    answer(db_session, proposal, "solution_costs", AGREED)
    rows = [row for row in db_session.exec(pws.select(QARecord).where(QARecord.proposal_id == proposal.id))]
    assert AGREED in pws.discovery_text(proposal, rows)


def test_a_write_without_a_brief_reads_only_what_is_asked_now(db_session, writers):
    proposal = proposal_on(db_session, "mssp")
    answer(db_session, proposal, "driver.endpoints", "140 devices")
    answer(db_session, proposal, "driver.tickets", "60 a month")  # a question of managed IT, from before the change
    pws.run_proposal_writer(db_session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", **RATE))
    assert writers["story"].count("140 devices") == 1 and "60 a month" not in writers["story"]
