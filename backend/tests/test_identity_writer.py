"""The writers sign with the bound identity (Unified Settings step 6).

The writer prompts, the signature the writer appends and the strip pattern all read ``current_identity()``: a proposal of
another organization is signed with its own block, a neutral (client or partner) organization is signed with nothing and
named nowhere, and a draft's earlier block is still recognised. The adversarial worker's daemon thread sees the scope
its caller bound.
"""

import json
import threading

import app.core.db as db
import app.services.proposal_writer_service as pws
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import planning_writer_service
from app.services.adversarial import worker
from app.services.identity import ExportIdentity, current_identity, identity_scope, render_signature
from app.services.settings_store import NEUTRAL_SETTINGS, get_org_settings, write_group
from app.services.variants.hoyack import render_writing_rules
from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE, SEED_UPWORK_SIGNATURE, other_identity
from tests.settings_fixtures import ACME, CLIENT_ORG, OLIVE, make_proposal
from tests.test_exhibits_writer import FAKE_LLM, writer_draft
from tests.test_golden_hoyack import FIXED_AGENT_SETTINGS, build_fixture_prompt


def _other() -> ExportIdentity:
    return ExportIdentity(other_identity(), ACME)


def _neutral() -> ExportIdentity:
    return ExportIdentity(NEUTRAL_SETTINGS.identity, CLIENT_ORG)


def _without_stored_brandon(session, monkeypatch, prepared_by: str) -> None:
    """The stored data as another organization would hold it: its own Prepared by and no policy naming Brandon Cross.
    Both are read from the proposal's organization, not from the scope, and the golden fixture proposal is in no
    session (so its Prepared by reads the seed): this pins them, leaving the scope as the only source of a name."""
    from app.services import company_profile

    monkeypatch.setattr(company_profile, "prepared_by", lambda _source: prepared_by)
    writer = get_org_settings(session, None).writer
    policies = [policy for policy in writer.policies if "Brandon Cross" not in policy]
    write_group(session, None, "writer", writer.model_copy(update={"policies": policies}), expected_version=None, actor=OLIVE)


def test_writer_prompt_carries_the_bound_signature_and_name(monkeypatch, db_session):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_AGENT_SETTINGS)
    _without_stored_brandon(db_session, monkeypatch, "Nora West")
    with identity_scope(_other()):
        prompt = build_fixture_prompt()
        short = build_fixture_prompt(ProposalWriterRequest(short_bid=True))
    assert render_signature(other_identity().signature) in prompt and "Brandon Cross" not in prompt
    assert "first person singular as Nora West (I, me, my)" in prompt
    assert "Brandon Cross" not in short and "first person singular as Nora West" in short


def test_signature_functions_follow_the_scope():
    assert pws.executive_signature() == SEED_EXECUTIVE_SIGNATURE
    assert pws.upwork_signature() == SEED_UPWORK_SIGNATURE
    assert pws.first_person_voice_rule().startswith("Write in the first person singular as Brandon Cross: I, me, my.")
    with identity_scope(_other()):
        assert pws.executive_signature() == render_signature(other_identity().signature)
        assert pws.upwork_signature() == "-Nora West\nPrincipal, Northwind Consulting"
        assert pws.first_person_voice_rule().startswith("Write in the first person singular as Nora West: I, me, my.")
    with identity_scope(_neutral()):
        assert pws.executive_signature() == "" and pws.upwork_signature() == ""
        assert pws.first_person_voice_rule().startswith("Write in the first person singular for the applicant: I, me, my.")


def test_strip_removes_a_block_from_the_history_as_well_as_the_current_one():
    with identity_scope(_other()):
        current = f"Thanks, Pat.\n\n{render_signature(other_identity().signature)}"
        earlier = f"Thanks, Pat.\n\nWarm regards,\n\n{SEED_EXECUTIVE_SIGNATURE}"
        assert pws._strip_executive_signature(current) == "Thanks, Pat."
        assert pws._strip_executive_signature(earlier) == "Thanks, Pat."
        assert pws._has_executive_signature(current) and pws._has_executive_signature(earlier)
        assert not pws._has_executive_signature("Thanks, Pat.")


def test_ensure_signature_appends_the_current_block_once():
    block = render_signature(other_identity().signature)
    with identity_scope(_other()):
        signed = pws._ensure_executive_signature(f"Thanks, Pat.\n\n{SEED_EXECUTIVE_SIGNATURE}")
        assert signed == f"Thanks, Pat.\n\n{block}"
        assert pws._ensure_executive_signature(signed) == signed
        draft = pws._with_executive_signature(writer_draft())
    assert draft.executive_summary.endswith(block) and draft.executive_summary.count("-Nora West") == 1


def test_neutral_identity_prompt_names_no_one_and_signs_nothing(monkeypatch, db_session):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_AGENT_SETTINGS)
    _without_stored_brandon(db_session, monkeypatch, "Proposal team")
    with identity_scope(_neutral()):
        prompt = build_fixture_prompt()
        short = build_fixture_prompt(ProposalWriterRequest(short_bid=True))
        text = "Thanks, Pat. The next step is to approve this proposal."
        assert pws._ensure_executive_signature(text) == text
        assert pws._strip_executive_signature(f"{text}\n\n{SEED_EXECUTIVE_SIGNATURE}") == text
        assert pws._ensure_executive_signature(f"{text}\n\n{SEED_EXECUTIVE_SIGNATURE}") == text
        rules = render_writing_rules("Payment terms: x", pws.executive_signature())
    for rendered in (prompt, short):
        assert "Brandon Cross" not in rendered and "calendly" not in rendered and "signature block:" not in rendered
        assert "first person singular for the applicant (I, me, my)" in rendered
    assert "Leave the executive summary unsigned." in rules and "End with this exact signature block" not in rules


def test_persona_and_task_text_follow_the_scope():
    from app.models import Proposal

    proposal = Proposal(title="t")
    assert SEED_EXECUTIVE_SIGNATURE in pws.short_bid_summary_instruction(proposal)
    with identity_scope(_other()):
        assert render_signature(other_identity().signature) in pws.short_bid_summary_instruction(proposal)
        assert "Nora West" in pws._writer_backstory(private=False)
        assert "Nora West" in planning_writer_service._writer_backstory(private=False)
        assert render_signature(other_identity().signature) in planning_writer_service._signature_instruction(private=False)
    with identity_scope(_neutral()):
        assert "signature" not in pws.short_bid_summary_instruction(proposal)
        assert pws._writer_backstory(private=False).startswith("You write for the applicant in the first person singular ")
        assert "Brandon Cross" not in planning_writer_service._writer_backstory(private=False)
        assert planning_writer_service._signature_instruction(private=False) == "Leave it unsigned."
    assert pws._writer_backstory(private=False).startswith("You write as Brandon Cross in the first person singular ")
    assert planning_writer_service._writer_backstory(private=False) == (
        "You write in Brandon Cross's direct style: practical, specific, business-outcome driven, and honest about uncertainty.")


def test_review_writer_thread_sees_the_bound_identity(db_session):
    with identity_scope(_other()):
        result = worker._call_waiting(db.engine, None, call=lambda: current_identity(), timeout=5,
                                      lease_lost=threading.Event(), name="t", cancelled=lambda: False)
    assert result == (True, _other())


def test_master_revision_and_answer_pass_run_under_the_proposals_identity(db_session, monkeypatch):
    from uuid import uuid4

    from app.models.adversarial import ReviewAnswerPass, ReviewPanel, ReviewRound
    from app.services.adversarial import answers, store

    proposal = make_proposal(db_session, ACME)
    write_group(db_session, ACME, "identity", other_identity(), expected_version=None, actor=OLIVE)
    panel = ReviewPanel(proposal_id=proposal.id, base_run_id=uuid4(), config_json="{}", request_json="{}",
                        baseline_hash="x")
    round = ReviewRound(panel_id=panel.id, number=1, revision_id="r", packet_json="{}", packet_hash="x",
                        content_hash="x", draft_json="{}", expected_jobs=0)
    item = ReviewAnswerPass(panel_id=panel.id, round_id=round.id, proposal_id=proposal.id, base_run_id=uuid4(),
                            answers_json="{}")
    for row in (panel, round, item):
        db_session.add(row)
        db_session.commit()
    seen = []
    monkeypatch.setattr(worker, "_master_revision", lambda *args, **kwargs: seen.append(current_identity().settings.prepared_by))
    worker.master_revision(db.engine, panel.id, None, {}, None, None, threading.Event())
    monkeypatch.setattr(store, "acquire", lambda *args: True)
    monkeypatch.setattr(store, "release", lambda *args: None)
    monkeypatch.setattr(answers, "run_pass", lambda *args, **kwargs: seen.append(current_identity().settings.prepared_by))
    worker.process_pass(db.engine, item.id)
    assert seen == ["Nora West", "Nora West"]
    assert current_identity().settings.prepared_by == "Brandon Cross"


def test_run_proposal_writer_binds_the_proposals_identity(db_session, monkeypatch):
    from app.models import Client

    proposal = make_proposal(db_session, ACME)
    client = db_session.get(Client, proposal.client_id)
    client.contact_name, client.billing_rate = "Pat Golden", 150
    db_session.add(client)
    db_session.commit()
    write_group(db_session, ACME, "identity", other_identity(), expected_version=None, actor=OLIVE)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_AGENT_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request, role="writer", **_: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    seen = []

    def fake_writer(proposal, client, qa, pricing, request, run_id=None, *, session, **kwargs):
        seen.append(current_identity().organization_id)
        return writer_draft()

    monkeypatch.setattr(pws, "_run_writer_tasks", fake_writer)
    run = pws.run_proposal_writer(db_session, proposal.id, ProposalWriterRequest(force_llm=True, short_bid=False))
    summary = json.loads(run.output_json)["executive_summary"]
    assert seen == [ACME]
    assert summary.endswith(render_signature(other_identity().signature)) and "Brandon Cross" not in summary
    assert current_identity().organization_id is None


# Phase 11 (11-03): the vendor noun Proposer's own prompt templates use.
def test_vendor_name_follows_the_bound_identity():
    from app.services.identity import vendor_name
    from tests.identity_fixtures import identity

    assert vendor_name() == "Hoyack"
    with identity_scope(_other()):
        assert vendor_name() == "Northwind Consulting, LLC"
    assert vendor_name(ExportIdentity(identity(legal_name="", prepared_by="Nora West"), CLIENT_ORG)) == "Nora West"
    assert vendor_name(_neutral()) == "the vendor"  # a blank legal name and the neutral Prepared by
    assert vendor_name(ExportIdentity(identity(legal_name="  ", prepared_by="Proposal team"), CLIENT_ORG)) == "the vendor"


def test_vendor_text_rewrites_the_template_only_off_the_seed():
    from app.services.identity import vendor_text

    template = "Hoyack offers this. Keep Hoyack's style; the HOYACK OFFER block says what Hoyack offers."
    assert vendor_text(template) == template  # the seed: byte for byte
    assert vendor_text(template, _other()) == (
        "Northwind Consulting, LLC offers this. Keep Northwind Consulting, LLC's style; the VENDOR OFFER block says what "
        "Northwind Consulting, LLC offers.")
    assert vendor_text(template, _neutral()) == (
        "The vendor offers this. Keep the vendor's style; the VENDOR OFFER block says what the vendor offers.")
    assert vendor_text("- Hoyack can deliver.\n- Protect both Hoyack and the client.", _neutral()) == (
        "- The vendor can deliver.\n- Protect both the vendor and the client.")
    # A modifier is dropped when there is no name; a name is kept.
    assert vendor_text("a founder-led Hoyack proposal", _neutral(), attributive=True) == "a founder-led proposal"
    assert vendor_text("Hoyack Proposal Writer", _other(), attributive=True) == "Northwind Consulting, LLC Proposal Writer"
    # Word boundaries: other words are left alone.
    assert vendor_text("Hoyacks and xHoyack stay.", _neutral()) == "Hoyacks and xHoyack stay."
