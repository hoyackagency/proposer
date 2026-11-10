"""Phase 3 Monte Carlo aggregation and uncertainty semantics in mixed runs."""
import json
from decimal import Decimal as D, localcontext

import pytest

from app.estimation.ai.catalog_loader import load_ai_catalog
from app.estimation.engine.estimate import EstimateOptions
from app.estimation.methods.aggregate import Phase3EstimateInputs, build_mixed_estimate
from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.packages import Basis
from app.estimation.registry import registry
from app.estimation.risk.catalog_loader import load_risk_policy
from app.estimation.risk.schemas import PackageUncertainty, RiskModelInput
from app.estimation.risk.simulation import SIMULATION_CONTEXT, quantile, simulate
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import QuotePolicy
from tests.fixtures.estimation.pilots import feature_implementation, tiny_integration
from tests.test_mixed_ai import ai_input, application, target
from tests.test_mixed_estimate import delivery_package, functional_bottom_up, security_package, sfp_package
from tests.test_mixed_pipeline import mixed_input

BASIS = Basis(status="judgment", note="Synthetic mixed risk fixture")
PACKAGES = (sfp_package, delivery_package, security_package)


def uncertainty(package_id, **over):
    values = {
        "package_id": package_id,
        "distribution": "split_lognormal",
        "p10": D("0.8"),
        "p90": D("1.25"),
        "basis": BASIS,
    }
    values.update(over)
    return PackageUncertainty(**values)


def risk_model(trials=1000):
    return RiskModelInput(
        trials=trials,
        seed=42,
        packages=[uncertainty(f"WP-{index:03d}") for index in range(1, 4)],
    )


def pure_mixed(model=None):
    data = feature_implementation()
    packages = [factory() for factory in PACKAGES]
    options = EstimateOptions(priced_state="apd")
    phase3 = Phase3EstimateInputs(
        risk_model=model,
        risk_policy=load_risk_policy(),
        ai_catalog=load_ai_catalog(),
    )
    return build_mixed_estimate(
        [item.requirement for item in data.requirements], data.runs[0], data.classifications[0], packages, [],
        "software_implementation", registry(), load_catalog(), options, {}, phase3=phase3,
    )


def test_monte_carlo_replaces_cone_and_reconciles_allocated_lines_and_display():
    model = risk_model()
    mixed = pure_mixed(model)
    simulation = mixed.simulation
    assert simulation is not None
    independent = simulate(mixed.base_by_line, mixed.line_package, model, load_risk_policy())
    assert mixed.totals == independent.totals
    with localcontext(SIMULATION_CONTEXT):
        assert mixed.multipliers == {p: independent.totals[p] / mixed.base for p in (50, 70, 80)}
        for percentile in (50, 70, 80):
            expected = {
                line: mixed.base_by_line[line]
                + independent.allocation_weights[line] * (independent.totals[percentile] - mixed.base)
                for line in mixed.line_order
            }
            assert mixed.line_hours[percentile] == expected
            assert abs(sum(mixed.line_hours[percentile].values(), D(0)) - mixed.totals[percentile]) < D("1e-40")
            shown = mixed.displayed[percentile]
            assert sum(shown.requirements.values(), D(0)) == shown.total
            assert sum(shown.milestones.values(), D(0)) == shown.total


def test_aggregate_p80_is_not_a_sum_of_package_p80s():
    mixed = pure_mixed(risk_model())
    simulation = mixed.simulation
    assert simulation is not None
    package_p80s = []
    for package_id in dict.fromkeys(mixed.line_package.values()):
        lines = [line for line in mixed.line_order if mixed.line_package[line] == package_id]
        package_totals = [
            sum((simulation.line_samples[line][trial] for line in lines), D(0))
            for trial in range(simulation.trials)
        ]
        package_p80s.append(quantile(sorted(package_totals), 80))
    assert mixed.totals[80] != sum(package_p80s, D(0))
    assert mixed.totals[80] == quantile(sorted(simulation.total_samples), 80)


def test_no_risk_phase3_keeps_cone_with_honest_policy_label_and_semantics():
    phase3 = run_engines(mixed_input().model_copy(update={"quote_policy": QuotePolicy()}))
    assert phase3.status == "complete", phase3.reason
    unadjusted = pure_mixed()
    assert unadjusted.sfp is not None and unadjusted.sfp.ai_hours == 0
    assert unadjusted.uncertainty_method == "maturity_cone"
    assert phase3.outputs["estimate"]["base_hours"] == str(unadjusted.base)
    assert phase3.outputs["estimate"]["hours"] == {
        f"P{p}": str(unadjusted.displayed[p].total) for p in (50, 70, 80)
    }
    uncertainty_output = phase3.outputs["uncertainty"]
    assert uncertainty_output["method"] == "maturity_cone"
    assert uncertainty_output["label"] == "Hoyack model policy; not calibrated forecast"
    assert uncertainty_output["modeled_percentile"] == 70
    assert uncertainty_output["scenario_range"] == phase3.outputs["estimate"]["hours"]
    assert uncertainty_output["measured_coverage"] == "not_assessed"
    assert uncertainty_output["calibration"] == "not_validated"
    assert phase3.outputs["risk"] is None and phase3.outputs["ai"] is None
    assert phase3.outputs["client"]["percentile_label"] == "modeled P70"
    assert "confidence" not in json.dumps(phase3.outputs["client"]).lower()


def test_pipeline_persists_simulation_summary_but_never_trial_arrays():
    result = run_engines(mixed_input().model_copy(update={"risk_model": risk_model()}))
    assert result.status == "complete", result.reason
    risk = result.outputs["risk"]
    assert risk["totals"] == {f"P{p}": str(value) for p, value in pure_mixed(risk_model()).totals.items()}
    assert risk["algorithm"] == "splitmix64-acklam-v1"
    assert risk["seed"] == 42 and risk["trials"] == 1000
    assert risk["convergence"]["converged"] == risk["converged"]
    assert set(risk["allocation_weights"]) == {"R-001", "R-002", "R-003", "WP-002", "WP-003"}
    assert result.outputs["uncertainty"]["method"] == "monte_carlo"
    assert result.outputs["uncertainty"]["measured_coverage"] == "not_assessed"
    serialized = json.dumps(result.outputs)
    assert "line_samples" not in serialized and "total_samples" not in serialized
    assert "batch_quantiles" in serialized


@pytest.mark.parametrize("percentile", [50, 70, 80])
def test_quote_policy_selects_monte_carlo_display_totals(percentile):
    result = run_engines(mixed_input().model_copy(update={
        "risk_model": risk_model(), "quote_policy": QuotePolicy(percentile=percentile),
    }))
    assert result.status == "complete", result.reason
    client = result.outputs["client"]
    selected = D(result.outputs["estimate"]["hours"][f"P{percentile}"])
    assert client["priced_percentile"] == percentile
    assert client["percentile_label"] == f"modeled P{percentile}"
    assert sum((D(row["hours"]) for row in client["requirements"]), D(0)) == selected
    assert sum((D(milestone["hours"]) for milestone in client["milestones"]), D(0)) == selected
    assert client["uncertainty"]["modeled_percentile"] == percentile
    assert result.outputs["schedule"]["percentile"] == percentile


def test_failed_convergence_makes_every_priced_capacity_row_scenario_only():
    result = run_engines(mixed_input().model_copy(update={"risk_model": risk_model(trials=10)}))
    assert result.status == "complete", result.reason
    assert result.outputs["risk"]["converged"] is False
    assert result.outputs["risk"]["use_status"] == "scenario_only"
    assert "simulation_not_converged" in result.outputs["risk"]["warnings"]
    assert result.outputs["client"]["use_status"] == "scenario_only"
    priced = [row for row in result.outputs["client"]["menu"] if row["priced"]]
    assert priced and all(not row["selectable"] for row in priced)
    assert all(row["advice"] == "Needs owner review before signature" for row in priced)
    assert result.outputs["client"]["recommended"] is None


def test_scenario_only_ai_makes_capacity_rows_need_owner_review():
    data = tiny_integration().model_copy(update={
        "packages": [functional_bottom_up()],
        "ai": ai_input([application([target("build", r_id=None)])]),
    })
    result = run_engines(data)
    assert result.status == "complete", result.reason
    assert result.outputs["ai"]["use_status"] == "scenario_only"
    assert result.outputs["ai"]["adjustments"][0]["use_status"] == "scenario_only"
    assert result.outputs["client"]["use_status"] == "scenario_only"
    priced = [row for row in result.outputs["client"]["menu"] if row["priced"]]
    assert priced and all(not row["selectable"] for row in priced)
    assert all(row["advice"] == "Needs owner review before signature" for row in priced)
