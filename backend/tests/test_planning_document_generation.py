from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

from app.api.deps import get_session
from app.core import db
from app.main import app
from app.models import (
    AgentRun,
    Client,
    LlmCall,
    PlanningDocument,
    PlanningDocumentVersion,
    Proposal,
    ProposalSource,
    QARecord,
)
from app.models.write_job import WriteJob
from app.schemas.planning_document import PlanningGenerateRequest
from app.services import hermes_client, write_jobs
from app.services import proposal_writer_service as pws
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from app.services.planning_documents.service import canonical_content
from app.services.proposal_definition import compose_definition, create_snapshot
from test_planning_document_schemas import valid_contents
from tests.test_ledger_attribution import gateway  # noqa: F401


@pytest.fixture
def engine(tmp_path, monkeypatch):
    item = db.make_engine(f"sqlite:///{tmp_path / 'planning-generation.db'}")
    SQLModel.metadata.create_all(item)
    monkeypatch.setattr(db, "engine", item)
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    yield item
    item.dispose()


@pytest.fixture
def api(engine):
    def session():
        with Session(engine) as item:
            yield item

    app.dependency_overrides[get_session] = session
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_session, None)


@pytest.fixture
def scripted(monkeypatch):
    state = {"calls": [], "fail_kind": None}

    def chat_json(profile, system, user, model_cls, **options):
        prompt = json.loads(user)
        kind = prompt["document_kind"]
        state["calls"].append({
            "kind": kind,
            "profile": profile,
            "system": system,
            "prompt": prompt,
            "model_cls": model_cls,
            "options": options,
        })
        if state["fail_kind"] == kind:
            raise RuntimeError("Error code: 401 - Bearer sk-live-secret rejected")
        return model_cls.model_validate(valid_contents()[kind])

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    return state


def seed(engine, *, title="Planning", source="Frozen client evidence"):
    with Session(engine, expire_on_commit=False) as session:
        owner = Client(company_name="Acme")
        session.add(owner)
        session.commit()
        proposal = Proposal(client_id=owner.id, title=title)
        session.add(proposal)
        session.commit()
        session.add_all([
            QARecord(
                proposal_id=proposal.id,
                section="discovery",
                question_key="goal",
                question="Goal",
                answer=source,
            ),
            QARecord(
                proposal_id=proposal.id,
                section="discovery",
                question_key="meeting_notes",
                question="Notes",
                answer="Mutable notes must not be overwritten",
            ),
        ])
        session.commit()
        snapshot = create_snapshot(session, proposal.id, compose_definition(session, proposal.id).definition_hash)
        return proposal, snapshot


def request(snapshot, kinds, profile=None):
    return PlanningGenerateRequest(
        definition_snapshot_id=snapshot.id,
        kinds=kinds,
        hermes_profile=profile,
    )


def documents(engine, proposal_id):
    with Session(engine) as session:
        rows = list(session.exec(select(PlanningDocument).where(
            PlanningDocument.proposal_id == proposal_id
        )).all())
        return sorted(rows, key=lambda row: DOCUMENT_CATALOG[row.kind]["order"])


def versions(engine, proposal_id):
    with Session(engine) as session:
        return list(session.exec(select(PlanningDocumentVersion).join(PlanningDocument).where(
            PlanningDocument.proposal_id == proposal_id
        )).all())


def run_job(engine, job_id):
    assert write_jobs.claim_next(engine, 1) == UUID(str(job_id))
    write_jobs.execute(engine, UUID(str(job_id)))
    with Session(engine) as session:
        return session.get(WriteJob, UUID(str(job_id)))


def test_all_catalog_kinds_generate_through_durable_job_in_dependency_order(api, engine, scripted):
    proposal, snapshot = seed(engine)
    kinds = list(reversed(DOCUMENT_CATALOG))
    response = api.post(
        f"/api/v1/proposals/{proposal.id}/planning-documents/generate?background=true",
        json=request(snapshot, kinds, "ceo").model_dump(mode="json"),
    )
    assert response.status_code == 202, response.text
    assert response.json()["kind"] == "planning_documents"
    assert response.json()["status"] == "queued"
    assert scripted["calls"] == []

    job = run_job(engine, response.json()["id"])
    assert job.status == "completed", job.error
    polled = api.get(f"/api/v1/proposals/{proposal.id}/agents/write-jobs/{job.id}")
    assert polled.status_code == 200 and polled.json()["status"] == "completed"

    model_kinds = [kind for kind in DOCUMENT_CATALOG if kind != "jira_register"]  # the register is derived
    assert [call["kind"] for call in scripted["calls"]] == model_kinds
    assert "jira_register" not in {call["kind"] for call in scripted["calls"]}
    assert {call["profile"] for call in scripted["calls"]} == {"ceo"}
    for call in scripted["calls"]:
        assert call["prompt"]["frozen_source"] == snapshot.text
        assert call["prompt"]["definition_snapshot_id"] == str(snapshot.id)
        for dependency, upstream in call["prompt"]["upstream_documents"].items():
            earlier = next(item["prompt"] for item in scripted["calls"] if item["kind"] == dependency)
            assert earlier["document_kind"] == dependency
            canonical, _ = canonical_content(dependency, valid_contents()[dependency])
            assert upstream == json.loads(canonical)
        assert call["model_cls"].model_json_schema()["title"] in call["system"]
        assert call["options"].get("retries") == 2  # two correction requests for every kind
        assert call["options"]["timeout"] > 0

    rows = documents(engine, proposal.id)
    assert [row.kind for row in rows] == list(DOCUMENT_CATALOG)
    saved = versions(engine, proposal.id)
    assert len(saved) == len(DOCUMENT_CATALOG)
    assert all(row.version == 1 and row.status == "draft" for row in saved)
    assert all(row.channel == "agent" and row.reviewed_at is None for row in saved)
    assert all(row.definition_snapshot_id == snapshot.id for row in saved)
    assert all(row.agent_run_id == job.agent_run_id for row in saved)
    by_document = {row.document_id: row for row in saved}
    by_kind = {row.kind: row for row in rows}
    register = by_document[by_kind["jira_register"].id]
    plan = by_document[by_kind["jira_plan"].id]
    assert register.content["plan"] == plan.content
    assert register.content["plan_reference"] == {
        "version_id": str(plan.id),
        "content_sha256": plan.content_sha256,
    }
    with Session(engine) as session:
        run = session.get(AgentRun, job.agent_run_id)
        assert run.agent_name == "planning_documents" and run.status == "completed"
        assert run.model_used == "hermes/ceo"
        output = json.loads(run.output_json)
        assert set(output["versions"]) == set(DOCUMENT_CATALOG)
        assert output["failures"] == {}
        assert session.exec(select(ProposalSource)).all() == []
        assert session.exec(select(AgentRun).where(AgentRun.agent_name == "proposal_writer")).all() == []
        notes = session.exec(select(QARecord).where(
            QARecord.proposal_id == proposal.id, QARecord.question_key == "meeting_notes"
        )).one()
        assert notes.answer == "Mutable notes must not be overwritten"


def test_writer_role_profile_resolution_applies_when_request_has_no_override(engine, scripted):
    proposal, snapshot = seed(engine)
    settings = {"role_profiles": {"writer": "origin-profile"}, "hermes_profile": "agentprofile"}
    with Session(engine, expire_on_commit=False) as session:
        original = pws._active_agent_settings
        try:
            pws._active_agent_settings = lambda _session, _key: settings
            run = write_jobs.run_write(
                session,
                proposal.id,
                "planning_documents",
                request(snapshot, ["lean_canvas"]),
            )
        finally:
            pws._active_agent_settings = original
    assert run.status == "completed" and run.model_used == "hermes/origin-profile"
    assert [call["profile"] for call in scripted["calls"]] == ["origin-profile"]


def test_only_requested_kinds_exist_and_missing_upstream_is_explicit(engine, scripted):
    proposal, snapshot = seed(engine)
    with Session(engine) as session:
        run = write_jobs.run_write(
            session,
            proposal.id,
            "planning_documents",
            request(snapshot, ["frd", "lean_canvas"]),
        )
    assert run.status == "completed"
    assert [call["kind"] for call in scripted["calls"]] == ["lean_canvas", "frd"]
    frd = scripted["calls"][1]["prompt"]
    assert frd["upstream_documents"] == {"brd": "not_provided"}
    assert [row.kind for row in documents(engine, proposal.id)] == ["lean_canvas", "frd"]
    assert len(versions(engine, proposal.id)) == 2


def test_jira_register_is_derived_without_model_call_or_divergent_plan(engine, monkeypatch):
    proposal, snapshot = seed(engine)
    divergent = valid_contents()["jira_register"]
    divergent["plan"]["tasks"][0]["title"] = "DIVERGENT MODEL-AUTHORED PLAN"
    calls = []

    def chat_json(_profile, _system, user, model_cls, **_options):
        kind = json.loads(user)["document_kind"]
        calls.append(kind)
        if kind == "jira_register":
            return model_cls.model_validate(divergent)
        return model_cls.model_validate(valid_contents()[kind])

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    with Session(engine) as session:
        missing_plan = write_jobs.run_write(
            session, proposal.id, "planning_documents", request(snapshot, ["jira_register"])
        )
    assert missing_plan.status == "failed"
    assert "requires jira_plan" in missing_plan.error_message
    assert calls == [] and documents(engine, proposal.id) == []

    with Session(engine) as session:
        run = write_jobs.run_write(
            session,
            proposal.id,
            "planning_documents",
            request(snapshot, ["jira_plan", "jira_register"]),
        )
    assert run.status == "completed", run.error_message
    assert calls == ["jira_plan"]
    by_kind = {row.kind: row for row in documents(engine, proposal.id)}
    saved = {row.document_id: row for row in versions(engine, proposal.id)}
    register = saved[by_kind["jira_register"].id]
    plan = saved[by_kind["jira_plan"].id]
    assert register.content["plan"] == plan.content
    assert register.content["plan_reference"] == {
        "version_id": str(plan.id),
        "content_sha256": plan.content_sha256,
    }
    assert "DIVERGENT MODEL-AUTHORED PLAN" not in register.content_json


def test_invalid_first_response_uses_chat_json_correction(gateway, engine):  # noqa: F811
    proposal, snapshot = seed(engine)
    answers = iter([json.dumps({"unexpected": True}), json.dumps(valid_contents()["lean_canvas"])])

    def respond(_system, _user):
        return next(answers)

    gateway["respond"] = respond
    with Session(engine) as session:
        run = write_jobs.run_write(
            session, proposal.id, "planning_documents", request(snapshot, ["lean_canvas"])
        )
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 2
    correction = gateway["sent"][1][-1]
    assert correction["role"] == "user" and "That reply was not valid" in correction["content"]
    assert len(versions(engine, proposal.id)) == 1


def test_ledger_attribution_and_token_rollup_use_writer_role(gateway, engine):  # noqa: F811
    proposal, snapshot = seed(engine)

    def respond(_system, user):
        kind = json.loads(user.split("\nThat reply", 1)[0])["document_kind"]
        return json.dumps(valid_contents()[kind])

    gateway["respond"] = respond
    with Session(engine) as session:
        run = write_jobs.run_write(
            session,
            proposal.id,
            "planning_documents",
            request(snapshot, ["lean_canvas", "brd"]),
        )
    assert run.status == "completed", run.error_message
    with Session(engine) as session:
        rows = list(session.exec(select(LlmCall).order_by(LlmCall.started_at)).all())
    assert len(rows) == 2
    assert all(row.caller == "planning.documents" for row in rows)
    assert all(row.profile == "proposal-writer" for row in rows)
    assert all(row.proposal_id == proposal.id and row.agent_run_id == run.id for row in rows)
    assert run.tokens_used == 4


def test_kind_failure_keeps_earlier_drafts_and_redacts_without_retrying_successes(api, engine, scripted):
    proposal, snapshot = seed(engine)
    scripted["fail_kind"] = "nfr"
    response = api.post(
        f"/api/v1/proposals/{proposal.id}/planning-documents/generate",
        json=request(snapshot, list(DOCUMENT_CATALOG)).model_dump(mode="json"),
    )
    assert response.status_code == 202
    job = run_job(engine, response.json()["id"])
    assert job.status == "failed"
    assert "sk-live-secret" not in job.error and "[REDACTED]" in job.error
    assert [call["kind"] for call in scripted["calls"]] == ["lean_canvas", "brd", "frd", "nfr"]

    rows = documents(engine, proposal.id)
    assert [row.kind for row in rows] == ["lean_canvas", "brd", "frd"]
    assert all(row.current_version == 1 for row in rows)
    with Session(engine) as session:
        run = session.get(AgentRun, job.agent_run_id)
        assert run.status == "failed" and "sk-live-secret" not in run.error_message
        output = json.loads(run.output_json)
        assert set(output["versions"]) == {"lean_canvas", "brd", "frd"}
        assert set(output["failures"]) == {"nfr"}
        assert "sk-live-secret" not in output["failures"]["nfr"]
        assert all(row.status == "draft" for row in versions(engine, proposal.id))


def test_busy_409_wrong_snapshot_404_and_duplicate_kinds_422(api, engine, scripted):
    proposal, snapshot = seed(engine)
    _, foreign_snapshot = seed(engine, title="Other")
    base = f"/api/v1/proposals/{proposal.id}/planning-documents/generate"
    payload = request(snapshot, ["lean_canvas"]).model_dump(mode="json")
    assert api.post(base, json=payload).status_code == 202
    busy = api.post(base, json=payload)
    assert busy.status_code == 409 and busy.json()["detail"] == write_jobs.BUSY
    wrong = api.post(base, json=request(foreign_snapshot, ["lean_canvas"]).model_dump(mode="json"))
    assert wrong.status_code == 404 and wrong.json()["detail"] == write_jobs.SNAPSHOT_NOT_FOUND
    missing = api.post(base, json=request(snapshot, ["lean_canvas"]).model_copy(
        update={"definition_snapshot_id": uuid4()}
    ).model_dump(mode="json"))
    assert missing.status_code == 404
    duplicate_payload = request(snapshot, ["brd"]).model_dump(mode="json")
    duplicate_payload["kinds"] = ["brd", "brd"]
    duplicate = api.post(base, json=duplicate_payload)
    assert duplicate.status_code == 422
    assert scripted["calls"] == []


class Killed(BaseException):
    pass


def test_restart_recovery_settles_planning_run_and_preserves_completed_draft(engine, monkeypatch):
    proposal, snapshot = seed(engine)

    def chat_json(_profile, _system, user, model_cls, **_options):
        prompt = json.loads(user)
        if prompt["document_kind"] == "brd":
            raise Killed()
        return model_cls.model_validate(valid_contents()[prompt["document_kind"]])

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(
            session,
            proposal.id,
            "planning_documents",
            write_jobs.payload_for(request(snapshot, ["lean_canvas", "brd"])),
        ).id
    assert write_jobs.claim_next(engine, 1) == job_id
    with pytest.raises(Killed):
        write_jobs.execute(engine, job_id)
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        assert job.status == "running" and job.agent_run_id is not None
        assert session.get(AgentRun, job.agent_run_id).status == "running"

    assert write_jobs.recover_interrupted(engine) == 1
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        run = session.get(AgentRun, job.agent_run_id)
        assert job.status == "failed" and job.error == write_jobs.INTERRUPTED
        assert run.status == "failed" and run.error_message == write_jobs.INTERRUPTED
        assert run.completed_at is not None
    assert [row.kind for row in documents(engine, proposal.id)] == ["lean_canvas"]
    assert len(versions(engine, proposal.id)) == 1


def test_generation_stops_between_kinds_when_deadline_passes(engine, scripted, monkeypatch):
    """R9: the chain's deadline is asked before each next kind; drafts already generated are kept."""
    from app.services.planning_documents.generate import generate_documents
    from app.services.proposal_definition import DefinitionInput

    proposal, snapshot = seed(engine)
    clock = {"now": 0.0}
    real = hermes_client.chat_json

    def slow(*args, **kwargs):  # each model call takes 400 s on the injected clock
        clock["now"] += 400.0
        return real(*args, **kwargs)

    monkeypatch.setattr(hermes_client, "chat_json", slow)
    with Session(engine) as session:
        run = generate_documents(session, proposal.id, request(snapshot, ["lean_canvas", "brd", "frd"]),
                                 definition=DefinitionInput(snapshot.id, snapshot.text),
                                 should_stop=lambda: clock["now"] > 700.0)
    output = json.loads(run.output_json)
    assert run.status == "failed" and "before frd" in run.error_message
    assert output["stopped_before"] == "frd"
    assert sorted(output["versions"]) == ["brd", "lean_canvas"] and output["failures"] == {}
    assert [call["kind"] for call in scripted["calls"]] == ["lean_canvas", "brd"]
    assert [row.kind for row in documents(engine, proposal.id)] == ["lean_canvas", "brd"]


def test_generation_without_deadline_runs_every_kind(engine, scripted):
    from app.services.planning_documents.generate import generate_documents
    from app.services.proposal_definition import DefinitionInput

    proposal, snapshot = seed(engine)
    with Session(engine) as session:
        run = generate_documents(session, proposal.id, request(snapshot, ["lean_canvas", "brd", "frd"]),
                                 definition=DefinitionInput(snapshot.id, snapshot.text))
    assert run.status == "completed"
    assert "stopped_before" not in json.loads(run.output_json)
    assert [call["kind"] for call in scripted["calls"]] == ["lean_canvas", "brd", "frd"]


# Phase 16 (FB-16, OD-7): documents are named and guided by the proposal's planning template.

MSP_DELIVERY = "Onboarding and transition plan"


def _set_template(engine, proposal_id, key):
    with Session(engine) as session:
        row = session.get(Proposal, proposal_id)
        row.document_profile = key
        session.add(row)
        session.commit()


def _generate(engine, proposal_id, snapshot, kinds):
    with Session(engine) as session:
        run = write_jobs.run_write(session, proposal_id, "planning_documents", request(snapshot, kinds))
    assert run.status == "completed", run.error_message
    return run


def test_documents_take_the_template_name_and_the_prompt_its_guidance(engine, scripted):
    from app.services.planning_documents.generate import _system
    from app.services.planning_documents.schemas import CONTENT_MODELS
    from app.services.planning_documents.templates import READY_MADE

    proposal, snapshot = seed(engine)
    _set_template(engine, proposal.id, "msp")
    _generate(engine, proposal.id, snapshot, ["delivery_plan"])
    [document] = documents(engine, proposal.id)
    assert document.title == MSP_DELIVERY
    call = scripted["calls"][-1]
    assert call["prompt"]["document_title"] == MSP_DELIVERY
    guidance = next(item.guidance for item in READY_MADE["msp"].documents if item.kind == "delivery_plan")
    system = call["system"]
    assert "Workspace guidance for this document" in system and guidance in system
    assert system.index(guidance) < system.index("JSON schema:")
    assert system.endswith(json.dumps(CONTENT_MODELS["delivery_plan"].model_json_schema(), sort_keys=True))
    assert "Workspace guidance" not in _system("delivery_plan")  # no template guidance, no block

    other, other_snapshot = seed(engine, title="General")
    _generate(engine, other.id, other_snapshot, ["delivery_plan"])
    assert documents(engine, other.id)[0].title == "Delivery plan and milestones"
    assert scripted["calls"][-1]["prompt"]["document_title"] == "Delivery plan and milestones"

    _set_template(engine, proposal.id, "agency")
    _generate(engine, proposal.id, snapshot, ["delivery_plan"])
    [document] = documents(engine, proposal.id)
    assert document.title == "Production schedule"
    assert scripted["calls"][-1]["prompt"]["document_title"] == "Production schedule"


def test_review_source_and_download_use_the_document_title(engine, scripted):
    from app.services.planning_documents.service import download, review_document

    proposal, snapshot = seed(engine)
    _set_template(engine, proposal.id, "msp")
    _generate(engine, proposal.id, snapshot, ["lean_canvas", "delivery_plan"])
    lean, delivery = documents(engine, proposal.id)
    assert lean.title == DOCUMENT_CATALOG["lean_canvas"]["title"]  # a kind msp does not name keeps its catalog title
    with Session(engine) as session:
        draft = download(session, proposal.id, lean.id, "markdown").content
        assert draft.startswith("# Draft synthesis\n\n# Lean canvas\n")
        review_document(session, proposal.id, delivery.id)
        source = session.exec(select(ProposalSource).where(ProposalSource.proposal_id == proposal.id)).one()
        assert source.title == MSP_DELIVERY
        assert source.text.startswith(f"# {MSP_DELIVERY}\n")
        assert download(session, proposal.id, delivery.id, "markdown").content.startswith(f"# {MSP_DELIVERY}\n")
