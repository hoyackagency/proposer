"""A client workspace's drafts carry neutral words of the app's own: no automation, no promise (17-13 release 1, point 4).

The internal workspace keeps its text, which tests/test_golden_hoyack.py pins word for word."""

import json
import re
from uuid import uuid4

import pytest

from app.core import auth
from app.models import Client, Proposal
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import proposal_writer_service as pws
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
    assert not OURS.search(json.dumps(neutral.model_dump(mode="json")))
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
