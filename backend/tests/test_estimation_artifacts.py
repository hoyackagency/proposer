import json

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, func, select

from app.core.db import make_engine
from app.estimation.ai.catalog_loader import catalog_paths as ai_catalog_paths, load_ai_catalog
from app.estimation.canonical import sha256_of
from app.estimation.compute.catalog_loader import catalog_paths as compute_catalog_paths, load_compute_prices
from app.estimation.methods.catalog_loader import catalog_paths
from app.estimation.registry import default_paths, registry
from app.estimation.risk.catalog_loader import catalog_paths as risk_catalog_paths, load_risk_policy
from app.models import Client, Proposal
from app.models.estimation_evidence import EstimationArtifact
from app.services.engine_runs import service
from app.services.estimation_evidence import artifacts
from tests.engine_run_fixtures import synthetic_input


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


def _count(session):
    return session.exec(select(func.count()).select_from(EstimationArtifact)).one()


def test_new_run_archives_every_constants_file(db):
    import hashlib
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    manifest = json.loads(run.artifacts_json)
    assert [f["name"] for f in manifest["files"]] == sorted(p.name for p in default_paths())
    assert run.schema_version == 2 and run.legacy_evidence_status == "assessed"
    for f in manifest["files"]:
        row = session.get(EstimationArtifact, f["sha256"])
        assert row is not None and hashlib.sha256(row.content).hexdigest() == f["sha256"]
    assert manifest["engine_version"] == service.ENGINE_VERSION and manifest["plan_version"] == service.PLAN_VERSION
    assert manifest["precision"] == {"formula": 50, "result": 28, "rounding": "ROUND_HALF_EVEN"}
    assert manifest["quote_locators"] == {}


def test_archive_is_deduplicated(db):
    session, proposal = db
    service.create_run(session, proposal.id, synthetic_input())
    after_first = _count(session)
    assert after_first == len(default_paths()) + len(catalog_paths())  # constants plus method catalogs
    service.create_run(session, proposal.id, synthetic_input())
    assert _count(session) == after_first


def test_registry_from_artifacts_equals_live_registry(db):
    session, _ = db
    manifest = artifacts.artifact_manifest(session)
    rebuilt, live = artifacts.registry_from_artifacts(session, manifest), registry()
    assert rebuilt.ids() == live.ids()
    for cid in live.ids():
        assert rebuilt[cid] == live[cid]


def test_registry_from_artifacts_missing_sha_raises(db):
    session, _ = db
    with pytest.raises(LookupError):
        artifacts.registry_from_artifacts(session, {"files": [{"name": "x.yaml", "sha256": "0" * 64}]})


def test_run_hashes_match_payloads(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    assert run.inputs_sha256 == sha256_of(json.loads(run.inputs_json))
    assert run.outputs_sha256 == sha256_of(json.loads(run.outputs_json))
    assert set(json.loads(run.versions_json)) == {"engine", "plan", "constants_sha256"}


def test_archived_file_read_text_matches_path_read_text(tmp_path):
    raw = "constants:\r\n  - id: a\r\n\rtail\n".encode()
    path = tmp_path / "x.yaml"
    path.write_bytes(raw)
    assert artifacts._ArchivedFile("x.yaml", raw).read_text("utf-8") == path.read_text(encoding="utf-8")


def test_phase3_catalogs_are_archived_only_for_phase3(db):
    session, _ = db
    ordinary = artifacts.artifact_manifest(session)
    assert not {"ai_files", "risk_files", "compute_price_files"} & set(ordinary)
    ordinary_count = _count(session)

    manifest = artifacts.artifact_manifest(session, phase3=True)
    assert [f["name"] for f in manifest["ai_files"]] == [p.name for p in ai_catalog_paths()]
    assert [f["name"] for f in manifest["risk_files"]] == [p.name for p in risk_catalog_paths()]
    assert [f["name"] for f in manifest["compute_price_files"]] == [p.name for p in compute_catalog_paths()]
    assert _count(session) == ordinary_count + 3
    assert artifacts.ai_from_artifacts(session, manifest) == load_ai_catalog()
    assert artifacts.risk_from_artifacts(session, manifest) == load_risk_policy()
    assert artifacts.compute_prices_from_artifacts(session, manifest) == load_compute_prices()

    artifacts.archive_phase3_catalogs(session)
    assert _count(session) == ordinary_count + 3


@pytest.mark.parametrize(
    ("key", "filename", "loader_name"),
    [
        ("ai_files", "assumptions.yaml", "ai_from_artifacts"),
        ("risk_files", "policy.yaml", "risk_from_artifacts"),
        ("compute_price_files", "prices.yaml", "compute_prices_from_artifacts"),
    ],
)
def test_phase3_archived_catalog_missing_sha_raises(db, key, filename, loader_name):
    session, _ = db
    manifest = {key: [{"name": filename, "sha256": "0" * 64}]}
    with pytest.raises(LookupError, match=filename):
        getattr(artifacts, loader_name)(session, manifest)
