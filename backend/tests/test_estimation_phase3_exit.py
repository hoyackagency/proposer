"""Phase 3 exit gate (spec 14) and acceptance scenarios (spec 15).

All pilots, quantities, prices and applicability statements in this file are synthetic acceptance inputs. They are not
real pilot data, measured AI efficacy, calibrated uncertainty or evidence of forecast coverage.
"""

import hashlib
import json
import socket
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal as D, localcontext
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import app.estimation.risk.simulation as risk_simulation
from app.core.db import get_session
from app.estimation.ai.adjust import adjusted_hours
from app.estimation.ai.catalog_loader import load_ai_catalog
from app.estimation.ai.mixed import apply_mixed_ai
from app.estimation.ai.schemas import AiApplication, AiScenarioInput
from app.estimation.canonical import sha256_of
from app.estimation.compute import catalog_loader as compute_catalog_loader
from app.estimation.compute.catalog_loader import load_compute_prices
from app.estimation.compute.schemas import ComputeUsage
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import EstimateOptions
from app.estimation.methods.aggregate import assess_mixed_scope
from app.estimation.methods.calculators import package_estimate
from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.economics import row_economics
from app.estimation.methods.packages import CostInputs, LaborCostBasis
from app.estimation.registry import registry
from app.estimation.risk.catalog_loader import load_risk_policy
from app.estimation.risk.schemas import PackageUncertainty, RiskAllocation, RiskModelInput, SharedDriver
from app.estimation.risk.simulation import SIMULATION_CONTEXT, simulate
from app.main import app
from app.models import Client, Proposal
from app.models.engine_run import EngineRun
from app.models.estimation_evidence import EstimationArtifact
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.schemas.planning import PlanningScopeInputs
from app.services import engine_pricing_render as render
from app.services.charts.advisory import specs as advisory_specs
from app.services.company_profile import get_profile, save_profile
from app.services.document_profiles import GOV_BY_ID
from app.services.engine_runs import mixed as mixed_service
from app.services.engine_runs import pipeline as run_pipeline
from app.services.engine_runs import service
from app.services.engine_runs.pipeline import run_engines
from app.services.estimation_evidence import artifacts
from app.services.estimation_evidence.comparisons import ComparisonInput, create_comparison
from app.services.estimation_evidence.findings import evidence_findings
from app.services.estimation_evidence.replay import replay_run, verify_run
from app.services.pricing.planning import price_planning_scope
from app.services.pricing.thunderstaff import compute_pricing
from app.services.proposal_definition import definition_digest
from tests.engine_run_fixtures import offer_view
from tests.fixtures.estimation.pilots import (
    LEGACY_PILOTS,
    MIXED_PILOTS,
    mixed_feature_implementation,
    phase3_ai,
    phase3_full_scope,
    phase3_risk_model,
    snapshot_text,
    tiny_integration,
)
from tests.test_estimation_phase2_exit import LEGACY_SHA256
from tests.test_mixed_ai import ai_input, application, bottom_up, hand_sfp, target

COMPUTE_FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "compute" / "prices.yaml"
HISTORICAL_RUN_FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "legacy" / "pre_phase3_mixed_run.json"
PRE_PHASE3_STANDARD = {
    "row_id": "R2@30",
    "billed_hours": "1528.905",
    "fee": "267558.38",
    "milestone_amounts": {"M1": "100768.50", "M2": "112840.88", "M3": "53949.00"},
}
PRE_PHASE3_GOV = [
    {"Item": "M1", "Description": "Accounts; Ordering", "Period / option": "Base scope",
     "Quantity / unit": "1 milestone", "Rate / unit price": "$100,768.50", "Amount": "$100,768.50",
     "Assumptions": "548.4 estimated hours"},
    {"Item": "M2", "Description": "Catalog; Administration", "Period / option": "Base scope",
     "Quantity / unit": "1 milestone", "Rate / unit price": "$112,840.88", "Amount": "$112,840.88",
     "Assumptions": "614.1 estimated hours"},
    {"Item": "M3", "Description": "Payments", "Period / option": "Base scope",
     "Quantity / unit": "1 milestone", "Rate / unit price": "$53,949.00", "Amount": "$53,949.00",
     "Assumptions": "293.6 estimated hours"},
]
FORBIDDEN_CLIENT_KEYS = {
    "internal", "economics", "economics_note", "correlated_diagnostic", "compute", "compute_total",
    "compute_currency", "labor", "labor_cost", "labor_cost_rates", "cost", "delivery_cost", "external_total",
    "allowances_total", "sell_unit", "margin", "markup", "rates", "by_role", "price_per_unit", "price_id",
    "price_version", "provider", "catalog_version", "price_basis", "billing_role", "bundle_id", "usage_id",
    "known_subtotal", "display_known_subtotal", "allowance", "display_allowance", "display_amount",
    "display_total", "usage", "model", "effective_from", "effective_to", "reasons",
    "formulas", "rows", "role_capacity_short", "role_hours",
}
PHASE2_SHA256 = {
    "mixed_small_integration": "74dbd20819747973c18481737b5c7d95ddd9e943fe25502864f1b70add21e2c7",
    "mixed_legacy_modernization": "e9eb54ef8c5495cbbb4ecf7569bc0e30d284192e7b07057e713e65a59a62291b",
    "mixed_feature_implementation": "1868065682703223d29bab477f8b75cc5ee5e7be388f4fde245c06feedca788d",
}
RATES = {"project_management": D(60), "senior": D(90), "engineer_qa": D(65), "devops": D(75)}
MCP = {"X-Proposer-Channel": "mcp"}
OWNER_EXCEPTION = "Owner explicitly accepted this disclosed synthetic scenario for route acceptance testing."


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def closed(*args, **kwargs):
        raise AssertionError("Phase 3 estimation, comparison or replay touched the network")

    monkeypatch.setattr(socket.socket, "connect", closed)


@pytest.fixture
def env(monkeypatch):
    real_loader = compute_catalog_loader.load_compute_prices
    monkeypatch.setattr(
        compute_catalog_loader,
        "load_compute_prices",
        lambda paths=None: load_compute_prices([COMPUTE_FIXTURE]) if paths is None else real_loader(paths),
    )
    monkeypatch.setattr(artifacts, "compute_catalog_paths", lambda: [COMPUTE_FIXTURE])
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        save_profile(session, get_profile(session).model_copy(update={
            "labor_cost_rates": {role: int(rate) for role, rate in RATES.items()},
        }))
        client = Client(company_name="Synthetic Phase 3 Acceptance Co")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Synthetic Phase 3 full-scope acceptance pilot")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        app.dependency_overrides[get_session] = lambda: session
        try:
            yield SimpleNamespace(
                session=session,
                proposal=proposal,
                http=TestClient(app),
                base=f"/api/v1/proposals/{proposal.id}",
            )
        finally:
            app.dependency_overrides.clear()


def catalog():
    loaded = load_compute_prices([COMPUTE_FIXTURE])
    assert loaded.version == "compute-prices.synthetic.v1"
    return loaded


def calculate(data):
    result = run_engines(data, compute_prices=catalog())
    assert result.status == "complete", result.reason
    assert result.trace_error is None
    return result


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def priced_row(run):
    outputs = run.get("outputs", run)
    return next(row for row in outputs["client"]["menu"] if row["priced"])


def assert_client_disclosure(value):
    if isinstance(value, dict):
        for key, nested in value.items():
            assert key not in FORBIDDEN_CLIENT_KEYS, f"client disclosure contains {key}"
            assert_client_disclosure(nested)
    elif isinstance(value, list):
        for nested in value:
            assert_client_disclosure(nested)
    text = json.dumps(value).lower()
    for forbidden in ("cost", "margin", "markup", "labor", "economics", "compute", "synthetic-provider",
                      "price_per_unit", "bundle_id"):
        assert forbidden not in text


def assert_metric(metric, before, after, unit):
    assert metric["status"] == "calculated" and metric["unit"] == unit
    assert D(metric["before"]) == D(before)
    assert D(metric["after"]) == D(after)
    assert D(metric["delta"]) == D(after) - D(before)


def bound_run(env, data=None):
    data = data or phase3_full_scope()
    text = snapshot_text(data)
    snapshot = ProposalDefinitionSnapshot(
        proposal_id=env.proposal.id,
        text=text,
        manifest_json="[]",
        definition_hash=definition_digest(text, []),
    )
    env.session.add(snapshot)
    env.session.commit()
    baseline = ok(env.http.post(f"{env.base}/estimate-baselines", json={
        "purpose": "budget",
        "maturity": "apd",
        "validity_conditions": "Synthetic acceptance only",
        "owner": "Synthetic reviewer",
        "boundary": "Synthetic full-scope application",
        "definition_snapshot_id": str(snapshot.id),
        "requirements": [item.model_dump(mode="json") for item in data.requirements],
    }), 201)
    reviewed = ok(env.http.post(
        f"{env.base}/estimate-baselines/{baseline['id']}/review",
        json={"expected_version": baseline["version"]},
    ))
    frozen = ok(env.http.post(
        f"{env.base}/estimate-baselines/{baseline['id']}/freeze",
        json={"expected_sha256": reviewed["preview_sha256"]},
    ))
    payload = data.model_dump(mode="json")
    payload["baseline_id"] = frozen["id"]
    run = ok(env.http.post(f"{env.base}/engine-runs", json=payload), 201)
    assert run["status"] == "complete", run["reason"]
    assert run["baseline_id"] == frozen["id"]
    return run


def bottom_up_case(hours=("60", "40")):
    data = tiny_integration()
    package = bottom_up(hours=hours)
    scope = assess_mixed_scope(
        [item.requirement for item in data.requirements],
        data.runs[0],
        [package],
        [],
        "software_implementation",
        registry(),
        load_catalog(),
        EstimateOptions(priced_state="apd"),
    )
    return scope, (package_estimate(package),)


def covariance(xs, ys):
    mean_x = sum(xs, D(0)) / len(xs)
    mean_y = sum(ys, D(0)) / len(ys)
    return sum(((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)), D(0)) / len(xs)


def test_full_scope_frozen_baseline_run_calculations_findings_replay_and_offer_routes(env):
    run = bound_run(env)
    out = run["outputs"]
    assert run["versions"]["scenario_engine"] == "airisk-1"
    assert run["versions"]["methods_engine"] == "mm-1"
    methods = {package["package_id"]: package["method"] for package in out["packages"]}
    assert methods == {"WP-001": "sfp_parametric", "WP-002": "bottom_up",
                       "WP-003": "expert_judgment", "WP-004": "bottom_up"}
    oversight = next(package for package in out["packages"] if package["package_id"] == "WP-004")
    assert {line["coverage_key"] for line in oversight["lines"]} == {
        "ai_oversight.orchestration", "ai_oversight.review", "ai_oversight.rework",
    }
    assert out["risk"]["seed"] == 20261108 and out["risk"]["trials"] == 10000
    assert out["risk"]["converged"] is True
    assert out["uncertainty"]["measured_coverage"] == "not_assessed"
    assert out["uncertainty"]["calibration"] == "not_validated"

    calculations = ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/calculations?limit=1"))
    assert calculations["trace_status"] == "recorded" and calculations["reconciliation"] == []
    findings = ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/findings"))["findings"]
    by_code = {finding["code"]: finding for finding in findings}
    assert by_code["ai_scenario_only"]["severity"] == "warn"
    assert by_code["benchmark_ai_inclusion_unknown"]["severity"] == "warn"
    assert by_code["ai_oversight_package"]["ids"] == ["WP-004"]
    assert not [finding for finding in findings if finding["severity"] == "block"]
    assert ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/verify"))["status"] == "intact"
    replayed = ok(env.http.post(f"{env.base}/engine-runs/{run['id']}/replay"))
    assert replayed["status"] == "reproduced"
    assert replayed["recorded_sha256"] == replayed["replayed_sha256"] == run["outputs_sha256"]

    row = priced_row(run)
    assert row["selectable"] is False
    assert ok(env.http.post(f"{env.base}/engine-runs/{run['id']}/adopt"))["adopted"] is True
    refused = env.http.put(f"{env.base}/engine-offer", json={"run_id": run["id"], "row_id": row["row_id"]})
    assert refused.status_code == 409 and "needs owner review" in refused.text
    offer = ok(env.http.put(f"{env.base}/engine-offer", headers=MCP, json={
        "run_id": run["id"], "row_id": row["row_id"], "exception_reason": OWNER_EXCEPTION,
    }))
    assert offer["exception"]["channel"] == "mcp" and offer["exception"]["reason"] == OWNER_EXCEPTION
    client_view = ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/client-view"))
    assert_client_disclosure(client_view)


def test_no_uplift_variant_is_the_unadjusted_baseline_before_allowances():
    scope, baseline, packages = hand_sfp()
    unadjusted = apply_mixed_ai(scope, baseline, packages, ai_input([]), load_ai_catalog())
    assert baseline.base == D(100) and baseline.ai_hours == 0
    assert all(item.ai_r == 0 for item in baseline.items)
    assert unadjusted.sfp_estimate is baseline and unadjusted.details == ()

    no_uplift = calculate(phase3_full_scope("no_uplift"))
    empty = calculate(phase3_full_scope("no_uplift").model_copy(update={"ai": AiScenarioInput()}))
    assert no_uplift.outputs["estimate"]["base_hours"] == empty.outputs["estimate"]["base_hours"]
    assert no_uplift.outputs["estimate"]["hours"] == empty.outputs["estimate"]["hours"]
    assert no_uplift.outputs["risk"]["totals"] == empty.outputs["risk"]["totals"]
    for adjustment in no_uplift.outputs["ai"]["adjustments"]:
        assert D(adjustment["baseline_eligible"]) > 0
        assert D(adjustment["adjustment"]) == 0
        assert adjustment["adjusted_eligible"] == adjustment["baseline_eligible"]
        assert D(adjustment["savings"]) == D(adjustment["added"]) == 0


def test_slowdown_increases_effort_without_clamping_the_signed_loss():
    scope, packages = bottom_up_case(("40", "60"))
    result = apply_mixed_ai(
        scope,
        None,
        packages,
        ai_input([application([target("build", r_id=None)], effect="0.5")]),
        load_ai_catalog(),
    )
    assert result.package_estimates[0].base_hours == D(140)
    assert [line.hours for line in result.package_estimates[0].lines] == [D(80), D(60)]
    assert result.details[0]["adjustment"] == "40"
    assert result.details[0]["added"] == "40" and result.details[0]["savings"] == "-40"


def test_ai_inclusive_benchmark_blocks_duplicate_gain_without_separate_evidence():
    scope, baseline, packages = hand_sfp()
    included = replace(scope, benchmark_cohort=replace(scope.benchmark_cohort, ai_inclusion="included"))
    with pytest.raises(EstimationError, match="already AI-inclusive") as caught:
        apply_mixed_ai(
            included, baseline, packages,
            ai_input([application([target("build")])]), load_ai_catalog(),
        )
    assert caught.value.status == "needs_review"
    separate = apply_mixed_ai(
        included,
        baseline,
        packages,
        ai_input([application([target("build")], incremental_evidence="Separate synthetic comparative measurement")]),
        load_ai_catalog(),
    )
    assert separate.sfp_estimate.base < baseline.base


def test_exact_three_times_on_sixty_eligible_of_one_hundred_is_sixty_before_allowances():
    scope, baseline, packages = hand_sfp()
    sfp = apply_mixed_ai(
        scope,
        baseline,
        packages,
        ai_input([application([target(activity) for activity in ("specify", "design", "build")], effect="3")]),
        load_ai_catalog(),
    )
    assert baseline.base == D(100) and sfp.sfp_estimate.base == D(60)
    assert sfp.sfp_estimate.ai_hours == D(40)

    bottom_scope, bottom_packages = bottom_up_case()
    bottom = apply_mixed_ai(
        bottom_scope,
        None,
        bottom_packages,
        ai_input([application([target("build", r_id=None)], effect="3")]),
        load_ai_catalog(),
    )
    assert bottom_packages[0].base_hours == D(100)
    assert bottom.package_estimates[0].base_hours == D(60)
    assert [line.hours for line in bottom.package_estimates[0].lines] == [D(20), D(40)]


@pytest.mark.parametrize("variant,assumption_id,effect", [("base", "hypothesis.2x", "2"), ("upside", "hypothesis.5x", "5")])
def test_two_x_and_five_x_exact_adjustments_and_scenario_labels(variant, assumption_id, effect):
    factor = D(effect)
    scope, baseline, packages = hand_sfp()
    pure = apply_mixed_ai(
        scope,
        baseline,
        packages,
        ai_input([application([target(activity) for activity in ("specify", "design", "build")], effect=factor)]),
        load_ai_catalog(),
    )
    assert pure.sfp_estimate.base == D(40) + D(60) / factor
    assert pure.sfp_estimate.base - baseline.base == D(60) / factor - D(60)
    assert pure.sfp_estimate.ai_hours == D(60) - D(60) / factor

    no_uplift = calculate(phase3_full_scope("no_uplift").model_copy(update={"risk_model": None, "compute": []}))
    data = phase3_full_scope(variant).model_copy(update={"risk_model": None, "compute": []})
    out = calculate(data).outputs
    for before in no_uplift.outputs["ai"]["adjustments"]:
        eligible = D(before["baseline_eligible"])
        adjusted = eligible / factor
        adjustment = adjusted - eligible
        actual = next(item for item in out["ai"]["adjustments"]
                      if item["target"] == before["target"]
                      and item["baseline_eligible"] == before["baseline_eligible"])
        assert D(actual["adjusted_eligible"]) == adjusted
        assert D(actual["adjustment"]) == adjustment
        assert D(actual["resultant"]) == adjusted + D(before["unaffected"])
        assert D(actual["savings"]) == -adjustment

    application_input = phase3_ai(variant).applications[0]
    assert data.ai.applications[0] == application_input
    assert (application_input.assumption_id, application_input.effect) == (assumption_id, factor)
    assert out["ai"]["use_status"] == out["client"]["use_status"] == "scenario_only"
    assert out["uncertainty"]["modeled_percentile"] == 70
    assert out["uncertainty"]["scenario_range"] == out["estimate"]["hours"]
    assert out["uncertainty"]["measured_coverage"] == "not_assessed"
    assert out["client"]["percentile_label"] == "modeled P70"
    assert "confidence" not in json.dumps(out["client"]).lower()
    assert all(not row["selectable"] for row in out["client"]["menu"] if row["priced"])


@pytest.mark.parametrize("effect", ["0", "-1", "NaN", "Infinity"])
def test_invalid_ai_factors_fail_instead_of_becoming_uplift(effect):
    with pytest.raises(ValidationError):
        AiApplication.model_validate(application([target("build")]).model_dump(mode="python") | {"effect": D(effect)})
    with pytest.raises(EstimationError):
        adjusted_hours(D(60), "throughput_multiplier", D(effect))


def test_one_shared_event_and_one_allowance_are_not_duplicate_contingency():
    model = phase3_risk_model(trials=10)
    fixed = [PackageUncertainty(
        package_id=f"WP-{index:03d}", distribution="point_mass",
        rationale="Fixed synthetic arithmetic package", basis=model.packages[0].basis,
    ) for index in (1, 2)]
    event = model.events[0].model_copy(update={
        "probability": D(1), "low_hours": D(12), "mode_hours": D(12), "high_hours": D(12),
    })
    allowance = model.allowances[0].model_copy(update={
        "hours": D(4),
        "allocations": [RiskAllocation(package_id="WP-001", share=D("0.5")),
                        RiskAllocation(package_id="WP-002", share=D("0.5"))],
    })
    model = model.model_copy(update={"packages": fixed, "drivers": [], "events": [event], "allowances": [allowance]})
    result = simulate(
        {"WP-001": D(100), "WP-002": D(200)},
        {"WP-001": "WP-001", "WP-002": "WP-002"},
        model,
        load_risk_policy(),
    )
    assert result.line_samples == {"WP-001": [D(105)] * 10, "WP-002": [D(211)] * 10}
    assert result.total_samples == [D(316)] * 10
    assert result.totals == {50: D(316), 70: D(316), 80: D(316)}

    duplicate = model.model_dump(mode="python")
    duplicate["allowances"][0]["risk_ids"] = ["RSK-SHARED-001"]
    with pytest.raises(ValidationError, match="duplicate contingency"):
        RiskModelInput.model_validate(duplicate)


def test_deterministic_correlated_aggregate_has_independent_totals_p80s_weights_and_exact_correlation(monkeypatch):
    shared = [D(1), D(-1), D(1), D(-1), D(1), D(-1), D(1), D(-1), D(0), D(0)]
    independent_one = [D(1), D(1), D(-1), D(-1), D(1), D(1), D(-1), D(-1), D(0), D(0)]
    independent_two = [D("1.4"), D("0.2"), D("0.2"), D("1.4"),
                       D("-1.4"), D("-0.2"), D("-0.2"), D("-1.4"), D(0), D(0)]
    normals_one = [D("0.8") * driver + D("0.6") * independent
                   for driver, independent in zip(shared, independent_one)]
    normals_two = [D("0.8") * driver + D("0.6") * independent
                   for driver, independent in zip(shared, independent_two)]
    assert covariance(normals_one, normals_one) == covariance(normals_two, normals_two) == D("0.8")
    assert covariance(normals_one, normals_two) == D("0.512")
    correlation = covariance(normals_one, normals_two) / (
        covariance(normals_one, normals_one) * covariance(normals_two, normals_two)
    ).sqrt()
    assert correlation == D("0.64")

    draws = iter(value for trial in zip(shared, independent_one, independent_two) for value in trial)
    monkeypatch.setattr(risk_simulation, "inverse_normal_cdf", lambda _uniform: next(draws))
    monkeypatch.setattr(risk_simulation, "_split_sigmas", lambda _p10, _p90: (D(1), D(1)))
    basis = phase3_risk_model().packages[0].basis
    model = RiskModelInput(
        trials=10,
        seed=7,
        packages=[PackageUncertainty(
            package_id=package_id, distribution="split_lognormal", p10=D("0.8"), p90=D("1.25"),
            basis=basis, driver_id="shared", loading=D("0.8"),
        ) for package_id in ("WP-001", "WP-002")],
        drivers=[SharedDriver(driver_id="shared", title="Controlled latent factor")],
    )
    result = simulate(
        {"WP-001": D(100), "WP-002": D(200)},
        {"WP-001": "WP-001", "WP-002": "WP-002"},
        model,
        load_risk_policy(),
    )

    def expected_p80(values):
        ordered = sorted(values)
        assert len(ordered) == 10
        return ordered[7] + (ordered[8] - ordered[7]) * D("0.2")

    with localcontext(SIMULATION_CONTEXT):
        expected_one = [(D(100) * normal.exp()) * D(100) / D(100) for normal in normals_one]
        expected_two = [(D(200) * normal.exp()) * D(200) / D(200) for normal in normals_two]
        expected_totals = [one + two for one, two in zip(expected_one, expected_two)]
        expected_aggregate_p80 = expected_p80(expected_totals)
        expected_package_p80s = [expected_p80(expected_one), expected_p80(expected_two)]
        total_variance = covariance(expected_totals, expected_totals)
        first_weight = covariance(expected_one, expected_totals) / total_variance
        expected_weights = {"WP-001": first_weight, "WP-002": D(1) - first_weight}
    assert result.line_samples == {"WP-001": expected_one, "WP-002": expected_two}
    assert result.total_samples == expected_totals
    assert result.totals[80] == expected_aggregate_p80
    assert result.totals[80] != sum(expected_package_p80s, D(0))
    assert result.allocation_weights == expected_weights
    assert sum(result.allocation_weights.values(), D(0)) == 1


def test_seed_replay_changed_seed_and_convergence_are_visible():
    model = phase3_risk_model(trials=1000)
    bases = {f"WP-{index:03d}": D(100) for index in range(1, 5)}
    lines = {package_id: package_id for package_id in bases}
    first = simulate(bases, lines, model, load_risk_policy())
    assert first == simulate(bases, lines, model, load_risk_policy())
    changed = simulate(bases, lines, model.model_copy(update={"seed": model.seed + 1}), load_risk_policy())
    assert first.total_samples != changed.total_samples and first.totals != changed.totals
    assert first.algorithm == "splitmix64-acklam-v1" and first.seed == model.seed
    assert set(first.batch_statistics) == {50, 70, 80}
    assert all(len(statistics["batch_quantiles"]) == 10 for statistics in first.batch_statistics.values())

    short = simulate(bases, lines, model.model_copy(update={"trials": 10}), load_risk_policy())
    assert short.converged is False and short.use_status == "scenario_only"
    assert "simulation_not_converged" in short.warnings


def test_p50_p70_p80_drive_quote_schedule_and_economics():
    outputs = {}
    for percentile in (50, 70, 80):
        data = phase3_full_scope(quote_percentile=percentile).model_copy(update={"labor_cost": LaborCostBasis(rates=RATES)})
        out = calculate(data).outputs
        outputs[percentile] = out
        selected = D(out["estimate"]["hours"][f"P{percentile}"])
        assert out["client"]["priced_percentile"] == percentile
        assert out["client"]["percentile_label"] == f"modeled P{percentile}"
        assert sum((D(row["hours"]) for row in out["client"]["requirements"]), D(0)) == selected
        assert sum((D(row["hours"]) for row in out["client"]["milestones"]), D(0)) == selected
        assert out["schedule"]["percentile"] == percentile
        row = priced_row(out)
        economics = next(item for item in out["internal"]["economics"] if item["row_id"] == row["row_id"])
        assert economics["priced_percentile"] == percentile and D(economics["price"]) == D(row["fee"])
    rows = {percentile: priced_row(out) for percentile, out in outputs.items()}
    assert D(rows[50]["billed_hours"]) < D(rows[70]["billed_hours"]) < D(rows[80]["billed_hours"])
    assert D(rows[50]["fee"]) < D(rows[70]["fee"]) < D(rows[80]["fee"])
    assert rows[50]["end_date"] <= rows[70]["end_date"] <= rows[80]["end_date"]


def test_sensitivity_route_preserves_base_and_offer_with_typed_deltas_and_non_offerable_scenario(env):
    base = bound_run(env)
    row = priced_row(base)
    ok(env.http.post(f"{env.base}/engine-runs/{base['id']}/adopt"))
    original_offer = ok(env.http.put(f"{env.base}/engine-offer", headers=MCP, json={
        "run_id": base["id"], "row_id": row["row_id"], "exception_reason": OWNER_EXCEPTION,
    }))
    before_comparison = ok(env.http.get(f"{env.base}/engine-runs/{base['id']}"))
    original = {key: before_comparison[key] for key in (
        "inputs", "outputs", "versions", "inputs_sha256", "outputs_sha256", "artifacts_sha256", "adopted",
    )}
    comparison = ok(env.http.post(f"{env.base}/estimate-comparisons", headers=MCP, json={
        "base_run_id": base["id"], "row_id": row["row_id"],
        "driver": {"kind": "package_hours_multiplier", "package_id": "WP-002", "multiplier": "1.25"},
    }), 201)
    scenario_id = comparison["scenario_run_id"]
    unchanged = ok(env.http.get(f"{env.base}/engine-runs/{base['id']}"))
    assert {key: unchanged[key] for key in original} == original
    assert ok(env.http.get(f"{env.base}/engine-offer"))["offer"] == original_offer
    assert ok(env.http.get(f"{env.base}/estimate-comparisons")) == [comparison]
    assert ok(env.http.get(f"{env.base}/estimate-comparisons/{comparison['id']}")) == comparison

    delta = comparison["delta"]
    assert delta["quote_percentile"] == 70 and delta["use_status"] == "scenario_only"
    scenario = ok(env.http.get(f"{env.base}/engine-runs/{scenario_id}"))
    assert scenario["outputs"]["scenario"]["use_status"] == "scenario_only"
    base_row = next(item for item in unchanged["outputs"]["client"]["menu"] if item["row_id"] == row["row_id"])
    scenario_row = next(item for item in scenario["outputs"]["client"]["menu"] if item["row_id"] == row["row_id"])
    base_economics = next(item for item in unchanged["outputs"]["internal"]["economics"]
                          if item["row_id"] == row["row_id"])
    scenario_economics = next(item for item in scenario["outputs"]["internal"]["economics"]
                              if item["row_id"] == row["row_id"])
    assert_metric(delta["effort"], base_row["billed_hours"], scenario_row["billed_hours"], "person_hours")
    assert_metric(delta["schedule"]["elapsed_weeks"], base_row["elapsed_weeks"], scenario_row["elapsed_weeks"], "weeks")
    assert_metric(delta["internal_delivery_cost"], base_economics["delivery_cost"],
                  scenario_economics["delivery_cost"], "USD")
    assert_metric(delta["selling_price"], base_row["fee"], scenario_row["fee"], "USD")
    end_date = delta["schedule"]["end_date"]
    assert end_date["status"] == "calculated" and end_date["unit"] == "calendar_days"
    assert end_date["before"] == base_row["end_date"] and end_date["after"] == scenario_row["end_date"]
    assert D(end_date["delta"]) == (
        date.fromisoformat(scenario_row["end_date"]) - date.fromisoformat(base_row["end_date"])
    ).days
    assert D(delta["effort"]["delta"]) > 0
    assert D(delta["internal_delivery_cost"]["delta"]) > 0 and D(delta["selling_price"]["delta"]) > 0

    base_packages = {package["package_id"]: package for package in unchanged["outputs"]["packages"]}
    scenario_packages = {package["package_id"]: package for package in scenario["outputs"]["packages"]}
    assert D(scenario_packages["WP-002"]["base_hours"]) == D(base_packages["WP-002"]["base_hours"]) * D("1.25")
    for package_id in ("WP-001", "WP-003", "WP-004"):
        assert scenario_packages[package_id]["base_hours"] == base_packages[package_id]["base_hours"]
    calculations = ok(env.http.get(f"{env.base}/engine-runs/{scenario_id}/calculations?limit=1"))
    assert calculations["reconciliation"] == []
    findings = ok(env.http.get(f"{env.base}/engine-runs/{scenario_id}/findings"))["findings"]
    assert "sensitivity_scenario_only" in {finding["code"] for finding in findings}
    assert env.http.post(f"{env.base}/engine-runs/{scenario_id}/adopt").status_code == 409
    refused = env.http.put(f"{env.base}/engine-offer", json={
        "run_id": scenario_id, "row_id": row["row_id"], "exception_reason": OWNER_EXCEPTION,
    })
    assert refused.status_code == 409 and "cannot be adopted or offered" in refused.text
    replayed = ok(env.http.post(f"{env.base}/engine-runs/{scenario_id}/replay"))
    assert replayed["status"] == "reproduced" and replayed["replayed_sha256"] == scenario["outputs_sha256"]


def test_staffing_and_wait_pressure_change_schedule_without_fabricating_effort(env):
    data = phase3_full_scope()
    packages = [package.model_copy(update={"depends_on": ["WP-001"]})
                if package.package_id == "WP-002" else package for package in data.packages]
    base = service.create_run(env.session, env.proposal.id, data.model_copy(update={"packages": packages}))
    assert base.status == "complete", base.reason
    row_id = priced_row(base.outputs)["row_id"]
    before = base.outputs_json
    drivers = [
        {"kind": "role_availability", "role": "devops", "hours_per_week": "1"},
        {"kind": "package_wait_weeks", "package_id": "WP-002", "wait_weeks": "30"},
    ]
    for driver in drivers:
        comparison = create_comparison(
            env.session,
            env.proposal.id,
            ComparisonInput(base_run_id=base.id, row_id=row_id, driver=driver),
        )
        delta = json.loads(comparison.delta_json)
        assert D(delta["effort"]["delta"]) == 0
        assert D(delta["selling_price"]["delta"]) == 0
        assert D(delta["schedule"]["elapsed_weeks"]["delta"]) > 0
        assert D(delta["schedule"]["end_date"]["delta"]) > 0
        scenario = service.get_run(env.session, env.proposal.id, comparison.scenario_run_id)
        assert scenario.outputs["estimate"]["hours"] == base.outputs["estimate"]["hours"]
        if driver["kind"] == "role_availability":
            assert scenario.inputs["capacity"]["role_availability"] == {"devops": "1"}
            internal = next(row for row in scenario.outputs["internal"]["rows"] if row["row_id"] == row_id)
            assert internal["role_capacity_short"] == ["devops"]
        else:
            assert scenario.inputs["packages"][1]["wait_weeks"] == "30"
            assert scenario.outputs["schedule"]["waits"] == {"WP-002": "30"}
    env.session.expire_all()
    assert service.get_run(env.session, env.proposal.id, base.id).outputs_json == before


def test_synthetic_cached_output_retry_tool_and_all_usage_charges_reconcile():
    data = phase3_full_scope().model_copy(update={"labor_cost": LaborCostBasis(rates=RATES)})
    out = calculate(data).outputs
    budgets = {budget["purpose"]: budget for budget in out["internal"]["compute"]}
    assert set(budgets) == {"proposal", "implementation", "operation"}
    implementation = budgets["implementation"]
    amounts = {line["usage_id"].rsplit(".", 1)[1]: D(line["amount"]) for line in implementation["lines"]}
    assert amounts == {
        "input": D("2.50"), "output": D("1.25"), "cached": D("0.50"), "calls": D("0.50"),
        "retries": D("0.075"), "tools": D("0.60"), "gpu": D("2.625"),
        "storage": D("0.24"), "egress": D("0.72"),
    }
    assert D(implementation["known_subtotal"]) == D("9.01")
    assert D(implementation["allowance"]) == D("1.005")
    assert D(implementation["total"]) == D("10.015")
    assert implementation["display_total"] == "10.02"
    assert budgets["proposal"]["display_total"] == "2.50"
    assert budgets["operation"]["display_total"] == "0.72"

    expected_economics = {
        "R1@30": {"labor": D("76532.66"), "delivery": D("76542.68")},
        "R2@30": {"labor": D("80359.30"), "delivery": D("80369.31")},
        "R3@30": {"labor": D("84185.93"), "delivery": D("84195.94")},
    }
    assert {row["row_id"] for row in out["internal"]["economics"]} == set(expected_economics)
    for economics in out["internal"]["economics"]:
        assert economics["status"] == "calculated"
        expected = expected_economics[economics["row_id"]]
        assert D(economics["labor"]["total"]) == expected["labor"]
        assert D(economics["delivery_cost"]) == expected["delivery"]
        price = D(economics["price"])
        cost = D(economics["delivery_cost"])
        client_row = next(row for row in out["client"]["menu"] if row["row_id"] == economics["row_id"])
        assert price == D(client_row["fee"])
        assert D(economics["sell_unit"]) == (price / D(client_row["billed_hours"])).quantize(D("0.01"))
        assert D(economics["compute_total"]) == D(implementation["display_total"]) == D("10.02")
        assert D(economics["margin"]) == ((price - cost) / price).quantize(D("0.0001"))
        assert D(economics["markup"]) == ((price - cost) / cost).quantize(D("0.0001"))
    assert_client_disclosure(out["client"])


def test_exact_hand_calculated_internal_economics_reference():
    economics = row_economics(
        {"project_management": D(0), "senior": D(10), "engineer_qa": D(30), "devops": D(0)},
        D(50),
        D(5000),
        D(100),
        {"senior": D(80), "engineer_qa": D(50)},
        CostInputs.model_validate({"external": [{
            "label": "Synthetic licences", "amount": "125", "basis": {"status": "judgment", "note": "Synthetic quote"},
        }]}),
    )
    assert economics["labor"] == {
        "by_role": {
            "senior": {"hours": "12.50", "rate": "80.00", "cost": "1000.00"},
            "engineer_qa": {"hours": "37.50", "rate": "50.00", "cost": "1875.00"},
        },
        "total": "2875.00",
    }
    assert economics["external_total"] == "125.00" and economics["allowances_total"] == "0.00"
    assert economics["delivery_cost"] == "3000.00"
    assert economics["price"] == "5000.00" and economics["sell_unit"] == "100.00"
    assert economics["margin"] == "0.4000" and economics["markup"] == "0.6667"
    assert economics["status"] == "calculated" and economics["reason"] is None


def test_missing_compute_is_unknown_and_never_invents_zero_cost_or_margin(env):
    data = phase3_full_scope()
    implementation = next(budget for budget in data.compute if budget.purpose == "implementation")
    implementation.usage.append(ComputeUsage(
        usage_id="implementation.unknown-tools",
        kind="tool_calls",
        quantity=None,
        unit="tool_call",
        price_id="synthetic.tool",
        basis="Synthetic unknown tool volume",
    ))
    run = service.create_run(env.session, env.proposal.id, data)
    assert run.status == "complete", run.reason
    implementation_out = next(budget for budget in run.outputs["internal"]["compute"]
                              if budget["purpose"] == "implementation")
    assert D(implementation_out["known_subtotal"]) == D("9.01")
    assert implementation_out["total"] is None and implementation_out["status"] == "not_calculated"
    assert any("unknown-tools: quantity is unknown" in reason for reason in implementation_out["reasons"])
    for economics in run.outputs["internal"]["economics"]:
        assert economics["status"] == "not_calculated"
        assert economics["delivery_cost"] is None
        assert economics["margin"] is None and economics["markup"] is None
        assert D(economics["labor"]["total"]) > 0
        assert "implementation compute is not calculated" in economics["reason"]
    findings = {finding.code: finding for finding in evidence_findings(env.session, run)}
    assert findings["compute_not_calculated"].severity == "info"
    assert findings["compute_not_calculated"].ids == ["implementation"]
    assert not [finding for finding in findings.values() if finding.severity == "block"]


def test_phase1_phase2_output_hashes_and_historical_p70_replay_are_unchanged(env):
    for name, build in LEGACY_PILOTS.items():
        result = run_engines(build())
        assert result.status == "complete", result.reason
        assert sha256_of(result.outputs) == LEGACY_SHA256[name]
    for name, build in MIXED_PILOTS.items():
        result = run_engines(build())
        assert result.status == "complete", result.reason
        assert sha256_of(result.outputs) == PHASE2_SHA256[name]
        assert not {"ai", "uncertainty", "risk"} & set(result.outputs)

    historical = service.create_run(env.session, env.proposal.id, mixed_feature_implementation())
    assert historical.status == "complete", historical.reason
    assert historical.inputs.get("quote_policy") is None
    assert historical.outputs["client"]["priced_percentile"] == 70
    assert "quote_percentile" not in historical.outputs["estimate"]
    assert "scenario_engine" not in json.loads(historical.versions_json)
    replayed = replay_run(env.session, env.proposal.id, historical.id)
    assert replayed.status == "reproduced"
    assert replayed.recorded_sha256 == replayed.replayed_sha256 == historical.outputs_sha256


def test_static_pre_phase3_run_replays_from_raw_archived_artifacts_only(env, monkeypatch):
    payload = json.loads(HISTORICAL_RUN_FIXTURE.read_text(encoding="utf-8"))
    assert payload["captured_from_commit"] == "3ffd375b015f4505c8056bf72507ea592bc75eb4"
    record = payload["run"]
    assert record["inputs_sha256"] == "6e46ddbda14f187d181f93600c18363c0540ed32b9a33ebeec84973ebb51e659"
    assert record["outputs_sha256"] == "1868065682703223d29bab477f8b75cc5ee5e7be388f4fde245c06feedca788d"
    assert record["artifacts_sha256"] == "478a0d7def4be3cb49c4ba2563f7f25e06be2230f1e9c3dc529d2ef760213a69"
    assert record["versions"] == {
        "engine": "ws3a-1", "plan": "v1.4", "constants_sha256":
            "31a2257c5a5322ed66d77ee3a8f673f2bfd87c4bd0a2d9f8f2dd19bd0f93560b",
        "methods_engine": "mm-1", "methods_catalog": "methods.v1+coverage.v1+cohorts.v1+conversions.v1",
    }
    assert record["outputs"]["client"]["priced_percentile"] == 70
    assert "scenario_engine" not in record["versions"] and "quote_policy" not in record["inputs"]
    for artifact in payload["artifacts"]:
        assert hashlib.sha256(artifact["content"].encode("utf-8")).hexdigest() == artifact["sha256"]
        env.session.add(EstimationArtifact(
            sha256=artifact["sha256"], name=artifact["name"], content=artifact["content"].encode("utf-8"),
        ))
    run = EngineRun(
        id=UUID(record["id"]),
        proposal_id=env.proposal.id,
        created_at=datetime.fromisoformat(record["created_at"]),
        created_by=record["created_by"],
        status=record["status"],
        reason=record["reason"],
        inputs_json=json.dumps(record["inputs"], sort_keys=True),
        outputs_json=json.dumps(record["outputs"], sort_keys=True),
        versions_json=json.dumps(record["versions"], sort_keys=True),
        adopted=record["adopted"],
        baseline_id=record["baseline_id"],
        schema_version=record["schema_version"],
        inputs_sha256=record["inputs_sha256"],
        outputs_sha256=record["outputs_sha256"],
        artifacts_json=json.dumps(record["artifact_manifest"], sort_keys=True),
        artifacts_sha256=record["artifacts_sha256"],
        legacy_evidence_status=record["legacy_evidence_status"],
    )
    env.session.add(run)
    env.session.commit()
    assert verify_run(run).status == "intact"

    def forbidden(*args, **kwargs):
        raise AssertionError("static historical replay used a current run or live catalog")

    monkeypatch.setattr(service, "create_run", forbidden)
    monkeypatch.setattr(run_pipeline, "load_catalog", forbidden)
    for name in ("load_ai_catalog", "load_risk_policy", "load_compute_prices"):
        monkeypatch.setattr(mixed_service, name, forbidden)
    for name in ("ai_from_artifacts", "risk_from_artifacts", "compute_prices_from_artifacts"):
        monkeypatch.setattr(artifacts, name, forbidden)
    replayed = replay_run(env.session, env.proposal.id, run.id)
    assert replayed.status == "reproduced", replayed.differences or replayed.reason
    assert replayed.basis == "archived_artifacts"
    assert replayed.recorded_sha256 == replayed.replayed_sha256 == record["outputs_sha256"]


def test_legacy_standard_gov_planning_advisory_and_subscription_pricing_lanes():
    standard = offer_view()
    assert standard.row["row_id"] == PRE_PHASE3_STANDARD["row_id"]
    assert standard.row["billed_hours"] == PRE_PHASE3_STANDARD["billed_hours"] == "1528.905"
    assert standard.row["fee"] == PRE_PHASE3_STANDARD["fee"] == "267558.38"
    assert standard.row["milestone_amounts"] == PRE_PHASE3_STANDARD["milestone_amounts"]
    assert D("100768.50") + D("112840.88") + D("53949.00") == D("267558.38")
    assert "$267,558.38" in render.standard_pricing(standard, {}, "Synthetic terms")

    columns = list(GOV_BY_ID["price_cost"].columns)
    gov = render.gov_rows(standard, {}, columns)
    assert gov == PRE_PHASE3_GOV
    assert all(list(row) == columns for row in gov)

    planning = price_planning_scope(PlanningScopeInputs(
        engagement_kind="greenfield", functional_areas=8, has_ux=True, ux_views=12, prototype=True,
        external_integrations=3, research_items=2, compliance_or_nfr=True,
    ), 150)
    assert planning.billed_hours == 100 and planning.fixed_fee == 15000 and planning.sprints == 1

    advisory = SimpleNamespace(pricing="""| Term | Arrangement |
| --- | --- |
| Proposal scope | Block 1 of the advisory engagement |
| Hourly rate | $150 per hour |
| Hours per block | 100 hours across calls, reviews, and general advisory support |
| Block 1 fee | $15,000 |""")
    charts = advisory_specs(advisory)
    assert charts[0]["bars"][0]["hours"] == 100 and charts[1]["points"][-1]["value"] == 15000
    assert all(point["value"] == point["hours"] * 150 for point in charts[1]["points"])

    subscription = compute_pricing(connector_count=15, complexity="medium", term_months=24, build_cost=1875, setup_fee=750)
    assert subscription.monthly_shown == 1953.73 and subscription.contract_total == 47639.52
    assert subscription.setup_fee == 750
