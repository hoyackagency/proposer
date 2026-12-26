"""A client workspace's drafts carry neutral words of the app's own: no automation, no promise (17-13 release 1, point 4).

The internal workspace keeps its text, which tests/test_golden_hoyack.py pins word for word."""

import json
import re
from uuid import uuid4

import pytest
from docx import Document
from sqlmodel import select

from app.core import auth
from app.models import Client, Proposal, QARecord
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import document_service as docs, proposal_writer_service as pws
from app.services.identity import ExportIdentity, identity_scope
from app.services.variants.hoyack import render_writing_rules
from tests.identity_fixtures import other_identity
from tests.settings_fixtures import ACME, CLIENT_ORG, HOYACK_SETTINGS, make_proposal, seed_hoyack_settings
from tests.test_exhibits_writer import writer_draft
from tests.test_prices_hidden_writer import workspace, write, writer  # noqa: F401

OURS = re.compile(r"automat|harness|proof.of.concept|production integration|100-hour|sprint|crawling|Hoyack", re.IGNORECASE)


@pytest.fixture(autouse=True)
def sign_in_on(monkeypatch):
    monkeypatch.setattr(auth, "enabled", lambda: True)


def summary(org, text="The scope is agreed.") -> str:
    draft = writer_draft().model_copy(update={"executive_summary": text})
    proposal = Proposal(id=uuid4(), client_id=uuid4(), title="Garden", organization_id=org)
    return pws._strengthen_executive_summary(draft, Client(company_name="Acme", contact_name="Pat Lee"), proposal=proposal).executive_summary


def test_a_clients_letter_promises_nothing_and_names_no_automation():
    text = summary(CLIENT_ORG).split("\n\n-")[0]
    assert "I appreciate the chance to help with the work you described." in text
    assert ("I'm the right partner for this project because I start from how you work today, agree the scope before I begin, "
            "and check each stage with you before moving on.") in text
    assert "Once that is done, I can start the first stage of the work." in text
    assert not re.search(r"automat|\bwin\b|results|mapping|concept", text, re.IGNORECASE)


def test_the_internal_letter_is_unchanged():
    text = summary(ACME)
    for own in ("turn the workflow you described into a practical first automation win.", "build the smallest useful automation first",
                "I can begin the mapping work and move the project from concept into execution."):
        assert own in text


@pytest.mark.parametrize("options", [{}, {"hidden": True}, {"short": True}, {"short": True, "hidden": True}])
def test_the_writing_rules_of_a_client_workspace(options):
    rules, own = (render_writing_rules("Terms.", "", internal=internal, **options) for internal in (False, True))
    assert not re.search(r"automat|harness|100-hour|crawling|Hype", rules, re.IGNORECASE)
    assert "- Do not imply that work outside the stated scope is included." in rules
    if not options.get("short"):
        assert "practical, controlled and based on what they told me." in rules
        assert "  - Show the value of the approved scope, using only benefits the facts support." in rules
    if not options.get("hidden"):
        assert "shrink optional work, depth or polish, or move it to a later stage rather than removing protected scope." in rules
    assert own == render_writing_rules("Terms.", "", **options) and "100-hour/two-week sprint windows" in own


@pytest.mark.parametrize("org, neutral", [(CLIENT_ORG, True), (ACME, False)])
@pytest.mark.parametrize("rate", [100, 0])
def test_no_prompt_of_a_client_workspace_asks_for_automation(writer, workspace, org, neutral, rate):  # noqa: F811
    session, _, prompts, _ = writer
    workspace(rate)
    seed_hoyack_settings(session, org)
    proposal = make_proposal(session, org)
    write(session, proposal)
    written = dict(prompts)
    pws._run_pricing_modeler(proposal, session.get(Client, proposal.client_id), [], None, writer_draft(), ProposalWriterRequest(), session=session)
    own_words = re.compile(r"downstream automation|base setup/harness|smallest useful automation|AI Automation campaigns|sprint windows")
    assert set(prompts) >= {"estimate", "pricing", "writer"}
    asked = [*written.values(), prompts["pricing"]]
    assert any(own_words.search(text) for text in asked) is not neutral
    if neutral:
        assert any("Do not invent unsupported features or work that" in text for text in asked)


@pytest.mark.parametrize("rate", [100, 0])
def test_the_draft_made_without_the_ai(rate):
    options = {"billing_rate": rate, "commercial": HOYACK_SETTINGS.commercial}
    with identity_scope(ExportIdentity(other_identity(), CLIENT_ORG)):  # the payment terms name the firm
        neutral = pws._fallback_draft([], None, ProposalWriterRequest(), internal=False, **options)
    text = json.dumps(neutral.model_dump(mode="json"))
    assert not OURS.search(text)
    assert not re.search(r"with you|will be checked|approved (?:first-phase )?budget|fallback", text, re.IGNORECASE)  # no promise, no budget nobody gave
    [stage] = neutral.pricing_model.milestones
    assert [task.task for task in stage.tasks] == ["Confirm needs", "Agree the plan", "Do the work", "Review", "Hand over"]
    assert round(sum(task.hours for task in stage.tasks), 1) == round(stage.hours, 1)
    own = pws._fallback_draft([], None, ProposalWriterRequest(), **options)
    assert "small proof-of-concept" in json.dumps(own.model_dump(mode="json"))


def test_a_failed_write_in_a_client_workspace_gives_the_neutral_draft(writer, workspace, monkeypatch):  # noqa: F811
    session = writer[0]
    workspace(100)
    seed_hoyack_settings(session, CLIENT_ORG)
    proposal = make_proposal(session, CLIENT_ORG)
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no answer")))
    run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest())
    assert run.status == "fallback"
    draft = pws.ProposalDraft.model_validate_json(run.output_json)
    app_words = json.dumps([draft.pricing, draft.scope_limitations, draft.executive_summary.split("\n\n-")[0]])
    assert not re.search(r"automat|harness|proof.of.concept|production integration", app_words, re.IGNORECASE)


# The document of a proposal that has no draft yet

ANSWERS = {"what_is_your_pain": "Pencil Copies are typed twice.", "how_will_this_solve": "A researcher assistant fills the Pencil Copy.",
           "why_should_you_do_this": "Finishing Touches protects the creative design process."}


def no_draft_text(session, org, answers) -> str:
    """The Markdown and the Word document, which must say the same."""
    seed_hoyack_settings(session, org)
    proposal = make_proposal(session, org)
    session.add_all(QARecord(proposal_id=proposal.id, section="s", question_key=key, question="q", answer=answer) for key, answer in answers.items())
    session.commit()
    client = session.get(Client, proposal.client_id)
    client.contact_name = "Pat Lee"
    records = [*session.exec(select(QARecord).where(QARecord.proposal_id == proposal.id))]
    document = Document()
    docs._add_deterministic_executive_summary(document, client, records, proposal)
    letter = docs._deterministic_executive_summary_markdown(client, records, proposal)
    word = "\n\n".join(paragraph.text.strip() for paragraph in document.paragraphs)
    assert [line for line in word.splitlines() if line] == [line for line in letter.splitlines() if line]
    return "\n".join([letter, docs._default_scope_intro(proposal), *docs._default_scope_items(proposal)])


@pytest.mark.parametrize("answers", [{}, ANSWERS])
def test_a_client_workspaces_document_without_a_draft_has_neutral_words(db_session, answers):
    text = no_draft_text(db_session, CLIENT_ORG, answers)
    assert not re.search(r"automat|harness|QuickBooks|catalog|smallest useful|Phase 1|workflow|integration|guarantee", text, re.IGNORECASE)
    assert "Pat,\n\nThank you for the opportunity to provide this proposal." in text
    assert "This proposal covers the work described here, within these limits:" in text
    for answer in answers.values():
        assert answer in text  # the client's own words, never a text written for another client


def test_the_internal_document_without_a_draft_is_unchanged(db_session):
    text = no_draft_text(db_session, ACME, ANSWERS)
    assert "the Pencil Copies process depends on manual catalog research" in text and "an agentic AI harness" in text
    assert "we can evaluate additional automation, integration, reporting, or product work as separate approved scope." in text
    assert docs.SCOPE_INTRO in text and "Defer downstream automation" in text


@pytest.mark.parametrize("org, intro", [(CLIENT_ORG, "This proposal covers the work described here, within these limits:"),
                                        (ACME, "Phase 1 covers the smallest useful version of the work:")])
def test_the_scope_section_of_an_export_opens_with_the_workspaces_words(db_session, tmp_path, org, intro):
    seed_hoyack_settings(db_session, org)
    proposal = make_proposal(db_session, org)
    markdown = docs._render_markdown(proposal, db_session.get(Client, proposal.client_id), [], None, None, tmp_path)
    assert intro in markdown and ("Defer downstream automation" in markdown) is (org == ACME)


def test_a_budget_sizes_nothing_in_a_draft_written_without_the_ai():
    """17-54: the client's budget steers no hours, no price and no scope, also when the AI is away."""
    draft = pws._fallback_draft([], None, ProposalWriterRequest(target_budget=9000), internal=False, billing_rate=100, commercial=HOYACK_SETTINGS.commercial)
    assert draft.scope_limitations[0] == "Keep the first stage to the work agreed in this proposal."
    assert "9,000" not in draft.model_dump_json()
