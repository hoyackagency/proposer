from dataclasses import replace
from decimal import Decimal

import pytest

from app.estimation.ai.adjust import (
    adjust_target,
    adjusted_hours,
    effective_parameters,
    scenario_only,
    validate_applications,
)
from app.estimation.ai.catalog_loader import AiCatalog, load_ai_catalog
from app.estimation.ai.schemas import AiApplicability, AiApplication, AiTarget, OversightDisposition
from app.estimation.engine.errors import EstimationError
from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.coverage import CoverageCell
from app.estimation.methods.packages import WorkPackageInput

D = Decimal
KEYS = ("ai_oversight.orchestration", "ai_oversight.review", "ai_oversight.rework")
REJECTED = [{"method": "analogy", "reason": "No comparable project exists"}]


def package(**over):
    data = {
        "package_id": "WP-001", "title": "Core build", "package_class": "functional",
        "method": "sfp_parametric", "rationale": "Sized from the functional scope",
        "alternatives_rejected": REJECTED, "r_ids": ["R-001"], "boundary": "User functions",
    }
    return WorkPackageInput(**(data | over))


def oversight_package():
    line = {
        "coverage_key": "ai_oversight.review", "role": "senior", "quantity": "1", "unit": "review",
        "hours_per_unit": "4", "basis": {"status": "judgment", "note": "Synthetic review allowance"},
    }
    return package(
        package_id="WP-002", package_class="ai_oversight", method="bottom_up", r_ids=[], boundary=None,
        covers=["ai_oversight.review"], lines=[line],
    )


def dispositions(**over):
    result = []
    for key in KEYS:
        data = {"key": key, "disposition": "not_applicable", "reason": "No incremental oversight for this fixture"}
        if key in over:
            data.update(over[key])
        result.append(OversightDisposition(**data))
    return result


def application(**over):
    data = {
        "assumption_id": "hypothesis.2x",
        "targets": [AiTarget(package_id="WP-001", coverage_key="functional.build", r_id="R-001")],
        "transfer_rationale": "The synthetic fixed-output task boundary matches this explicit scenario transfer.",
        "applicability": AiApplicability(status="reviewed_scenario", rationale="Synthetic applicability review"),
        "oversight": dispositions(),
    }
    return AiApplication(**(data | over))


def benchmark(inclusion="excluded"):
    return replace(
        load_catalog().cohorts[0], ai_inclusion=inclusion,
        ai_inclusion_basis=f"Synthetic benchmark inclusion: {inclusion}",
    )


def target(**over):
    data = {"package_id": "WP-001", "coverage_key": "functional.build", "r_id": "R-001"}
    return AiTarget(**(data | over))


def calculate(app, eligible, unaffected, *, inclusion="excluded"):
    return adjust_target(
        app.targets[0], D(eligible), D(unaffected), app, load_ai_catalog(), benchmark=benchmark(inclusion),
    )


def needs_review(match, function, *args):
    with pytest.raises(EstimationError, match=match) as caught:
        function(*args)
    assert caught.value.status == "needs_review"


def test_three_times_on_sixty_eligible_of_one_hundred_gives_sixty():
    app = application(parameter_type="throughput_multiplier", effect="3")
    result = calculate(app, 60, 40)
    assert adjusted_hours(D(60), "throughput_multiplier", D(3)) == D(20)
    assert result.baseline_eligible == D(60)
    assert result.adjusted_eligible == D(20)
    assert result.unaffected == D(40)
    assert result.resultant == D(60)
    assert result.savings == D(40)
    assert result.added == D(0)
    assert result.adjustment == D(-40)


def test_no_uplift_preserves_all_one_hundred_hours():
    app = application(parameter_type="throughput_multiplier", effect="1")
    result = calculate(app, 60, 40)
    assert result.adjusted_eligible == D(60)
    assert result.resultant == D(100)
    assert result.savings == D(0) and result.added == D(0) and result.adjustment == D(0)


def test_half_throughput_on_forty_eligible_plus_sixty_unaffected_gives_one_forty():
    app = application(parameter_type="throughput_multiplier", effect="0.5")
    result = calculate(app, 40, 60)
    assert result.adjusted_eligible == D(80)
    assert result.resultant == D(140)
    assert result.savings == D(-40)
    assert result.added == D(40)
    assert result.adjustment == D(40)


def test_time_ratio_slowdown_on_sixty_plus_forty_gives_111_point_4():
    app = application(assumption_id="metr2025.task_time", parameter_type="time_ratio", effect="1.19")
    result = calculate(app, 60, 40)
    assert result.adjusted_eligible == D("71.4")
    assert result.resultant == D("111.4")
    assert result.savings == D("-11.4")
    assert result.added == D("11.4")


def test_result_preserves_assumption_version_metric_evidence_and_signed_adjustment():
    app = application(parameter_type="throughput_multiplier", effect="3")
    result = adjust_target(
        app.targets[0], D(60), D(40), app, load_ai_catalog(), benchmark=benchmark(), baseline_evidence="published",
    )
    assert result.assumption_version == "hypothesis.v1"
    assert result.original_metric == "Hypothetical fixed-output throughput multiplier"
    assert result.evidence_status == "judgment"
    assert result.savings == D(40) and result.added == D(0)


def test_same_type_effect_override_has_judgment_evidence_without_changing_offer_behavior():
    app = application(
        assumption_id="cui2025.pooled_throughput", parameter_type="throughput_multiplier", effect="1.5",
        applicability=AiApplicability(status="approved_for_offer", rationale="Synthetic owner applicability approval"),
    )
    result = adjust_target(
        app.targets[0], D(60), D(40), app, load_ai_catalog(), benchmark=benchmark(), baseline_evidence="measured",
    )
    assert result.effect == D("1.5")
    assert result.original_metric == "completed pull requests per week"
    assert result.evidence_status == "judgment"
    assert result.use_status == "committed"


def test_cross_type_override_is_rejected_instead_of_reusing_mismatched_metric_metadata():
    app = application(assumption_id="metr2025.task_time", parameter_type="throughput_multiplier", effect="2")
    needs_review("must match the catalog assumption", effective_parameters, app, load_ai_catalog())


@pytest.mark.parametrize("effect", [D(0), D(-1), D("NaN"), D("Infinity"), D("-Infinity")])
def test_adjusted_hours_rejects_zero_negative_and_nonfinite_effects(effect):
    needs_review("finite and greater than zero", adjusted_hours, D(60), "throughput_multiplier", effect)


@pytest.mark.parametrize("parameter_type", ["multiplier", "", None])
def test_adjusted_hours_rejects_ambiguous_parameterization(parameter_type):
    needs_review("parameter_type", adjusted_hours, D(60), parameter_type, D(2))


@pytest.mark.parametrize("baseline", [D(-1), D("NaN"), D("Infinity")])
def test_adjusted_hours_rejects_invalid_baseline(baseline):
    needs_review("baseline", adjusted_hours, baseline, "throughput_multiplier", D(2))


def test_adjusted_hours_rejects_binary_float_instead_of_explicit_decimal():
    needs_review("ambiguous binary float", adjusted_hours, D(60), "throughput_multiplier", 1.19)


@pytest.mark.parametrize("assumption_id", ["hypothesis.2x", "hypothesis.5x"])
def test_two_and_five_times_hypotheses_remain_scenario_only(assumption_id):
    app = application(assumption_id=assumption_id)
    result = calculate(app, 60, 40)
    assert scenario_only(app, benchmark(), load_ai_catalog()) is True
    assert result.use_status == "scenario_only"


def test_effective_parameters_use_a_paired_explicit_override():
    app = application(parameter_type="throughput_multiplier", effect="3")
    assert effective_parameters(app, load_ai_catalog()) == ("throughput_multiplier", D(3))
    assert effective_parameters(application(), load_ai_catalog()) == ("throughput_multiplier", D(2))


def test_ai_inclusive_benchmark_rejects_a_duplicate_adjustment():
    needs_review(
        "already AI-inclusive", validate_applications,
        [application()], [package()], benchmark("included"), load_ai_catalog(), [],
    )


def test_ai_inclusive_benchmark_allows_separate_comparative_evidence():
    app = application(incremental_evidence="Separate synthetic comparison against the same AI-inclusive benchmark")
    validate_applications([app], [package()], benchmark("included"), load_ai_catalog(), [])


def test_unknown_benchmark_inclusion_warns_and_is_scenario_only():
    result = calculate(application(), 60, 40, inclusion="unknown")
    assert result.use_status == "scenario_only"
    assert any("AI inclusion is unknown" in warning for warning in result.warnings)


def test_output_volume_metric_is_preserved_and_not_committed_without_offer_approval():
    app = application(assumption_id="cui2025.pooled_throughput")
    result = calculate(app, 60, 40)
    assert result.original_metric == "completed pull requests per week"
    assert result.evidence_status == "published"
    assert result.use_status == "scenario_only"
    assert any("output-volume" in warning for warning in result.warnings)

    approved = application(
        assumption_id="cui2025.pooled_throughput",
        applicability=AiApplicability(status="approved_for_offer", rationale="Synthetic owner applicability approval"),
    )
    assert calculate(approved, 60, 40).use_status == "committed"


def test_source_included_oversight_and_package_coverage_is_a_duplicate():
    source = OversightDisposition(
        key=KEYS[0], disposition="source_included", reason="The synthetic source measured orchestration",
    )
    app = application(oversight=dispositions(**{KEYS[0]: source.model_dump()}))
    catalog = load_ai_catalog()
    assumption = replace(catalog.assumptions[app.assumption_id], measurement_boundary=(KEYS[0],))
    synthetic = AiCatalog(catalog.version, {app.assumption_id: assumption})
    cells = [CoverageCell(KEYS[0], "*", "WP-002", "package")]
    needs_review("duplicate oversight", validate_applications, [app], [package()], benchmark(), synthetic, cells)


def test_package_oversight_must_not_duplicate_the_source_measurement():
    named = OversightDisposition(
        key=KEYS[1], disposition="package", package_id="WP-002", reason="Named synthetic review package",
    )
    app = application(oversight=dispositions(**{KEYS[1]: named.model_dump()}))
    catalog = load_ai_catalog()
    assumption = replace(catalog.assumptions[app.assumption_id], measurement_boundary=(KEYS[1],))
    synthetic = AiCatalog(catalog.version, {app.assumption_id: assumption})
    cells = [CoverageCell(KEYS[1], "*", "WP-002", "package")]
    needs_review("duplicate oversight", validate_applications, [app], [package(), oversight_package()], benchmark(), synthetic, cells)


def test_source_included_oversight_requires_the_source_measurement_boundary():
    source = OversightDisposition(
        key=KEYS[0], disposition="source_included", reason="The synthetic source measured orchestration",
    )
    app = application(oversight=dispositions(**{KEYS[0]: source.model_dump()}))
    needs_review("outside the source measurement boundary", validate_applications,
                 [app], [package()], benchmark(), load_ai_catalog(), [])


def test_named_oversight_package_must_exist_and_own_the_coverage_cell():
    named = OversightDisposition(
        key=KEYS[1], disposition="package", package_id="WP-002", reason="Named synthetic review package",
    )
    app = application(oversight=dispositions(**{KEYS[1]: named.model_dump()}))
    needs_review("unknown oversight package", validate_applications,
                 [app], [package()], benchmark(), load_ai_catalog(), [])
    needs_review("does not own ai_oversight.review", validate_applications,
                 [app], [package(), oversight_package()], benchmark(), load_ai_catalog(), [])
    cells = [CoverageCell(KEYS[1], "*", "WP-002", "package")]
    validate_applications([app], [package(), oversight_package()], benchmark(), load_ai_catalog(), cells)


@pytest.mark.parametrize("entries", [
    dispositions()[:2],
    [dispositions()[0], dispositions()[0], dispositions()[2]],
])
def test_pure_validation_requires_every_oversight_key_exactly_once(entries):
    app = application().model_copy(update={"oversight": entries})
    needs_review("exactly once", validate_applications, [app], [package()], benchmark(), load_ai_catalog(), [])


def test_pure_validation_rejects_unknown_assumptions_targets_and_overlap():
    needs_review("unknown AI assumption", validate_applications,
                 [application(assumption_id="missing")], [package()], benchmark(), load_ai_catalog(), [])
    needs_review("unknown AI target package", validate_applications,
                 [application(targets=[target(package_id="WP-999")])], [package()], benchmark(), load_ai_catalog(), [])
    needs_review("overlapping AI target", validate_applications,
                 [application(), application()], [package()], benchmark(), load_ai_catalog(), [])


def test_sfp_validation_requires_benchmark_ai_inclusion_metadata():
    needs_review("benchmark AI-inclusion metadata", validate_applications,
                 [application()], [package()], None, load_ai_catalog(), [])


def test_bottom_up_only_validation_allows_no_benchmark():
    app = application(targets=[target(
        package_id="WP-002", coverage_key="ai_oversight.review", r_id=None,
    )])
    validate_applications([app], [oversight_package()], None, load_ai_catalog(), [])


EXTREME = D("9e999999")


@pytest.mark.parametrize("effect", [D(1), EXTREME], ids=["resultant", "baseline"])
def test_extreme_finite_derived_arithmetic_returns_needs_review(effect):
    app = application(parameter_type="throughput_multiplier", effect=effect)
    needs_review("derived AI adjustment arithmetic", lambda: adjust_target(
        app.targets[0], EXTREME, EXTREME, app, load_ai_catalog(), benchmark=benchmark(),
    ))


def test_baseline_property_guards_extreme_finite_addition():
    app = application(parameter_type="throughput_multiplier", effect="1")
    result = replace(calculate(app, 60, 40), baseline_eligible=EXTREME, unaffected=EXTREME)
    needs_review("baseline hours", lambda: result.baseline)
