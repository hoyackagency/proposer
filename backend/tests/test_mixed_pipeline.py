# backend/tests/test_mixed_pipeline.py
"""The pipeline's mixed path (MET-01, MET-04): a run with work packages is priced through the legacy menu; a run
without them is byte-identical; mixed runs record and replay their own method catalog."""
import json
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import make_engine
from app.estimation.canonical import canonical_json
from app.estimation.methods.catalog_loader import load_catalog
from app.models import Client, Proposal
from app.models.estimation_evidence import EstimationArtifact
from app.services.engine_runs import pipeline, service
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import EngineRunInput
from app.services.estimation_evidence.replay import replay_run
from tests.engine_run_fixtures import synthetic_input
from tests.fixtures.estimation.pilots import feature_implementation
from tests.test_engine_run_routes import api  # noqa: F401  (fixture)
from tests.test_mixed_estimate import delivery_package, security_package, sfp_package

FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "synthetic_outputs.json"


def mixed_input(packages=None) -> EngineRunInput:
    data = feature_implementation().model_dump(mode="json")
    packages = packages if packages is not None else [sfp_package(), delivery_package(), security_package()]
    data["packages"] = [p.model_dump(mode="json") for p in packages]
    return EngineRunInput.model_validate(data)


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


def test_mixed_run_completes_and_prices():
    result = run_engines(mixed_input())
    assert result.status == "complete", result.reason
    out = result.outputs
    assert out["estimate"]["method"] == "mixed"
    client = out["client"]
    assert any(r["priced"] and r["selectable"] for r in client["menu"])
    reqs = {r["r_id"]: r["title"] for r in client["requirements"]}
    assert reqs == {"R-001": "Accounts", "R-002": "Subscriptions", "R-003": "Notifications",
                    "WP-002": "Delivery setup", "WP-003": "Security review"}
    assert sum(D(r["hours"]) for r in client["requirements"]) == D(client["hours"]["P70"])
    assert client["packages"] == [
        {"package_id": "WP-001", "title": "Application features", "package_class": "functional", "method": "sfp_parametric"},
        {"package_id": "WP-002", "title": "Delivery setup", "package_class": "delivery", "method": "bottom_up"},
        {"package_id": "WP-003", "title": "Security review", "package_class": "nfr", "method": "expert_judgment"},
    ]
    assert [t for m in client["milestones"] for t in m["titles"]] == ["Accounts", "Subscriptions", "Notifications",
                                                                       "Delivery setup", "Security review"]
    assert sum(D(m["hours"]) for m in client["milestones"]) == D(client["hours"]["P70"])
    assert out["coverage"]["lane"] == "software_implementation" and not [
        i for i in out["coverage"]["issues"] if i["severity"] == "block"]
    assert out["benchmarks"]["decision"]["selected"] == "isbsg_sar2010_t7_team_1_4"
    assert [p["package_id"] for p in out["packages"]] == ["WP-001", "WP-002", "WP-003"]
    assert out["packages"][1]["base_hours"] == "40" and out["packages"][2]["judgment_range"] == ["16", "24", "40"]
    assert result.trace and result.trace_error is None
    for key in ("cost", "margin", "markup", "labor"):
        assert key not in json.dumps(client)


def test_sfp_package_records_counting_and_boundary():
    entry = run_engines(mixed_input()).outputs["packages"][0]
    assert entry["counting"] == {"method": "ifpug_sfp",
                                 "edition": "IFPUG Simple Function Points as implemented (ifpug-sfp-pm-2.1)",
                                 "boundary": "The web application and its database."}
    assert entry["size_sfp"] == "127.0" and entry["cohort_id"] == "isbsg_sar2010_t7_team_1_4"
    assert entry["coverage"][0] == "functional.plan" and entry["evidence_status"] == "judgment"


def test_sfp_evidence_is_judgment_because_of_the_normalization():
    out = run_engines(mixed_input()).outputs
    assert out["benchmarks"]["decision"]["normalization"]["evidence_status"] == "judgment"
    assert out["benchmarks"]["decision"]["normalization"]["factor_constant"] == "sfp.ufp_factor"
    assert out["packages"][0]["evidence_status"] == "judgment"  # weakest of inferred, published, judgment


def test_counting_edition_comes_from_the_archived_catalog(db, monkeypatch):
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input())
    from app.estimation.policy import loader as policy_loader

    real = policy_loader.load_policy
    monkeypatch.setattr(policy_loader, "load_policy", lambda *a, **k: (_ for _ in ()).throw(AssertionError("phase1 read")))
    monkeypatch.setattr(pipeline, "load_catalog", lambda *a, **k: (_ for _ in ()).throw(AssertionError("live catalog")))
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "reproduced"
    assert json.loads(run.outputs_json)["packages"][0]["counting"]["edition"] == next(
        d.value for d in real().decisions if d.id == "counting_edition")


def test_stopped_run_shows_its_ledger():
    duplicate = security_package(package_id="WP-004")
    result = run_engines(mixed_input([sfp_package(), delivery_package(), security_package(), duplicate]))
    assert result.status == "needs_review" and result.reason.startswith("coverage ledger: ")
    assert any(i["code"] == "duplicate_owner" for i in result.outputs["coverage"]["issues"])
    assert result.outputs["benchmarks"]["assessments"]
    assert "estimate" not in result.outputs and result.trace_error == "the run stopped before the estimate"


def test_dependency_cycle_stops_the_run():
    packages = [sfp_package(depends_on=["WP-002"]), delivery_package(depends_on=["R-001"]), security_package()]
    result = run_engines(mixed_input(packages))
    assert result.status == "needs_review" and "cycle" in result.reason


def test_package_dependency_lengthens_critical_path():
    plain = run_engines(mixed_input()).outputs["critical_path"]
    chained = run_engines(mixed_input([sfp_package(), delivery_package(depends_on=["WP-003"]),
                                       security_package(depends_on=["R-001"])])).outputs["critical_path"]
    assert chained["r_ids"] == ["R-001", "WP-003", "WP-002"] and D(chained["hours"]) > D(plain["hours"])


def test_premium_package_line_bills_at_premium():
    plain = run_engines(mixed_input()).outputs["client"]["menu"][0]
    premium = run_engines(mixed_input([sfp_package(), delivery_package(), security_package(premium=True)]))
    assert D(premium.outputs["client"]["menu"][0]["fee"]) > D(plain["fee"])


def test_legacy_input_still_byte_identical():
    result = run_engines(synthetic_input())
    assert canonical_json(result.outputs) == FIXTURE.read_text(encoding="utf-8")
    assert "packages" not in result.outputs["client"] and "method" not in result.outputs["estimate"]
    assert "coverage" not in result.outputs and "benchmarks" not in result.outputs


def test_versions_record_methods_engine(db):
    session, proposal = db
    mixed = service.create_run(session, proposal.id, mixed_input())
    versions = json.loads(mixed.versions_json)
    assert mixed.status == "complete"
    assert versions["methods_engine"] == "mm-1" and versions["methods_catalog"] == load_catalog().version
    assert versions["engine"] == "ws3a-1"
    legacy = service.create_run(session, proposal.id, synthetic_input())
    assert "methods_engine" not in json.loads(legacy.versions_json)
    assert "methods_catalog" not in json.loads(legacy.versions_json)


def test_mixed_replay_reproduced(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input())
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "reproduced" and result.recorded_sha256 == run.outputs_sha256


def test_mixed_replay_uses_archived_catalog(db, monkeypatch):
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input())

    def live_catalog_gone(*args, **kwargs):
        raise AssertionError("replay read the image's method catalog")

    monkeypatch.setattr(pipeline, "load_catalog", live_catalog_gone)
    monkeypatch.setattr(service, "load_catalog", live_catalog_gone)
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


def test_mixed_replay_missing_catalog_not_replayable(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input())
    entry = next(f for f in json.loads(run.artifacts_json)["method_files"] if f["name"] == "coverage.yaml")
    session.delete(session.get(EstimationArtifact, entry["sha256"]))
    session.commit()
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and "coverage.yaml" in result.reason


def test_methods_engine_mismatch_not_replayable(db, monkeypatch):
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_input())
    monkeypatch.setattr(service, "METHODS_ENGINE", "mm-2")
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "not_replayable" and "methods engine mm-1, current is mm-2" in result.reason


def test_legacy_replay_ignores_the_catalog(db, monkeypatch):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    monkeypatch.setattr(service, "METHODS_ENGINE", "mm-2")
    monkeypatch.setattr(pipeline, "load_catalog", lambda *a, **k: (_ for _ in ()).throw(AssertionError("loaded")))
    assert replay_run(session, proposal.id, run.id).status == "reproduced"


def test_milestone_plan_with_packages_rejected(api):  # noqa: F811
    http, proposal = api
    data = mixed_input().model_dump(mode="json")
    data["estimate"]["milestone_plan"] = [{"label": "All", "lines": [{"r_ids": "rest", "activities": "all"}]}]
    response = http.post(f"/api/v1/proposals/{proposal.id}/engine-runs", json=data)
    assert response.status_code == 422 and "not supported with work packages" in response.text
    assert http.get(f"/api/v1/proposals/{proposal.id}/engine-runs").json() == []
