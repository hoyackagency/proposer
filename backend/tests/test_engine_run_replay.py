import json
import shutil
import socket

import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import make_engine
from app.estimation import registry as registry_module
from app.estimation.registry import default_paths
from app.models import Client, Proposal
from app.models.engine_run import EngineRun
from app.services.company_profile import get_profile, save_profile
from app.services.engine_runs import service
from app.services.estimation_evidence import artifacts
from app.services.estimation_evidence.replay import replay_run, verify_run
from tests.engine_run_fixtures import synthetic_input
from tests.test_engine_run_baseline_binding import _baseline, snapshot_for


@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Acme build")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        yield session, proposal


def _legacy(session, run, constants_sha):
    versions = json.loads(run.versions_json)
    versions["constants_sha256"] = constants_sha
    row = EngineRun(proposal_id=run.proposal_id, schema_version=1, status=run.status, inputs_json=run.inputs_json,
                    outputs_json=run.outputs_json, versions_json=json.dumps(versions))
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def test_new_run_reproduces_offline(db, monkeypatch):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())

    def no_network(*a, **k):
        raise AssertionError("replay touched the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "reproduced" and result.basis == "archived_artifacts"
    assert result.recorded_sha256 == result.replayed_sha256 == run.outputs_sha256
    assert verify_run(run).status == "intact"


def test_replay_survives_a_constants_change(db, monkeypatch, tmp_path):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    copies = []
    for p in default_paths():
        dest = tmp_path / p.name
        shutil.copyfile(str(p), dest)
        copies.append(dest)
    pdr = tmp_path / "pdr.yaml"
    body = pdr.read_text()
    assert 'value: "7.4"' in body
    pdr.write_text(body.replace('value: "7.4"', 'value: "9.9"', 1))
    fake = lambda: list(copies)  # noqa: E731
    for module in (registry_module, service, artifacts):
        monkeypatch.setattr(module, "default_paths", fake)
    monkeypatch.setattr(registry_module, "_DEFAULT", None)
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "reproduced" and result.basis == "archived_artifacts"


def test_legacy_run_with_matching_constants_reproduces(db):
    session, proposal = db
    legacy = _legacy(session, service.create_run(session, proposal.id, synthetic_input()), service.constants_hash())
    assert verify_run(legacy).status == "legacy_unhashed"
    result = replay_run(session, proposal.id, legacy.id)
    assert result.status == "reproduced" and result.basis == "legacy_constants_hash_match"
    assert result.recorded_sha256 == result.replayed_sha256


def test_a_run_from_before_the_cone_got_its_second_source_reproduces(db):
    from app.services.estimation_evidence.replay import SAME_VALUES_SHA256

    session, proposal = db
    legacy = _legacy(session, service.create_run(session, proposal.id, synthetic_input()), SAME_VALUES_SHA256)
    assert SAME_VALUES_SHA256 != service.constants_hash()
    assert replay_run(session, proposal.id, legacy.id).status == "reproduced"


def test_legacy_run_with_changed_constants_is_not_replayable(db):
    session, proposal = db
    legacy = _legacy(session, service.create_run(session, proposal.id, synthetic_input()), "0" * 64)
    result = replay_run(session, proposal.id, legacy.id)
    assert result.status == "not_replayable" and "constants were not archived" in result.reason


def test_edited_outputs_are_detected(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    outputs = json.loads(run.outputs_json)
    outputs["estimate"]["hours"]["P70"] = "1"
    session.connection().execute(text("UPDATE engine_run SET outputs_json = :o WHERE id = :i"),
                                 {"o": json.dumps(outputs), "i": run.id.hex})
    session.commit()
    session.expire_all()
    run = session.get(EngineRun, run.id)
    verdict = verify_run(run)
    assert verdict.status == "altered" and verdict.mismatches == ["outputs"]
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and "payload altered" in result.reason


def test_engine_version_mismatch_is_not_replayable(db, monkeypatch):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    monkeypatch.setattr(service, "ENGINE_VERSION", "ws3a-99")
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and "replay with the image built from" in result.reason


def test_replay_does_not_restamp_commercial_settings(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    profile = get_profile(session)
    save_profile(session, profile.model_copy(update={"rate_floor": 999}))
    assert service.current_commercial(session, proposal).rate_floor == 999
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


def test_bound_run_reproduces_from_the_baseline_snapshot(db):
    session, proposal = db
    data = synthetic_input()
    b, _ = _baseline(session, proposal, data, snapshot_for(data))
    run = service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": b.id}))
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


def test_differences_name_json_paths(db, monkeypatch):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    from app.services.estimation_evidence import replay as replay_module

    real = replay_module.run_engines

    def tampered(*a, **k):
        res = real(*a, **k)
        res.outputs["estimate"]["hours"]["P70"] = "1"
        return res

    monkeypatch.setattr(replay_module, "run_engines", tampered)
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "differs" and "estimate.hours.P70" in result.differences


def _bound(db):
    session, proposal = db
    data = synthetic_input()
    b, snap = _baseline(session, proposal, data, snapshot_for(data))
    run = service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": b.id}))
    return session, proposal, run, b, snap


def _raw(session, sql, **params):
    session.connection().execute(text(sql), params)
    session.commit()
    session.expire_all()


def test_deleted_baseline_is_not_replayable(db):
    session, proposal, run, b, _ = _bound(db)
    _raw(session, "PRAGMA foreign_keys = ON")
    _raw(session, "UPDATE engine_run SET baseline_id = NULL WHERE id = :i", i=run.id.hex)
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and f"baseline {b.id} is missing" in result.reason


def test_unfindable_baseline_is_not_replayable(db):
    session, proposal, run, b, _ = _bound(db)
    session.delete(session.get(type(b), b.id))
    session.commit()
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and "is missing" in result.reason


def test_missing_snapshot_is_not_replayable(db):
    session, proposal, run, b, snap = _bound(db)
    session.delete(session.get(type(snap), snap.id))
    session.commit()
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and "source snapshot is missing" in result.reason


def test_missing_archived_artifact_is_not_replayable(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    sha = json.loads(run.artifacts_json)["files"][0]["sha256"]
    _raw(session, "DELETE FROM estimation_artifact WHERE sha256 = :s", s=sha)
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and "is missing" in result.reason


@pytest.mark.parametrize("bad", [None, "{}", "[]", "{not json"])
def test_malformed_manifest_is_not_replayable(db, bad):
    """A run recorded before artifacts_sha256 (NULL) still reaches the manifest checks."""
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    _raw(session, "UPDATE engine_run SET artifacts_json = :a, artifacts_sha256 = NULL WHERE id = :i", a=bad, i=run.id.hex)
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and ("manifest" in result.reason or "not valid JSON" in result.reason)


@pytest.mark.parametrize("column, value", [("artifacts_json", "{}"), ("versions_json", '{"engine": "ws3a-1"}')])
def test_edited_versions_or_artifacts_are_altered(db, column, value):
    """R10: versions_json and artifacts_json are inside artifacts_sha256; an edit is altered, not replayable."""
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    assert run.artifacts_sha256 and verify_run(run).status == "intact"
    _raw(session, f"UPDATE engine_run SET {column} = :v WHERE id = :i", v=value, i=run.id.hex)
    session.expire_all()
    run = session.get(EngineRun, run.id)
    assert verify_run(run).status == "altered" and verify_run(run).mismatches == ["artifacts"]
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and result.reason == "payload altered"
