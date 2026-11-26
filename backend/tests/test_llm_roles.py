"""WS18: every Proposer model step is answered by its role's specialist profile (app.services.llm_roles).

The writer-family steps run through the real call sites against an in-process gateway (tests.test_ledger_attribution),
so the profile asserted is the one each ledger row records. The review passes are called directly."""

import json
import sys
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from app.core import db
from app.models import Campaign
from app.schemas.proposal_writer import ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services import engine_pricing, hermes_client, llm_ledger, llm_roles
from app.services import proposal_writer_service as pws
from tests.test_hermes_harness import REPO
from tests.test_ledger_attribution import gateway, gov_proposal, gov_reply, ledger, seed, standard_reply  # noqa: F401

sys.path.insert(0, str(REPO))
from hermes import harness  # noqa: E402

ROLES = llm_roles.ROLES
DRAFT = [ROLES["estimator"], ROLES["pricing"], ROLES["writer"]]  # estimate, pricing, write (Ruling U)


@pytest.fixture
def no_agent_config(monkeypatch):
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {})
    return monkeypatch


# --- the role map ---------------------------------------------------------------------------------------------

def test_roles_come_from_the_yaml_and_the_pinned_copy_matches_it():
    declared = harness.role_profiles(harness.load())
    assert ROLES == declared
    assert llm_roles.FALLBACK_ROLES == declared


def test_a_runtime_without_the_yaml_uses_the_pinned_copy(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(llm_roles, "HERMES_DIRS", (tmp_path / "absent",))
    assert llm_roles._load() == (llm_roles.FALLBACK_ROLES, llm_roles.FALLBACK_NON_WRITER_PROFILES)
    assert "using the pinned role map" in caplog.text


def test_the_pinned_non_writer_profiles_match_the_yaml():
    """Ruling W: the art and reviewer profiles, from the yaml's kinds or the pinned copy, give the same allowlist."""
    declared = harness.load()
    assert llm_roles.NON_WRITER_PROFILES == llm_roles.FALLBACK_NON_WRITER_PROFILES == frozenset(
        name for name, profile in declared.profiles.items() if profile.kind in {"art", "reviewer"})
    family = llm_roles.writer_family_profiles()
    assert family == frozenset(ROLES.values()) - {ROLES["art"], ROLES["judge"]}
    assert all(declared.profiles[name].kind == "specialist" for name in family)


def test_every_caller_but_the_reviewers_has_roles():
    assert set(llm_roles.CALLER_ROLES) == set(llm_ledger.CALLERS) - {"review.attempt"}
    assert {role for roles in llm_roles.CALLER_ROLES.values() for role in roles} == set(ROLES)
    assert "gov.outline" in llm_ledger.CALLERS and llm_roles.CALLER_ROLES["gov.outline"] == ("gov",)


def test_every_caller_has_a_role():
    """Each ledger caller is answered by a role; review.attempt is the one exemption (the reviewers answer it)."""
    assert set(llm_ledger.CALLERS) - set(llm_roles.CALLER_ROLES) == {"review.attempt"}


def test_role_and_caller_registered():
    """Task 10: the layout role, its pinned profile and the one ledger caller the kit call uses."""
    assert ROLES["layout"] == "layout-editor" == llm_roles.FALLBACK_ROLES["layout"]
    assert "layout.kit" in llm_ledger.CALLERS and llm_roles.CALLER_ROLES["layout.kit"] == ("layout",)
    assert "layout-editor" in llm_roles.writer_family_profiles()
    assert harness.load().profiles["layout-editor"].kind == "specialist"


def test_an_unknown_role_is_refused(no_agent_config, db_session):
    with pytest.raises(ValueError, match="unknown model role 'drafter'"):
        llm_roles.profile_for("drafter", session=db_session)


def test_the_visuals_default_profile_is_the_art_role():
    from app.services.visuals.config import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["hermes_profile"] == ROLES["art"]


# --- every caller lands on its role's profile -----------------------------------------------------------------

def _rows(before=frozenset()):
    return [(r.caller, r.profile) for r in ledger() if r.id not in before]


def _write(session, request=None):
    proposal = seed(session)
    run = pws.run_proposal_writer(session, proposal.id, request or ProposalWriterRequest(force_llm=True))
    assert run.status in {"completed", "needs_review"}, run.error_message
    return proposal, run


def test_every_caller_routes_to_its_role_profile(gateway, no_agent_config, monkeypatch, db_session):
    from tests.test_hermes_provider import NARRATIVE_JSON, SCOPE_JSON

    gateway["respond"] = standard_reply
    with Session(db.engine, expire_on_commit=False) as session:
        proposal, _ = _write(session)
        assert _rows() == [("writer.draft", p) for p in DRAFT]

        before = {r.id for r in ledger()}
        pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
        assert _rows(before) == [("writer.section", p) for p in DRAFT]

        before = {r.id for r in ledger()}
        pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing"))
        assert _rows(before) == [("writer.pricing", ROLES["pricing"])]

    gateway["respond"] = lambda system, user: SCOPE_JSON if "Planning Scope Sizer" in system else NARRATIVE_JSON
    with Session(db.engine, expire_on_commit=False) as session:
        before = {r.id for r in ledger()}
        _write(session, ProposalWriterRequest(engagement_kind="greenfield", force_llm=True))
        assert _rows(before) == [("planning.sizing", ROLES["sizer"]), ("planning.narrative", ROLES["estimator"]),
                                 ("planning.narrative", ROLES["writer"])]

    output = {"connectors": [{"label": "Mailbox", "category": "email", "complexity": "low"}],
              "overview_objectives": "Automate intake.", "issues_you_face": "Manual entry.",
              "solutions_that_define_success": "One record per job.", "scope_limitations": [],
              "executive_summary": "Pat, thank you."}
    gateway["respond"] = lambda system, user: json.dumps(output)
    with monkeypatch.context() as m, Session(db.engine, expire_on_commit=False) as session:
        m.setattr(pws, "_proposal_campaigns", lambda _p: [Campaign(name="Subscription", variant="thunderstaff_subscription")])
        before = {r.id for r in ledger()}
        _write(session)
        assert _rows(before) == [("thunderstaff.stage_one", ROLES["writer"])]

    gateway["respond"] = gov_reply
    with Session(db.engine, expire_on_commit=False) as session:
        before = {r.id for r in ledger()}
        proposal = gov_proposal(session)
        run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest())
        assert _rows(before) == [("gov.cost", ROLES["pricing"]), ("gov.outline", ROLES["gov"])] + [("gov.narrative", ROLES["gov"])] * 8
        assert run.model_used == f"hermes/{ROLES['gov']}"
        before = {r.id for r in ledger()}
        regenerated = pws.regenerate_proposal_section(
            session, proposal.id, ProposalSectionRegenerateRequest(section_key="executive_summary"))
        assert _rows(before) == [("gov.narrative", ROLES["gov"])]
        assert regenerated.model_used == f"hermes/{ROLES['gov']}"

    with monkeypatch.context() as m, Session(db.engine, expire_on_commit=False) as session:
        m.setattr(pws, "_proposal_campaigns", lambda _p: [Campaign(name="Subscription", variant="thunderstaff_subscription")])
        before = {r.id for r in ledger()}
        proposal = gov_proposal(session)
        run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest())
        assert run.status in {"completed", "needs_review"}, run.error_message
        assert _rows(before) == [("gov.connectors", ROLES["gov"]), ("gov.outline", ROLES["gov"])] + [("gov.narrative", ROLES["gov"])] * 8

    gateway["respond"] = lambda system, user: json.dumps({"items": [{"id": "M1", "scope": "Builds intake."}]})
    view = engine_pricing.OfferView(run_id="r", row={}, milestones=[{"id": "M1", "titles": ["Intake"]}], hours={},
                                    start_date="2026-10-19")
    before = {r.id for r in ledger()}
    assert engine_pricing.describe_milestones(view, ProposalWriterRequest(), session=db_session) == {"M1": "Builds intake."}
    assert _rows(before) == [("engine.milestones", ROLES["writer"])]


def test_the_review_passes_route_to_revision_and_auditor(no_agent_config, monkeypatch, db_session):
    from app.services.adversarial import revision

    seen = []

    def chat_json(profile, system, user, model_cls, **_options):
        seen.append((llm_ledger.current().caller, profile))
        return model_cls.model_construct()

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    monkeypatch.setattr(hermes_client, "preflight", lambda profile, **_: profile)
    request = ProposalWriterRequest(hermes_profile="ceo")
    prepared = SimpleNamespace(prompt="Revise.", request=request, llm_configs=revision.resolve_llm_configs(db_session, request))
    with llm_ledger.scope(caller="review.revision"):
        revision.call_writer(prepared)
    with llm_ledger.scope(caller="review.answers"):
        revision.call_answers_writer(prepared)
    with llm_ledger.scope(caller="review.audit"):
        revision.call_auditor(prepared, revision.AuditRequest(prompt="Audit.", items=[]))
    # The request names the writer role only, so the review passes keep their own profiles.
    assert seen == [("review.revision", ROLES["revision"]), ("review.answers", ROLES["revision"]),
                    ("review.audit", ROLES["auditor"])]


# --- overrides -----------------------------------------------------------------------------------------------

def test_request_profile_overrides_only_the_writer_role(gateway, no_agent_config, db_session):
    request = ProposalWriterRequest(hermes_profile="ceo", force_llm=True)
    assert {role: llm_roles.profile_for(role, request, session=db_session) for role in ROLES} == {**ROLES, "writer": "ceo"}
    gateway["respond"] = standard_reply
    with Session(db.engine, expire_on_commit=False) as session:
        _, run = _write(session, request)
    assert _rows() == [("writer.draft", ROLES["estimator"]), ("writer.draft", ROLES["pricing"]), ("writer.draft", "ceo")]
    assert run.model_used == "hermes/ceo"
    assert json.loads(run.input_json)["hermes_profile"] == "ceo"


def test_agent_config_role_profiles_override(gateway, monkeypatch, db_session):
    settings = {"hermes_profile": "agentprofile", "role_profiles": {"pricing": "kimi-writer", "auditor": "ceo"}}
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: settings)
    assert {role: llm_roles.profile_for(role, session=db_session) for role in ROLES} == {
        **ROLES, "pricing": "kimi-writer", "auditor": "ceo", "writer": "agentprofile"}
    assert pws._resolve_llm_config(ProposalWriterRequest(), role="auditor", session=db_session)["base_url"].endswith("/p/ceo/v1")
    # role_profiles.writer beats the legacy hermes_profile key, and the request beats both.
    settings["role_profiles"]["writer"] = "origin-profile"
    assert llm_roles.profile_for("writer", session=db_session) == "origin-profile" == pws.default_hermes_profile(session=db_session)
    assert llm_roles.profile_for("writer", ProposalWriterRequest(hermes_profile="ceo"), session=db_session) == "ceo"
    # A blank or malformed override falls through; it never names a profile.
    settings["role_profiles"] = {"pricing": " ", "writer": None}
    assert (llm_roles.profile_for("pricing", session=db_session), llm_roles.profile_for("writer", session=db_session)) == (ROLES["pricing"], "agentprofile")
    settings["role_profiles"] = ["pricing", "ceo"]
    assert llm_roles.profile_for("pricing", session=db_session) == ROLES["pricing"]

    settings.update(hermes_profile="", role_profiles={"estimator": "kimi-writer"})
    gateway["respond"] = standard_reply
    with Session(db.engine, expire_on_commit=False) as session:
        _write(session)
    assert [p for _, p in _rows()] == ["kimi-writer", ROLES["pricing"], ROLES["writer"]]


def _task_specs(monkeypatch):
    """Every TaskSpec handed to llm_tasks.run_sequence (the real sequence still runs)."""
    from app.services import llm_tasks

    seen, real = [], llm_tasks.run_sequence

    def run_sequence(profile, tasks, **kwargs):
        seen.extend(tasks)
        return real(profile, tasks, **kwargs)

    monkeypatch.setattr(llm_tasks, "run_sequence", run_sequence)
    return seen


def test_every_draft_and_planning_task_names_its_profile(gateway, no_agent_config, monkeypatch, db_session):
    """No task built for the draft (with or without engine facts) or the planning narrative falls back to the
    sequence's profile: each names its role's profile explicitly."""
    from app.models import Proposal
    from app.services import planning_writer_service as planning
    from tests.test_hermes_provider import NARRATIVE_JSON

    gateway["respond"] = standard_reply
    for facts in (None, "FACTS LINE"):
        seen = _task_specs(monkeypatch)
        pws._run_writer_tasks(Proposal(title="Pilot"), None, [], None, ProposalWriterRequest(), engine_facts=facts, session=db_session)
        expected = {"estimate": ROLES["estimator"], "writer": ROLES["writer"]} | ({} if facts else {"pricing": ROLES["pricing"]})
        assert {t.name: t.profile for t in seen} == expected
    gateway["respond"] = lambda system, user: NARRATIVE_JSON
    seen = _task_specs(monkeypatch)
    planning._write_narrative_with_llm("context", ProposalWriterRequest(), session=db_session)
    assert {t.name: t.profile for t in seen} == {"memo": ROLES["estimator"], "write": ROLES["writer"]}


def test_role_profiles_never_reach_the_prompt():
    assert "role_profiles" in pws.PROMPT_EXCLUDED_SETTINGS


# --- the caller rename ---------------------------------------------------------------------------------------

def test_writer_draft_caller_replaces_writer_crew():
    assert "writer.draft" in llm_ledger.CALLERS and "writer.crew" not in llm_ledger.CALLERS
    with pytest.raises(ValueError, match="unknown ledger caller 'writer.crew'"):
        llm_ledger.attribution("writer.crew").__enter__()


# --- attestation (Task 6) ------------------------------------------------------------------------------------

def _attest(tmp_path, monkeypatch, *, drop=(), age=0.0):
    """A host manifest attesting every role profile (and the reviewers) except `drop`; HERMES_REQUIRE_ATTESTATION on."""
    from app.core.config import get_settings
    from app.schemas.adversarial import default_reviewers
    import time

    names = set(ROLES.values()) | {r.profile for r in default_reviewers()}
    profiles = {name: {"model": f"model-of-{name}", "reasoning_effort": "max"} for name in names - set(drop)}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"verified_at": time.time() - age, "profiles": profiles}))
    monkeypatch.setattr(get_settings(), "hermes_review_manifest_file", str(path))
    monkeypatch.setattr(get_settings(), "hermes_require_attestation", True)


def _unattested(profile, role):
    return (f"Hermes profile '{profile}' for the {role} step is not attested; "
            "run python hermes/bootstrap.py --check on the Hermes host.")


def test_unattested_role_profile_fails_loudly_never_falls_back(gateway, no_agent_config, monkeypatch, tmp_path, db_session):
    """Review Focus 4: an unattested specialist stops its step with the bootstrap command; no other profile answers."""
    from app.services.visuals import config as visuals_config

    _attest(tmp_path, monkeypatch, drop=(ROLES["estimator"],))
    for role in ROLES:
        if role in {"estimator", "art", "judge"}:
            continue
        assert pws._resolve_llm_config(ProposalWriterRequest(), role=role, session=db_session)["hermes_profile"] == ROLES[role]
    with pytest.raises(RuntimeError) as raised:
        pws._resolve_llm_config(ProposalWriterRequest(), role="estimator", session=db_session)
    assert str(raised.value) == _unattested(ROLES["estimator"], "estimator")

    gateway["respond"] = standard_reply
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = seed(session)
        with pytest.raises(RuntimeError, match="'proposal-estimator' for the estimator step is not attested"):
            pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True))
        run = pws._latest_writer_run(session, proposal.id)
    assert run.status == "failed" and _unattested(ROLES["estimator"], "estimator") in (run.error_message or "")
    assert gateway["sent"] == [] and ledger() == []  # nothing was sent, to the estimator or to anyone else

    # A stale manifest attests nothing; the art step (visuals config) is checked the same way.
    _attest(tmp_path, monkeypatch, age=2 * hermes_client.MANIFEST_MAX_AGE_SECONDS)
    with pytest.raises(RuntimeError, match="'proposal-writer' for the writer step is not attested"):
        pws._resolve_llm_config(ProposalWriterRequest(), role="writer", session=db_session)
    with Session(db.engine) as session, pytest.raises(RuntimeError) as raised:
        visuals_config.load_config(session)
    assert str(raised.value) == _unattested(ROLES["art"], "art")

    # Off (the default for tests and the fake gateway): no check at all.
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "hermes_require_attestation", False)
    assert pws._resolve_llm_config(ProposalWriterRequest(), role="estimator", session=db_session)["hermes_profile"] == ROLES["estimator"]


def test_status_lists_every_role_with_attestation(no_agent_config, monkeypatch, tmp_path, db_session):
    from app.services import llm_status

    _attest(tmp_path, monkeypatch, drop=(ROLES["auditor"],))
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    llm_status.cache_clear()
    body = llm_status.status(session=db_session)
    llm_status.cache_clear()
    assert [entry["role"] for entry in body["roles"]] == list(ROLES)
    verified_at = body["manifest"]["verified_at"]
    for entry in body["roles"]:
        assert entry["profile"] == ROLES[entry["role"]]
        if entry["role"] == "auditor":
            assert entry == {"role": "auditor", "profile": ROLES["auditor"], "attested": False, "model": None,
                             "verified_at": None}
        else:
            assert entry == {"role": entry["role"], "profile": entry["profile"], "attested": True,
                             "model": f"model-of-{entry['profile']}", "verified_at": verified_at}
    assert body["profiles"]["writer"]["attested"] is True  # the existing fields stay

    _attest(tmp_path, monkeypatch, age=2 * hermes_client.MANIFEST_MAX_AGE_SECONDS)
    llm_status.cache_clear()
    assert not any(entry["attested"] for entry in llm_status.status(session=db_session)["roles"])
    llm_status.cache_clear()


def test_review_preflight_reports_the_revision_and_auditor_profiles(no_agent_config, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services.adversarial import transport

    monkeypatch.setattr(transport.HermesTransport, "preflight", lambda self, reviewer: {})
    _attest(tmp_path, monkeypatch, drop=(ROLES["revision"],))
    body = TestClient(app).post("/api/v1/adversarial/preflight").json()
    assert body["ready"] is False
    assert all(r["ready"] for r in body["reviewers"])
    assert body["roles"] == [
        {"role": "revision", "profile": ROLES["revision"], "attested": False, "ready": False,
         "error": _unattested(ROLES["revision"], "revision")},
        {"role": "auditor", "profile": ROLES["auditor"], "attested": True, "ready": True, "error": None},
    ]

    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "hermes_require_attestation", False)  # reported, but not required
    body = TestClient(app).post("/api/v1/adversarial/preflight").json()
    assert body["ready"] is True and body["roles"][0]["attested"] is False and body["roles"][0]["ready"] is True


def test_writer_health_reports_the_attestation(no_agent_config, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import app.api.routes.llm as llm_routes
    from app.main import app
    from tests.test_hermes_provider import _health_probe

    monkeypatch.setattr(llm_routes, "_probe", _health_probe([], models=[{"id": "hermes-agent"}]))
    _attest(tmp_path, monkeypatch, drop=(ROLES["writer"],))
    body = TestClient(app).get("/api/v1/llm/hermes/health").json()
    assert body["attested"] is False and body["ok"] is False
    assert body["errors"] == [_unattested(ROLES["writer"], "writer")]
    assert [(r["role"], r["attested"]) for r in body["roles"]] == [(role, role != "writer") for role in ROLES]
    _attest(tmp_path, monkeypatch)
    body = TestClient(app).get("/api/v1/llm/hermes/health").json()
    assert body["attested"] is True and body["ok"] is True and "errors" not in body


def test_cover_judge_not_writer_family():
    assert ROLES["judge"] == "cover-judge" == llm_roles.FALLBACK_ROLES["judge"]
    assert "cover-judge" not in llm_roles.writer_family_profiles()
    assert "cover-judge" in llm_roles.NON_WRITER_PROFILES
