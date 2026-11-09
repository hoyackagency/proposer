from decimal import Decimal, localcontext

import pytest
from pydantic import ValidationError

from app.estimation.engine.errors import EstimationError
from app.estimation.methods.packages import Basis
from app.estimation.risk.catalog_loader import load_risk_policy
from app.estimation.risk.schemas import (
    PackageUncertainty,
    RiskAllocation,
    RiskEvent,
    RiskModelInput,
    ScenarioAllowance,
    SharedDriver,
)
from app.estimation.risk.simulation import (
    SIMULATION_CONTEXT,
    SplitMix64,
    _allocation_weights,
    _convergence_statistics,
    inverse_normal_cdf,
    quantile,
    simulate,
    split_lognormal_multiplier,
    triangular_inverse_cdf,
)

D = Decimal
BASIS = Basis(status="judgment", note="Synthetic simulation fixture")
POLICY = load_risk_policy()


def package(package_id="WP-001", **over):
    data = {
        "package_id": package_id,
        "distribution": "point_mass",
        "rationale": "Fixed synthetic package",
        "basis": BASIS,
    }
    if over.pop("lognormal", False):
        data.update(distribution="split_lognormal", p10="0.8", p90="1.25", rationale=None)
    data.update(over)
    return PackageUncertainty(**data)


def event(risk_id="RSK-001", **over):
    data = {
        "risk_id": risk_id,
        "title": "Shared integration risk",
        "driver": "External interface changes",
        "owner": "Delivery lead",
        "probability": "1",
        "low_hours": "10",
        "mode_hours": "10",
        "high_hours": "10",
        "treatment": "Confirm the interface before build",
        "allocations": [
            RiskAllocation(package_id="WP-001", share=D("0.25")),
            RiskAllocation(package_id="WP-002", share=D("0.75")),
        ],
        "impact_basis": BASIS,
        "overlap": "separate",
    }
    data.update(over)
    return RiskEvent(**data)


def allowance(hours="4", **over):
    data = {
        "hours": D(hours),
        "allocations": [
            RiskAllocation(package_id="WP-001", share=D("0.5")),
            RiskAllocation(package_id="WP-002", share=D("0.5")),
        ],
        "basis": BASIS,
        "risk_ids": [],
    }
    data.update(over)
    return ScenarioAllowance(**data)


def model(**over):
    data = {"trials": 10, "seed": 42, "packages": [package(), package("WP-002")]}
    data.update(over)
    return RiskModelInput(**data)


def test_splitmix64_matches_independently_published_reference_vectors():
    rng = SplitMix64(0)
    assert [rng.next_uint64() for _ in range(5)] == [
        0xE220A8397B1DCDAF,
        0x6E789E6AA1B965F4,
        0x06C45D188009454F,
        0xF88BB8A8724C81EC,
        0x1B39896A51A8749B,
    ]
    assert rng.state == 0x1715609F7C746C69


def test_splitmix64_uniforms_are_exact_decimal_midpoints_and_exclude_endpoints():
    first = SplitMix64(0)
    raw = first.next_uint64()
    with localcontext(SIMULATION_CONTEXT):
        assert SplitMix64(0).uniform() == D(2 * raw + 1) / D(2**65)
    assert all(D(0) < SplitMix64(seed).uniform() < D(1) for seed in range(20))


@pytest.mark.parametrize("uniform,expected", [
    ("0.1", "-1.2815515655446004"),
    ("0.5", "0"),
    ("0.9", "1.2815515655446004"),
])
def test_inverse_normal_acklam_reference_points(uniform, expected):
    actual = inverse_normal_cdf(D(uniform))
    reference = D(expected)
    assert abs(actual - reference) <= abs(reference) * D("1.15e-9")


def test_inverse_normal_rejects_endpoints_and_nonfinite_values():
    for value in (D(0), D(1), D("NaN"), D("Infinity")):
        with pytest.raises(EstimationError, match="between zero and one"):
            inverse_normal_cdf(value)


def test_quantile_uses_sorted_linear_interpolation_on_hand_fixture():
    values = [D(i) for i in range(10)]
    assert quantile(values, 0) == D(0)
    assert quantile(values, 50) == D("4.5")
    assert quantile(values, 70) == D("6.3")
    assert quantile(values, 80) == D("7.2")
    assert quantile(values, 100) == D(9)
    assert quantile([D(10)], 70) == D(10)


def test_split_lognormal_recovers_p10_p50_and_p90():
    with localcontext(SIMULATION_CONTEXT):
        z90 = inverse_normal_cdf(D("0.9"))
        assert abs(split_lognormal_multiplier(-z90, D("0.8"), D("1.25")) - D("0.8")) < D("1e-45")
        assert split_lognormal_multiplier(D(0), D("0.8"), D("1.25")) == D(1)
        assert abs(split_lognormal_multiplier(z90, D("0.8"), D("1.25")) - D("1.25")) < D("1e-45")


def test_triangular_inverse_cdf_endpoints_mode_and_median():
    with localcontext(SIMULATION_CONTEXT):
        assert triangular_inverse_cdf(D(0), D(2), D(4), D(10)) == D(2)
        assert triangular_inverse_cdf(D(1), D(2), D(4), D(10)) == D(10)
        assert triangular_inverse_cdf(D("0.25"), D(2), D(4), D(10)) == D(4)
        assert triangular_inverse_cdf(D("0.5"), D(0), D(5), D(10)) == D(5)
        assert triangular_inverse_cdf(D("0.5"), D(0), D(2), D(8)) == D(8) - D(24).sqrt()
        assert triangular_inverse_cdf(D("0.3"), D(7), D(7), D(7)) == D(7)


def test_same_seed_replays_every_sample_and_total_and_changed_seed_differs():
    risk = model(
        trials=100,
        packages=[package(lognormal=True), package("WP-002", lognormal=True)],
    )
    first = simulate({"WP-001": D(100), "WP-002": D(200)}, {"WP-001": "WP-001", "WP-002": "WP-002"}, risk, POLICY)
    second = simulate({"WP-001": D(100), "WP-002": D(200)}, {"WP-001": "WP-001", "WP-002": "WP-002"}, risk, POLICY)
    changed = simulate(
        {"WP-001": D(100), "WP-002": D(200)},
        {"WP-001": "WP-001", "WP-002": "WP-002"},
        risk.model_copy(update={"seed": 43}),
        POLICY,
    )
    assert first == second
    assert first.line_samples != changed.line_samples
    assert first.total_samples != changed.total_samples
    assert first.totals != changed.totals


def test_default_seed_is_deterministic_zero():
    risk = model(trials=100, seed=None, packages=[package(lognormal=True), package("WP-002")])
    bases = {"WP-001": D(100), "WP-002": D(200)}
    lines = {"WP-001": "WP-001", "WP-002": "WP-002"}
    explicit_zero = risk.model_copy(update={"seed": 0})
    assert simulate(bases, lines, risk, POLICY) == simulate(bases, lines, explicit_zero, POLICY)


def test_one_shared_event_occurrence_is_allocated_once_across_two_packages():
    bases = {"WP-001": D(100), "WP-002": D(200)}
    lines = {"WP-001": "WP-001", "WP-002": "WP-002"}
    result = simulate(bases, lines, model(events=[event()]), POLICY)
    assert result.line_samples == {"WP-001": [D("102.5")] * 10, "WP-002": [D("207.5")] * 10}
    assert result.total_samples == [D(310)] * 10
    assert result.totals == {50: D(310), 70: D(310), 80: D(310)}


def test_included_baseline_event_is_sampled_but_adds_no_second_impact():
    result = simulate(
        {"WP-001": D(100), "WP-002": D(200)},
        {"WP-001": "WP-001", "WP-002": "WP-002"},
        model(events=[event(overlap="included_baseline")]),
        POLICY,
    )
    assert result.total_samples == [D(300)] * 10
    assert result.use_status == "committed"


def test_event_and_covering_allowance_are_rejected_as_duplicate_contingency():
    with pytest.raises(ValidationError, match="duplicate contingency"):
        model(events=[event()], allowances=[allowance(risk_ids=["RSK-001"])])


def test_allowances_allocate_to_lines_and_multiple_sfp_lines_by_base_share():
    bases = {"R-002": D(40), "R-001": D(60), "WP-002": D(200)}
    lines = {"R-001": "WP-001", "R-002": "WP-001", "WP-002": "WP-002"}
    result = simulate(bases, lines, model(allowances=[allowance()]), POLICY)
    assert result.line_samples["R-001"] == [D("61.2")] * 10
    assert result.line_samples["R-002"] == [D("40.8")] * 10
    assert result.line_samples["WP-002"] == [D(202)] * 10
    assert result.total_samples == [D("304")] * 10


def test_unknown_overlap_calculates_but_is_scenario_only_with_warning():
    result = simulate(
        {"WP-001": D(100), "WP-002": D(200)},
        {"WP-001": "WP-001", "WP-002": "WP-002"},
        model(events=[event(overlap="unknown")]),
        POLICY,
    )
    assert result.total_samples == [D(310)] * 10
    assert result.use_status == "scenario_only"
    assert result.warnings == ("unknown_risk_overlap:RSK-001",)


def covariance(xs, ys):
    mean_x = sum(xs, D(0)) / len(xs)
    mean_y = sum(ys, D(0)) / len(ys)
    return sum(((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)), D(0)) / len(xs)


def shared_model(second_loading, second_driver="market"):
    drivers = [SharedDriver(driver_id="market", title="Shared market")]
    if second_driver != "market":
        drivers.append(SharedDriver(driver_id=second_driver, title="Independent delivery"))
    return model(
        trials=2000,
        packages=[
            package(lognormal=True, driver_id="market", loading="0.8"),
            package("WP-002", lognormal=True, driver_id=second_driver, loading=second_loading),
        ],
        drivers=drivers,
    )


def test_shared_driver_loadings_produce_expected_covariance_signs():
    bases = {"WP-001": D(100), "WP-002": D(100)}
    lines = {"WP-001": "WP-001", "WP-002": "WP-002"}
    positive = simulate(bases, lines, shared_model("0.8"), POLICY)
    negative = simulate(bases, lines, shared_model("-0.8"), POLICY)
    assert covariance(positive.line_samples["WP-001"], positive.line_samples["WP-002"]) > D(100)
    assert covariance(negative.line_samples["WP-001"], negative.line_samples["WP-002"]) < D(-100)


def test_independent_drivers_use_distinct_draws_and_have_near_zero_covariance():
    risk = shared_model("1", second_driver="delivery")
    bases = {"WP-001": D(100), "WP-002": D(100)}
    lines = {"WP-001": "WP-001", "WP-002": "WP-002"}
    result = simulate(bases, lines, risk, POLICY)
    xs, ys = result.line_samples["WP-001"], result.line_samples["WP-002"]
    assert xs != ys
    assert abs(covariance(xs, ys)) < D(100)


def test_aggregate_quantiles_are_not_sums_of_package_quantiles():
    risk = model(trials=2000, packages=[package(lognormal=True), package("WP-002", lognormal=True)])
    bases = {"WP-001": D(100), "WP-002": D(200)}
    lines = {"WP-001": "WP-001", "WP-002": "WP-002"}
    result = simulate(bases, lines, risk, POLICY)
    package_p80_sum = sum((quantile(sorted(samples), 80) for samples in result.line_samples.values()), D(0))
    assert result.totals[80] == quantile(sorted(result.total_samples), 80)
    assert result.totals[80] != package_p80_sum


def test_variance_contribution_weights_sum_exactly_to_one():
    risk = model(
        trials=1000,
        packages=[package(lognormal=True, driver_id="market", loading="0.8"), package("WP-002", lognormal=True, driver_id="market", loading="-0.3")],
        drivers=[SharedDriver(driver_id="market", title="Shared market")],
        events=[event(probability="0.4")],
    )
    result = simulate(
        {"WP-001": D(100), "WP-002": D(200)},
        {"WP-001": "WP-001", "WP-002": "WP-002"},
        risk,
        POLICY,
    )
    assert sum(result.allocation_weights.values(), D(0)) == D(1)
    assert set(result.allocation_weights) == {"WP-001", "WP-002"}


def test_zero_total_variance_falls_back_to_adjusted_base_shares_exactly():
    result = simulate(
        {"R-001": D(60), "R-002": D(40), "WP-002": D(200)},
        {"R-001": "WP-001", "R-002": "WP-001", "WP-002": "WP-002"},
        model(),
        POLICY,
    )
    with localcontext(SIMULATION_CONTEXT):
        assert result.allocation_weights == {"R-001": D("0.2"), "R-002": D(2) / D(15), "WP-002": D(2) / D(3)}
    assert sum(result.allocation_weights.values(), D(0)) == D(1)


def test_convergence_report_on_hand_built_single_value_batches():
    samples = [D(i) for i in range(1, 11)]
    totals = {p: quantile(sorted(samples), p) for p in (50, 70, 80)}
    statistics, converged = _convergence_statistics(samples, totals, POLICY)
    assert statistics[50]["batch_quantiles"] == samples
    with localcontext(SIMULATION_CONTEXT):
        assert statistics[50]["relative_spread"] == D(9) / D("5.5")
    assert statistics[70]["batch_quantiles"] == samples
    assert not converged
    constant_stats, constant_converged = _convergence_statistics([D(5)] * 10, {50: D(5), 70: D(5), 80: D(5)}, POLICY)
    assert all(item["relative_spread"] == 0 for item in constant_stats.values())
    assert constant_converged


def test_nonconvergence_is_visible_and_forces_scenario_only():
    risk = model(
        trials=10,
        packages=[package(), package("WP-002")],
        events=[event(probability="0.5", low_hours="0", mode_hours="50", high_hours="100")],
    )
    result = simulate(
        {"WP-001": D(100), "WP-002": D(200)},
        {"WP-001": "WP-001", "WP-002": "WP-002"},
        risk,
        POLICY,
    )
    assert not result.converged
    assert result.use_status == "scenario_only"
    assert "simulation_not_converged" in result.warnings


@pytest.mark.parametrize("trials", [1, 9, 11, 50001])
def test_trial_count_divisibility_and_max_are_validated(trials):
    with pytest.raises(EstimationError):
        simulate(
            {"WP-001": D(100), "WP-002": D(200)},
            {"WP-001": "WP-001", "WP-002": "WP-002"},
            model(trials=trials),
            POLICY,
        )


def test_default_trials_come_from_archived_policy(monkeypatch):
    risk = model(trials=None)
    monkeypatch.setattr("app.estimation.risk.simulation._simulate_trials", lambda *args: ([D(300)] * POLICY.default_trials, {"WP-001": [D(100)] * POLICY.default_trials, "WP-002": [D(200)] * POLICY.default_trials}))
    result = simulate(
        {"WP-001": D(100), "WP-002": D(200)},
        {"WP-001": "WP-001", "WP-002": "WP-002"},
        risk,
        POLICY,
    )
    assert result.trials == 10000
    assert len(result.total_samples) == 10000


def test_variance_contribution_matches_independently_calculated_covariances():
    line_samples = {"WP-001": [D(0), D(0), D(2), D(2)], "WP-002": [D(0), D(0), D(0), D(4)]}
    totals = [D(0), D(0), D(2), D(6)]
    with localcontext(SIMULATION_CONTEXT):
        weights = _allocation_weights(line_samples, totals, {"WP-001": D(100), "WP-002": D(200)})
        assert weights == {"WP-001": D(1) / D(3), "WP-002": D(2) / D(3)}


def test_canonical_sorting_makes_input_order_irrelevant():
    drivers = [SharedDriver(driver_id="z-driver", title="Last"), SharedDriver(driver_id="a-driver", title="First")]
    packages = [
        package(lognormal=True, driver_id="z-driver", loading="0.5"),
        package("WP-002", lognormal=True, driver_id="a-driver", loading="-0.25"),
    ]
    events = [
        event("RSK-002", probability="0.3"),
        event("RSK-001", probability="0.6", allocations=[RiskAllocation(package_id="WP-001", share=D(1))]),
    ]
    ordered = model(trials=100, packages=packages, drivers=drivers, events=events)
    reordered = model(trials=100, packages=list(reversed(packages)), drivers=list(reversed(drivers)), events=list(reversed(events)))
    bases = {"WP-001": D(100), "WP-002": D(200)}
    lines = {"WP-001": "WP-001", "WP-002": "WP-002"}
    first = simulate(bases, lines, ordered, POLICY)
    second = simulate(dict(reversed(list(bases.items()))), dict(reversed(list(lines.items()))), reordered, POLICY)
    assert first == second


def test_simulation_does_not_depend_on_ambient_decimal_precision():
    risk = model(trials=100, packages=[package(lognormal=True), package("WP-002", lognormal=True)])
    bases = {"WP-001": D(100), "WP-002": D(200)}
    lines = {"WP-001": "WP-001", "WP-002": "WP-002"}
    expected = simulate(bases, lines, risk, POLICY)
    with localcontext() as context:
        context.prec = 7
        assert simulate(bases, lines, risk, POLICY) == expected
