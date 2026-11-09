"""Phase 3 scenario versioning, archived-catalog replay and old-run compatibility."""
import hashlib
import json
import socket

import pytest
import yaml
from sqlalchemy import text

from app.estimation.ai.schemas import AiScenarioInput
from app.estimation.compute.schemas import ComputeBudget
from app.models.engine_run import EngineRun
from app.models.estimation_evidence import EngineRunTrace, EstimationArtifact
from app.services.engine_runs import pipeline, service
from app.services.engine_runs import mixed as mixed_service
from app.services.engine_runs.schemas import QuotePolicy
from app.services.estimation_evidence.replay import replay_run, verify_run
from tests.engine_run_fixtures import synthetic_input
from tests.test_mixed_pipeline import db, mixed_input  # noqa: F401
from tests.test_mixed_risk import risk_model


def phase3_input(trials=100):
    return mixed_input().model_copy(update={"risk_model": risk_model(trials)})


def raw_update(session, sql, **params):
    session.connection().execute(text(sql), params)
    session.commit()
    session.expire_all()


def test_legacy_and_phase2_do_not_get_scenario_version_or_phase3_archives(db):  # noqa: F811
    session, proposal = db
    for inputs in (synthetic_input(), mixed_input()):
        run = service.create_run(session, proposal.id, inputs)
        versions = json.loads(run.versions_json)
        manifest = json.loads(run.artifacts_json)
        assert "scenario_engine" not in versions
        assert not {"ai_files", "risk_files", "compute_price_files"} & set(manifest)
        assert replay_run(session, proposal.id, run.id).status == "reproduced"


@pytest.mark.parametrize("update", [
    {"ai": AiScenarioInput()},
    {"risk_model": risk_model(100)},
    {"compute": [ComputeBudget(purpose="proposal")]},
    {"quote_policy": QuotePolicy()},
])
def test_every_phase3_opt_in_is_stamped_and_archived(db, update):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input().model_copy(update=update))
    assert run.status == "complete", run.reason
    versions = json.loads(run.versions_json)
    manifest = json.loads(run.artifacts_json)
    assert versions["scenario_engine"] == service.SCENARIO_ENGINE == "airisk-1"
    assert versions["methods_engine"] == "mm-1"
    assert set(("ai_files", "risk_files", "compute_price_files")) <= set(manifest)
    for key in ("ai_files", "risk_files", "compute_price_files"):
        assert manifest[key]
        for entry in manifest[key]:
            artifact = session.get(EstimationArtifact, entry["sha256"])
            assert artifact is not None and artifact.name == entry["name"]
            assert hashlib.sha256(artifact.content).hexdigest() == entry["sha256"]
    assert run.artifacts_sha256 == service.artifacts_hash(versions, manifest)


def test_same_seed_reproduces_outputs_trace_and_archived_replay(db):  # noqa: F811
    session, proposal = db
    inputs = phase3_input()
    first = service.create_run(session, proposal.id, inputs)
    second = service.create_run(session, proposal.id, inputs)
    assert first.outputs_sha256 == second.outputs_sha256
    assert session.get(EngineRunTrace, first.id).sha256 == session.get(EngineRunTrace, second.id).sha256
    for run in (first, second):
        result = replay_run(session, proposal.id, run.id)
        assert result.status == "reproduced"
        assert result.recorded_sha256 == result.replayed_sha256 == run.outputs_sha256


def test_replay_uses_only_archived_phase3_catalogs_and_no_network(db, monkeypatch):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, phase3_input())

    def live_read(*args, **kwargs):
        raise AssertionError("replay read a live catalog")

    monkeypatch.setattr(mixed_service, "load_ai_catalog", live_read)
    monkeypatch.setattr(mixed_service, "load_risk_policy", live_read)
    monkeypatch.setattr(pipeline, "load_catalog", live_read)
    monkeypatch.setattr(socket.socket, "connect", live_read)
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


@pytest.mark.parametrize("key", ["ai_files", "risk_files", "compute_price_files"])
def test_missing_archived_phase3_catalog_is_not_replayable(db, key):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, phase3_input())
    entry = json.loads(run.artifacts_json)[key][0]
    session.delete(session.get(EstimationArtifact, entry["sha256"]))
    session.commit()
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable"
    assert entry["name"] in result.reason and "is missing" in result.reason


def test_scenario_engine_mismatch_is_not_replayable(db, monkeypatch):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, phase3_input())
    monkeypatch.setattr(service, "SCENARIO_ENGINE", "airisk-2")
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable"
    assert "scenario engine airisk-1, current is airisk-2" in result.reason


def test_altered_phase3_payload_is_detected_before_replay(db):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, phase3_input())
    payload = json.loads(run.inputs_json)
    payload["risk_model"]["seed"] += 1
    raw_update(session, "UPDATE engine_run SET inputs_json = :payload WHERE id = :id",
               payload=json.dumps(payload), id=run.id.hex)
    run = session.get(EngineRun, run.id)
    assert verify_run(run).status == "altered" and verify_run(run).mismatches == ["inputs"]
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and result.reason == "payload altered"


def test_phase2_replay_does_not_read_phase3_catalogs(db, monkeypatch):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input())

    def forbidden(*args, **kwargs):
        raise AssertionError("Phase 2 replay read Phase 3 catalogs")

    monkeypatch.setattr(mixed_service, "load_ai_catalog", forbidden)
    monkeypatch.setattr(mixed_service, "load_risk_policy", forbidden)
    from app.services.estimation_evidence import artifacts

    monkeypatch.setattr(artifacts, "ai_from_artifacts", forbidden)
    monkeypatch.setattr(artifacts, "risk_from_artifacts", forbidden)
    monkeypatch.setattr(artifacts, "compute_prices_from_artifacts", forbidden)
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


def test_archived_phase2_cohort_without_ai_metadata_still_replays(db, monkeypatch):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input())
    manifest = json.loads(run.artifacts_json)
    entry = next(item for item in manifest["method_files"] if item["name"] == "cohorts.yaml")
    original = session.get(EstimationArtifact, entry["sha256"])
    content = yaml.safe_load(original.content)
    for cohort in content["cohorts"]:
        cohort.pop("ai_inclusion", None)
        cohort.pop("ai_inclusion_basis", None)
    archived = yaml.safe_dump(content, sort_keys=False).encode()
    digest = hashlib.sha256(archived).hexdigest()
    session.add(EstimationArtifact(sha256=digest, name="cohorts.yaml", content=archived))
    entry["sha256"] = digest
    versions = json.loads(run.versions_json)
    raw_update(
        session,
        "UPDATE engine_run SET artifacts_json = :manifest, artifacts_sha256 = :digest WHERE id = :id",
        manifest=json.dumps(manifest), digest=service.artifacts_hash(versions, manifest), id=run.id.hex,
    )
    run = session.get(EngineRun, run.id)
    assert verify_run(run).status == "intact"
    monkeypatch.setattr(mixed_service, "load_ai_catalog", lambda *a, **k: (_ for _ in ()).throw(AssertionError("live AI")))
    monkeypatch.setattr(mixed_service, "load_risk_policy", lambda *a, **k: (_ for _ in ()).throw(AssertionError("live risk")))
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "reproduced"
    assert result.replayed_sha256 == run.outputs_sha256


@pytest.mark.parametrize("key", ["files", "method_files", "ai_files", "risk_files", "compute_price_files"])
def test_replay_rejects_tampered_archived_bytes_before_parsing(db, key):  # noqa: F811
    session, proposal = db
    run = service.create_run(session, proposal.id, phase3_input())
    entry = json.loads(run.artifacts_json)[key][0]
    artifact = session.get(EstimationArtifact, entry["sha256"])
    content = artifact.content
    if key == "risk_files":
        old = b'convergence_threshold: "0.05"'
        assert old in content
        content = content.replace(old, b'convergence_threshold: "1"', 1)  # would flip this run's convergence output
        assert yaml.safe_load(content)["convergence_threshold"] == "1"
    elif key == "compute_price_files":
        content = content.replace(b"version: compute-prices.v1", b"version: compute-prices.tampered", 1)
        assert yaml.safe_load(content)["version"] == "compute-prices.tampered"  # valid but unused by Task 7 pricing
    else:
        content += b"\n# tampered archived bytes\n"
    raw_update(session, "UPDATE estimation_artifact SET content = :content WHERE sha256 = :sha",
               content=content, sha=entry["sha256"])
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable"
    assert entry["name"] in result.reason
    assert "content hash does not match the manifest" in result.reason
