"""Phase 2 exit gate (spec 14): mixed-method estimates over the synthetic acceptance pilots in
tests/fixtures/estimation/pilots.py. Each test name is one exit-gate clause."""

import json
import socket
from decimal import Decimal

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import make_engine
from app.estimation.canonical import sha256_of
from app.estimation.methods.packages import LaborCostBasis, WorkPackageInput
from app.models import Client, Proposal
from app.services.engine_runs import service
from app.services.engine_runs.mixed import GATE_MEANING
from app.services.engine_runs.pipeline import run_engines
from app.services.estimation_evidence.checks import CheckInput, list_checks, record_check
from app.services.estimation_evidence.replay import replay_run, verify_run
from tests.fixtures.estimation.pilots import (
    JUDGED, LEGACY_PILOTS, MIXED_PILOTS, mixed_feature_implementation, mixed_small_integration, snapshot_text,
)
from tests.test_engine_run_baseline_binding import _baseline

# sha256 of canonical_json(run_engines(pilot()).outputs), recorded at 96fd408 (Phase 1 head) before Phase 2 edits.
LEGACY_SHA256 = {
    "small_integration": "5cc3e0758c7512369346882a6e5289b79f042869bf70d84a21140b5e0d40a9b9",
    "legacy_modernization": "f179e60e0c1eb9ad77af27a3a5ff6843af279c27c869aed183dbedd9bce4b4ff",
    "feature_implementation": "2ba4823ade4903c0c3422e4f939740bbb2aa3733b9a0f1101855acba164fe6fc",
}
PACKAGE_BASIS_KEYS = ("method", "rationale", "alternatives_rejected", "evidence_status")
INTERNAL_WORDS = ("cost", "margin", "markup", "labor", "economics", "correlated_diagnostic", "internal")


@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Phase 2 pilot")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        yield session, proposal


def _with_packages(data, packages):
    return data.model_copy(update={"packages": packages})


def _with_cohort(data, cohort_id):
    packages = [p.model_copy(update={"cohort_id": cohort_id}) if p.method == "sfp_parametric" else p for p in data.packages]
    return _with_packages(data, packages)


@pytest.mark.parametrize("name", list(MIXED_PILOTS))
def test_all_three_pilot_types_representable(db, monkeypatch, name):
    session, proposal = db
    data = MIXED_PILOTS[name]()
    baseline, _ = _baseline(session, proposal, data, snapshot_text(data))
    run = service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": baseline.id}))
    assert run.status == "complete", run.reason
    assert run.baseline_id == baseline.id and run.outputs["estimate"]["method"] == "mixed"

    def no_network(*a, **k):
        raise AssertionError("replay touched the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    result = replay_run(session, proposal.id, run.id)
    assert result.status == "reproduced", result
    assert result.recorded_sha256 == result.replayed_sha256 == run.outputs_sha256
    assert verify_run(run).status == "intact"


@pytest.mark.parametrize("name", list(MIXED_PILOTS))
def test_every_package_has_method_and_basis(name):
    data = MIXED_PILOTS[name]()
    result = run_engines(data)
    assert result.status == "complete", result.reason
    packages = result.outputs["packages"]
    assert [p["package_id"] for p in packages] == [p.package_id for p in data.packages]
    for package in packages:
        for key in PACKAGE_BASIS_KEYS:
            assert package[key], f"{package['package_id']} has no {key}"
        assert package["evidence_status"] in ("measured", "published", "inferred", "judgment")
    in_scope = [i.requirement.r_id for i in data.requirements]
    functional = [p for p in packages if p["package_class"] == "functional"]
    for r_id in in_scope:
        owners = [p["package_id"] for p in functional if r_id in p["r_ids"]]
        assert len(owners) == 1, f"{r_id} is owned by {owners}"


def test_duplicate_coverage_fails_validation():
    data = mixed_feature_implementation()
    security = next(p for p in data.packages if p.package_id == "WP-003")
    duplicate = security.model_copy(update={"package_id": "WP-005", "title": "Second security review"})
    result = run_engines(_with_packages(data, [*data.packages, duplicate]))
    assert result.status == "needs_review"
    assert result.reason.startswith("coverage ledger: ")
    assert "WP-003 and WP-005 both own nfr.security" in result.reason
    blocks = [i for i in result.outputs["coverage"]["issues"] if i["severity"] == "block"]
    assert [(i["code"], i["coverage_key"]) for i in blocks] == [("duplicate_owner", "nfr.security")]
    assert "estimate" not in result.outputs


@pytest.mark.parametrize("cohort_id", ["isbsg_enh2022", "isbsg_java2021"])
def test_unsuitable_benchmark_cannot_be_selected(cohort_id):
    data = mixed_feature_implementation()
    assert data.estimate.development_type == "new_development"
    result = run_engines(_with_cohort(data, cohort_id))
    assert result.status == "needs_review"
    assert f"benchmark {cohort_id} is not applicable" in result.reason
    decision = result.outputs["benchmarks"]["decision"]
    assert decision["status"] == "needs_review" and decision["selected"] is None


def _independent_check(run) -> CheckInput:
    p50 = Decimal(run.outputs["estimate"]["hours"]["P50"])
    total = (p50 * Decimal("1.05")).quantize(Decimal("0.01"))
    package = WorkPackageInput.model_validate({
        "package_id": "WP-010", "title": "Independent bottom-up", "package_class": "delivery", "method": "bottom_up",
        "rationale": "A second estimator listed the whole job task by task.",
        "alternatives_rejected": [{"method": "analogy", "reason": "no comparable project on record"}],
        "covers": ["delivery.ci_cd"],
        "lines": [{"coverage_key": "delivery.ci_cd", "role": "engineer_qa", "quantity": str(total), "unit": "hour",
                   "hours_per_unit": "1", "basis": JUDGED}]})
    return CheckInput(method="bottom_up", author="Second estimator", authored_independently=True,
                      shared_inputs=["requirements_baseline"], package=package)


def test_independent_check_distinguishable_from_correlated_diagnostic(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_feature_implementation())
    assert run.status == "complete", run.reason
    check = record_check(session, proposal.id, run.id, _independent_check(run), "ui")
    shown = list_checks(session, proposal.id, run.id)
    assert [(c["id"], c["independence"]) for c in shown] == [(str(check.id), "independent")]
    diagnostic = run.outputs["internal"]["correlated_diagnostic"]
    assert diagnostic["independence"] == "correlated_diagnostic"
    assert "not an independent check" in diagnostic["note"]


def test_repeated_lists_reported_as_repeatability(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, mixed_feature_implementation())
    assert run.status == "complete", run.reason
    gate = run.outputs["internal"]["gate"]
    assert gate["meaning"] == GATE_MEANING and "repeatability, not independent validation" in gate["meaning"]
    assert gate["passed"] is True and len(gate["run_sfp"]) == 3
    assert "meaning" not in run.outputs["gate"]  # the client-facing gate block is unchanged
    assert list_checks(session, proposal.id, run.id) == []  # repeated runs never record an independent check


def test_small_job_fallback_labelled():
    result = run_engines(mixed_small_integration())
    assert result.status == "complete", result.reason
    out = result.outputs
    assert out["benchmarks"]["decision"] is None and out["estimate"]["pdr"] is None
    assert out["estimate"]["size_sfp"] == "16.2"
    functional = [p for p in out["packages"] if p["package_class"] == "functional"]
    assert [(p["package_id"], p["method"]) for p in functional] == [("WP-001", "bottom_up")]
    assert functional[0]["evidence_status"] == "judgment"
    assert all(line["evidence_status"] == "judgment" for line in functional[0]["lines"])
    assert {"package_id": "WP-001", "title": "Webhook relay build", "package_class": "functional",
            "method": "bottom_up"} in out["client"]["packages"]


@pytest.mark.parametrize("name", list(LEGACY_PILOTS))
def test_legacy_pilots_unchanged(name):
    result = run_engines(LEGACY_PILOTS[name]())
    assert result.status == "complete", result.reason
    assert "packages" not in result.outputs and "coverage" not in result.outputs
    assert sha256_of(result.outputs) == LEGACY_SHA256[name]


@pytest.mark.parametrize("name", list(MIXED_PILOTS))
def test_client_view_has_no_internal_fields(db, name):
    session, proposal = db
    data = MIXED_PILOTS[name]()
    rates = {"project_management": Decimal("60"), "senior": Decimal("90"), "engineer_qa": Decimal("70"),
             "devops": Decimal("80")}
    result = run_engines(data.model_copy(update={"labor_cost": LaborCostBasis(rates=rates)}))
    assert result.status == "complete", result.reason
    economics = result.outputs["internal"]["economics"]
    assert economics and all(row["status"] == "calculated" for row in economics)  # internal figures exist
    client = json.dumps(result.outputs["client"]).lower()
    for word in INTERNAL_WORDS:
        assert word not in client, f"client view carries {word!r}"

    run = service.create_run(session, proposal.id, data)
    assert run.status == "complete", run.reason
    view = json.dumps(service.client_view(run)).lower()
    for word in INTERNAL_WORDS:
        assert word not in view, f"client view carries {word!r}"
