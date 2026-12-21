"""Vendor-neutral prompts (Phase 11, plan 11-03).

Every prompt Proposer authors names the vendor through ``identity.vendor_text``: under the seed (Hoyack) identity the
text is byte for byte what it was before (the golden file below was captured from the code before the change), and
under a client or partner organization's identity no template says "Hoyack"; the workspace's own name (legal name,
else Prepared by unless it is the neutral seed, else "the vendor") takes its place.

The golden file is only recorded with VENDOR_GOLDEN_RECORD=1. If a seed case fails, the seed prompt drifted: restore the
text, do not re-record.
"""

import json
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlmodel import Session

import app.core.db as db
import app.services.proposal_writer_service as pws
from app.models import Client, Proposal, QARecord
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import llm_tasks, planning_writer_service
from app.services.adversarial import packet, revision
from app.services.identity import ExportIdentity, identity_scope
from app.services.settings_store import NEUTRAL_SETTINGS
from app.services.variants.hoyack import render_writing_rules
from tests.identity_fixtures import identity, other_identity
from tests.settings_fixtures import ACME, CLIENT_ORG

GOLDEN = Path(__file__).parent / "golden" / "vendor_neutral_prompts.json"
RECORD = os.environ.get("VENDOR_GOLDEN_RECORD") == "1"

FIXED_SETTINGS = {"hermes_profile": "proposal-writer", "default_weekly_hours": 15}
FAKE_LLM = {"provider": "hermes", "hermes_profile": "test-profile", "model_name": "test-profile",
            "model_string": "openai/hermes-agent", "base_url": "http://gateway.test:8643/p/test-profile/v1",
            "api_key": "test-hermes-key", "timeout": 900.0, "model_used": "hermes/test-profile"}
FIXED_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)
CONTEXT = "<<PROPOSAL CONTEXT>>"
ENGINE_FACTS = "<<ENGINE FACTS>>"


# The identities a prompt is built under.
def _seed():
    return None  # unbound: the seed identity


def _client():
    return ExportIdentity(other_identity(), ACME)  # legal name "Northwind Consulting, LLC"


def _prepared_by_only():
    return ExportIdentity(identity(legal_name="", prepared_by="Nora West", signature=None, signature_history=[]),
                          CLIENT_ORG)


def _neutral():
    return ExportIdentity(NEUTRAL_SETTINGS.identity, CLIENT_ORG)  # no legal name, Prepared by "Proposal team"


CLIENT_IDENTITIES = {"client": (_client, "Northwind Consulting, LLC"), "prepared_by": (_prepared_by_only, "Nora West"),
                     "neutral": (_neutral, "the vendor")}


class _Stop(Exception):
    pass


def _record_tasks(monkeypatch) -> list:
    """Every TaskSpec built, as (system message, user description); the first model call stops the run."""
    seen = []
    real = llm_tasks.TaskSpec

    def spec(*args, **kwargs):
        task = real(*args, **kwargs)
        seen.append(f"[{task.name}]\nSYSTEM: {llm_tasks.system_message(task.persona)}\nUSER: {task.description}")
        return task

    def stop(*_args, **_kwargs):
        raise _Stop

    monkeypatch.setattr(llm_tasks, "TaskSpec", spec)
    monkeypatch.setattr(llm_tasks, "run_sequence", stop)
    return seen


def _fixture():
    client = Client(id=UUID("00000000-0000-0000-0000-0000000000c1"), company_name="Golden Co", contact_name="Pat Golden",
                    billing_rate=125, created_at=FIXED_TIME, updated_at=FIXED_TIME)
    proposal = Proposal(id=UUID("00000000-0000-0000-0000-0000000000d1"), client_id=client.id, title="Golden Proposal",
                        created_at=FIXED_TIME, updated_at=FIXED_TIME)
    qa = [QARecord(id=UUID("00000000-0000-0000-0000-0000000000e1"), proposal_id=proposal.id, section="overview",
                   question_key="what_need_to_accomplish", question="What do they need to accomplish?",
                   answer="Automate manual intake and reporting.")]
    return client, proposal, qa


@pytest.fixture
def pinned(monkeypatch):
    """The writer's settings, model config and context pinned: only Proposer's template text varies."""
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda _request, role="writer", **_: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    monkeypatch.setattr(pws, "_proposal_context", lambda *args, **kwargs: CONTEXT)
    return monkeypatch


def _writer_tasks(monkeypatch, request: ProposalWriterRequest, engine_facts: str | None = None) -> str:
    seen = _record_tasks(monkeypatch)
    client, proposal, qa = _fixture()
    with Session(db.engine) as session:
        with pytest.raises(_Stop):
            pws._run_writer_tasks(proposal, client, qa, None, request, engine_facts=engine_facts, session=session,
                                  today=date(2026, 1, 1))
    return "\n\n".join(seen)


def _pricing_modeler(monkeypatch) -> str:
    from app.schemas.proposal_writer import ProposalDraft

    seen = _record_tasks(monkeypatch)
    client, proposal, qa = _fixture()
    current = ProposalDraft(overview_objectives="O", issues_you_face="I", solutions_that_define_success="S",
                            scope_limitations=[], pricing="P", executive_summary="E", adversarial_estimate_notes=[],
                            research_plan=[])
    with Session(db.engine) as session:
        with pytest.raises(_Stop):
            pws._run_pricing_modeler(proposal, client, qa, None, current, ProposalWriterRequest(), session=session,
                                     today=date(2026, 1, 1))
    return "\n\n".join(seen)


def _planning_writer(monkeypatch, short_bid: bool = False) -> str:
    seen = _record_tasks(monkeypatch)
    monkeypatch.setattr(pws, "_prepared_profiles", lambda _request, roles, session: {role: "test-profile" for role in roles})
    with Session(db.engine) as session:
        with pytest.raises(_Stop):
            planning_writer_service._write_narrative_with_llm(CONTEXT, ProposalWriterRequest(short_bid=short_bid),
                                                              session=session)
    return "\n\n".join(seen) + "\n\n" + planning_writer_service._signature_instruction(private=False)


def _fake_view():
    row = {"resources": 2, "pace": "20", "weeks": 6, "end_date": "2027-03-01", "fee": 24000, "unit": 100,
           "billed_hours": 240, "milestone_amounts": {"M1": 24000}, "invoices": []}
    milestone = {"id": "M1", "label": "Build", "hours": 240, "titles": ["Intake"]}
    return SimpleNamespace(row=row, milestones=[milestone], target=None, target_date=None,
                           hours={"P50": 200, "P70": 240, "P80": 260}, priced_percentile=70, phase3=False,
                           milestone_dates=[], alternatives=[], uses_premium=False, start_date="2027-01-18")


AUDIT_RAW = {
    "overview_objectives": "I will map the intake workflow. The first phase covers intake only.",
    "issues_you_face": "Orders are typed twice.",
    "scope_limitations": ["Hosting is excluded."],
    "pricing": "The price is in the table.",
    "pricing_model": {"deferred_items": ["Mobile app"]},
}
AUDIT_CANDIDATE = dict(AUDIT_RAW, overview_objectives="I will map the intake workflow. I will also add reporting.")


def _audit(owner_answers=()) -> str:
    items = [{"id": "S1", "section": "overview_objectives", "sentence": "I will also add reporting."}]
    removals = [{"id": "R1", "section": "overview_objectives", "sentence": "The first phase covers intake only."}]
    return revision.audit_prompt(AUDIT_RAW, AUDIT_CANDIDATE, items, offer="Deliverables: intake automation.",
                                 client_asks="The client asked for reporting.", removals=removals,
                                 owner_answers=owner_answers)


def _transcript() -> str:
    from app.services import transcript_service

    return json.dumps(transcript_service.finishing_touches_answers(), indent=1, sort_keys=True)


# Every builder of a Proposer-authored prompt (or prompt part), by name. Each takes the monkeypatch fixture.
BUILDERS = {
    "writer_standard": lambda mp: _writer_tasks(mp, ProposalWriterRequest(include_exhibits=True)),
    "writer_short_bid": lambda mp: _writer_tasks(mp, ProposalWriterRequest(short_bid=True)),
    "writer_engine": lambda mp: _writer_tasks(mp, ProposalWriterRequest(), engine_facts=ENGINE_FACTS),
    "pricing_modeler": _pricing_modeler,
    "first_person_voice_rule": lambda mp: pws.first_person_voice_rule(),
    "writing_rules": lambda mp: render_writing_rules("Payment terms: <<TERMS>>", "<<SIGNATURE>>"),
    "writing_rules_short": lambda mp: render_writing_rules("Payment terms: <<TERMS>>", "", short=True),
    "engine_facts_block": lambda mp: __import__("app.services.engine_pricing_render", fromlist=["x"]).facts_block(
        _fake_view(), "Invoices follow each milestone."),
    "master_revision": lambda mp: revision._head(revision.WriterContext("<<WRITER CONTEXT>>"), AUDIT_RAW,
                                                 ["overview_objectives", "scope_limitations"]),
    "owner_answers_revision": lambda mp: revision._head(
        revision.WriterContext("<<WRITER CONTEXT>>"), AUDIT_RAW, ["overview_objectives"],
        instructions=revision.ANSWERS_INSTRUCTIONS, label=revision.ANSWERS_LABEL),
    "commitment_audit": lambda mp: _audit(),
    "commitment_audit_owner_answers": lambda mp: _audit(owner_answers=[("overview_objectives", "Reporting is in.")]),
    "planning_writer": _planning_writer,
    "planning_writer_short": lambda mp: _planning_writer(mp, short_bid=True),
    "reviewer_packet_engine_offer": lambda mp: json.dumps(packet.engine_offer_evidence(_fake_view()), indent=1),
    "transcript_canned_answers": lambda mp: _transcript(),
}


def _build(name: str, monkeypatch, scope) -> str:
    if scope is None:
        return BUILDERS[name](monkeypatch)
    with identity_scope(scope):
        return BUILDERS[name](monkeypatch)


@pytest.mark.parametrize("name", sorted(BUILDERS))
def test_seed_prompt_is_byte_for_byte_unchanged(name, pinned):
    actual = _build(name, pinned, _seed())
    if RECORD:
        stored = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
        stored[name] = actual
        GOLDEN.write_text(json.dumps(stored, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    expected = json.loads(GOLDEN.read_text())[name]
    assert actual == expected
    # Guards against a golden captured from a gutted builder: the seed text still names its vendor somewhere.
    if name not in {"writer_short_bid", "writer_engine", "pricing_modeler", "planning_writer_short"}:
        assert "Hoyack" in actual or "HOYACK" in actual or name in {"writing_rules_short"}


@pytest.mark.parametrize("which", sorted(CLIENT_IDENTITIES))
@pytest.mark.parametrize("name", sorted(BUILDERS))
def test_client_prompt_never_names_hoyack(name, which, pinned):
    make, _noun = CLIENT_IDENTITIES[which]
    actual = _build(name, pinned, make())
    assert "Hoyack" not in actual and "HOYACK" not in actual and "hoyack" not in actual.lower()


@pytest.mark.parametrize("which", sorted(CLIENT_IDENTITIES))
def test_client_prompt_names_its_own_vendor_where_the_template_named_one(which, pinned):
    make, noun = CLIENT_IDENTITIES[which]
    with identity_scope(make()):
        rules = render_writing_rules("Payment terms: <<TERMS>>", "")
        instructions = revision._head(revision.WriterContext("C"), AUDIT_RAW, ["overview_objectives"])
        audit = _audit()
        writer = _writer_tasks(pinned, ProposalWriterRequest(include_exhibits=True))
        voice = pws.first_person_voice_rule()
    possessive = f"{noun}'s"
    assert f"Preserve {possessive} founder-led, practical style." in rules
    assert f"the boundary of what {noun} offers" in instructions
    assert f"Only the VENDOR OFFER block says what {noun} offers" in " ".join(audit.split())
    assert re.search(r"<<<BEGIN DATA-[0-9a-f]+ VENDOR OFFER>>>", audit)
    assert f"protect both {noun} and the client" in writer
    capital = noun[0].upper() + noun[1:]
    assert f"{capital} appears only in the signature block" in voice


def test_client_content_is_never_rewritten(pinned):
    """Only the template changes: the context, engine facts and signature pass through as given."""
    pinned.setattr(pws, "_proposal_context", lambda *args, **kwargs: "Discovery: the depot on Hoyack Street.")
    with identity_scope(_client()):
        writer = _writer_tasks(pinned, ProposalWriterRequest(), engine_facts=ENGINE_FACTS)
        rules = render_writing_rules("Payment terms: the Hoyack Street office invoices.", "-Hoyack Signer")
        revised = revision._head(revision.WriterContext("Context: Hoyack Street."), AUDIT_RAW, ["overview_objectives"])
    assert writer.count("Discovery: the depot on Hoyack Street.") == 3  # the estimate, pricing and writer tasks
    assert "Context: Hoyack Street." in revised
    assert "Payment terms: the Hoyack Street office invoices." in rules and "-Hoyack Signer" in rules


# Test 3: code that finds a label or an actor in a prompt or in model output accepts the seed form and the vendor form.
def test_the_offer_block_is_found_under_either_name():
    seed_prompt = _audit()
    with identity_scope(_client()):
        client_prompt = _audit()
    assert "<<<BEGIN" in seed_prompt and " HOYACK OFFER>>>" in seed_prompt and " VENDOR OFFER>>>" not in seed_prompt
    assert " VENDOR OFFER>>>" in client_prompt
    for prompt in (seed_prompt, client_prompt):
        body = revision.offer_block(prompt)
        assert body is not None and body.startswith("OFFER (from the writer context):\nDeliverables: intake automation.")
    assert revision.offer_block("no blocks here") is None


def test_layout_claims_read_the_workspace_vendor_as_an_actor():
    from app.services.layout import kit

    assert kit._claim_actor("Hoyack will host the pilot.")[1] == "Hoyack"
    assert kit._claim_actor("Northwind Consulting, LLC will host the pilot.") is None  # not the seed's vendor
    with identity_scope(_client()):
        assert kit._claim_actor("Northwind Consulting, LLC will host the pilot.")[1] == "Northwind Consulting, LLC"
        assert kit._claim_actor("Hoyack will host the pilot.")[1] == "Hoyack"  # the seed form still reads
    with identity_scope(_neutral()):
        assert kit._claim_actor("We will host the pilot.")[1] == "We"


def test_the_partner_claim_check_accepts_the_workspace_vendor():
    from app.schemas.proposal_writer import ProposalDraft

    draft = ProposalDraft(overview_objectives="O", issues_you_face="I", solutions_that_define_success="S",
                          scope_limitations=[], pricing="P", adversarial_estimate_notes=[], research_plan=[],
                          executive_summary="Pat, thank you. Northwind Consulting, LLC is ready. Approve this proposal.")
    client = Client(company_name="Golden Co", contact_name="Pat Golden")
    with identity_scope(_client()):
        named = pws._strengthen_executive_summary(draft, client).executive_summary
    plain = pws._strengthen_executive_summary(draft, client).executive_summary
    assert "I'm the right partner for this project" not in named  # the vendor's own "<name> is" counts
    assert "I'm the right partner for this project" in plain  # under the seed only "Hoyack is" counts, as before
