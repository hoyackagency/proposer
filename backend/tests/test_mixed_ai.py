"""Phase 3 AI applied to unadjusted SFP activities and bottom-up lines."""
from dataclasses import replace
from decimal import Decimal as D

import pytest

from app.estimation.ai.catalog_loader import load_ai_catalog
from app.estimation.ai.mixed import apply_mixed_ai
from app.estimation.ai.schemas import AiApplicability, AiApplication, AiScenarioInput, AiTarget, OversightDisposition
from app.estimation.engine.activities import ACTIVITIES
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import EstimateOptions, build_estimate
from app.estimation.engine.pdr import PdrSelection
from app.estimation.methods.aggregate import SFP_METHOD, assess_mixed_scope, build_mixed_estimate, estimate_mixed_scope
from app.estimation.methods.calculators import PackageEstimate, package_estimate
from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.packages import WorkPackageInput
from app.estimation.registry import Registry, registry
from tests.fixtures.estimation.pilots import feature_implementation, tiny_integration

REJECTED = [{"method": "analogy", "reason": "No comparable project exists"}]
JUDGED = {"status": "judgment", "note": "Synthetic hand-calculated fixture"}
FUNCTIONAL_KEYS = [f"functional.{a}" for a in ACTIVITIES]
OVERSIGHT_KEYS = ("ai_oversight.orchestration", "ai_oversight.review", "ai_oversight.rework")


def sfp_package(r_ids=("R-001", "R-002", "R-003")):
    return WorkPackageInput(
        package_id="WP-001", title="Application features", package_class="functional", method="sfp_parametric",
        rationale="Countable user functions", alternatives_rejected=REJECTED, r_ids=list(r_ids),
        boundary="Synthetic application boundary",
    )


def line(key, role, hours):
    return {"coverage_key": key, "role": role, "quantity": D(1), "unit": "task",
            "hours_per_unit": D(hours), "basis": JUDGED}


def bottom_up(package_id="WP-001", *, functional=True, hours=("60", "40")):
    keys = ("functional.build", "functional.test") if functional else ("delivery.environments", "delivery.ci_cd")
    roles = ("engineer_qa", "engineer_qa") if functional else ("devops", "devops")
    return WorkPackageInput(
        package_id=package_id, title="Hand-calculated tasks", package_class="functional" if functional else "delivery",
        method="bottom_up", rationale="Two explicit task lines", alternatives_rejected=REJECTED,
        r_ids=["R-001"] if functional else [], covers=FUNCTIONAL_KEYS if functional else list(keys),
        lines=[line(keys[i], roles[i], hours[i]) for i in range(2)],
    )


def oversight(**changes):
    return [OversightDisposition(
        key=key, disposition=changes.get(key, {}).get("disposition", "not_applicable"),
        package_id=changes.get(key, {}).get("package_id"),
        reason=changes.get(key, {}).get("reason", "No incremental oversight in this synthetic fixture"),
    ) for key in OVERSIGHT_KEYS]


def application(targets, **changes):
    data = {
        "assumption_id": "hypothesis.2x", "parameter_type": "throughput_multiplier", "effect": "3", "targets": targets,
        "transfer_rationale": "Synthetic fixed-output transfer with an explicit activity boundary",
        "applicability": AiApplicability(status="reviewed_scenario", rationale="Synthetic scenario review"),
        "oversight": oversight(),
    }
    return AiApplication(**(data | changes))


def ai_input(applications):
    return AiScenarioInput(applications=list(applications))


def target(activity, *, package_id="WP-001", r_id="R-001"):
    return AiTarget(package_id=package_id, coverage_key=f"functional.{activity}", r_id=r_id)


class HandRegistry(Registry):
    """One SFP at 100 hours, split 10/20/10/30/20/10 across the six activities."""

    RATIOS = dict(zip(ACTIVITIES, map(D, ("10", "20", "10", "30", "20", "10"))))

    def __getitem__(self, key):
        if key == "sfp.weight.ep":
            return D(1)
        if key.startswith("activity.new."):
            return self.RATIOS[key.rsplit(".", 1)[1]]
        return super().__getitem__(key)


HAND_PDR = PdrSelection(status="table", source="Synthetic hand fixture", p25=D(80), p50=D(100), p75=D(120))
HAND_REG = HandRegistry(registry()._constants)


def hand_input():
    data = feature_implementation()
    requirement = data.requirements[0].requirement
    ep = next(ep for ep in data.runs[0].elementary_processes if ep.primary_r_id == "R-001")
    cls = next(c for c in data.classifications[0] if c.item_id == ep.ep_id)
    functions = data.runs[0].model_copy(update={"logical_files": [], "elementary_processes": [ep]})
    return [requirement], functions, [cls]


def hand_sfp():
    data = feature_implementation()
    scope = assess_mixed_scope(
        [i.requirement for i in data.requirements], data.runs[0], [sfp_package()], [],
        "software_implementation", registry(), load_catalog(), EstimateOptions(priced_state="apd"),
    )
    scope = replace(scope, benchmark_cohort=replace(scope.benchmark_cohort, ai_inclusion="excluded"))
    requirements, functions, classes = hand_input()
    estimate = build_estimate(requirements, functions, classes, HAND_REG, EstimateOptions(legacy_ai=False), HAND_PDR)
    assert estimate.base == D(100)
    assert [estimate.items[0].base_activity_hours[a] for a in ACTIVITIES] == list(map(D, ("10", "20", "10", "30", "20", "10")))
    package = PackageEstimate(
        "WP-001", SFP_METHOD, "functional", estimate.base, dict(estimate.role_hours),
        tuple(f"functional.{a}" for a in ACTIVITIES), "published",
    )
    return scope, estimate, (package,)


def bottom_up_case():
    data = tiny_integration()
    pkg = bottom_up()
    scope = assess_mixed_scope(
        [i.requirement for i in data.requirements], data.runs[0], [pkg], [],
        "software_implementation", registry(), load_catalog(), EstimateOptions(priced_state="apd"),
    )
    return scope, (package_estimate(pkg),)


def test_sfp_three_times_on_sixty_eligible_of_one_hundred_gives_sixty():
    scope, baseline, packages = hand_sfp()
    result = apply_mixed_ai(
        scope, baseline, packages,
        ai_input([application([target(a) for a in ("specify", "design", "build")])]), load_ai_catalog(),
    )
    estimate = result.sfp_estimate
    assert estimate.base == D(60)
    assert estimate.base_by_requirement == {"R-001": D(60)}
    assert estimate.totals[50] == D(60)
    assert estimate.items[0].base == D(60)
    assert estimate.items[0].activity_hours == baseline.items[0].activity_hours
    assert estimate.items[0].base_activity_hours["specify"] == D(20) / D(3)
    assert estimate.items[0].base_activity_hours["design"] == D(10) / D(3)
    assert estimate.items[0].base_activity_hours["build"] == D(10)
    assert estimate.role_hours == {
        "project_management": D(10), "senior": D(10), "engineer_qa": D(30), "devops": D(10),
    }
    assert sum(estimate.role_hours.values(), D(0)) == estimate.base
    assert result.package_estimates[0].base_hours == D(60)
    assert result.role_hours == estimate.role_hours
    assert [D(d["resultant"]) for d in result.details] == [D(80) + D(20) / D(3), D(90) + D(10) / D(3), D(80)]
    assert all(d["formula"] == "eligible_hours.divide_throughput_multiplier.v1" for d in result.details)


def test_sfp_slowdown_preserves_signed_added_hours_and_reconciles_roles():
    scope, baseline, packages = hand_sfp()
    result = apply_mixed_ai(
        scope, baseline, packages, ai_input([application([target("build")], effect="0.5")]), load_ai_catalog(),
    )
    assert result.sfp_estimate.base == D(130)
    assert result.sfp_estimate.ai_hours == D(-30)
    assert result.details[0]["savings"] == "-30"
    assert result.details[0]["added"] == "30"
    assert result.details[0]["adjustment"] == "30"
    assert result.sfp_estimate.role_hours["engineer_qa"] == D(80)
    assert sum(result.sfp_estimate.role_hours.values(), D(0)) == D(130)


def test_no_applications_reproduces_unadjusted_baseline_and_does_not_mutate_it():
    scope, baseline, packages = hand_sfp()
    original = baseline
    result = apply_mixed_ai(scope, baseline, packages, ai_input([]), load_ai_catalog())
    assert result.sfp_estimate is baseline
    assert result.package_estimates == packages
    assert result.sfp_estimate.base == D(100)
    assert result.details == ()
    assert baseline is original and baseline.items[0].phase3_ai == {}


def test_bottom_up_three_times_on_sixty_plus_forty_gives_sixty_and_recomputes_roles():
    scope, packages = bottom_up_case()
    result = apply_mixed_ai(
        scope, None, packages, ai_input([application([target("build", r_id=None)])]), load_ai_catalog(),
    )
    adjusted = result.package_estimates[0]
    assert adjusted.base_hours == D(60)
    assert [ln.hours for ln in adjusted.lines] == [D(20), D(40)]
    assert adjusted.role_hours["engineer_qa"] == D(60)
    assert result.role_hours["engineer_qa"] == D(60)
    assert packages[0].base_hours == D(100) and packages[0].lines[0].hours == D(60)
    assert result.details[0]["line_index"] == 0
    assert result.details[0]["savings"] == "40" and result.details[0]["added"] == "0"


def test_bottom_up_slowdown_and_unaffected_package_are_unchanged():
    scope, packages = bottom_up_case()
    other = package_estimate(bottom_up("WP-002", functional=False, hours=("5", "7")))
    result = apply_mixed_ai(
        scope, None, (*packages, other),
        ai_input([application([target("build", r_id=None)], assumption_id="metr2025.task_time",
                              parameter_type="time_ratio", effect="1.19")]), load_ai_catalog(),
    )
    assert result.package_estimates[0].lines[0].hours == D("71.4")
    assert result.package_estimates[0].base_hours == D("111.4")
    assert result.package_estimates[1] is other
    assert result.role_hours["devops"] == D(12)


def mixed_case(ai=None, *, packages=None, method_catalog=None, options=None):
    data = feature_implementation()
    packages = packages or [sfp_package(), bottom_up("WP-002", functional=False)]
    args = ([i.requirement for i in data.requirements], data.runs[0], data.classifications[0], packages, [],
            "software_implementation", registry(), method_catalog or load_catalog(), options or EstimateOptions(priced_state="apd"))
    return build_mixed_estimate(*args, {}, ai_input=ai, ai_catalog=load_ai_catalog() if ai is not None else None)


def test_aggregate_opt_in_disables_legacy_ai_and_rebuilds_all_mixed_totals():
    baseline = mixed_case(ai=ai_input([]))
    direct_data = feature_implementation()
    direct = build_estimate(
        [i.requirement for i in direct_data.requirements], direct_data.runs[0], direct_data.classifications[0], registry(),
        EstimateOptions(priced_state="apd", legacy_ai=False),
    )
    assert baseline.sfp.base == direct.base
    assert baseline.sfp.ai_hours == D(0)
    assert all(item.ai_r == D(0) and item.phase3_ai == {} for item in baseline.sfp.items)

    adjusted = mixed_case(ai=ai_input([application([
        target("build"), AiTarget(package_id="WP-002", coverage_key="delivery.environments"),
    ])]))
    savings = sum(D(d["savings"]) for d in adjusted.ai_adjustments)
    assert abs(adjusted.base - (baseline.base - savings)) < D("1e-20")
    sfp_savings = sum(D(d["savings"]) for d in adjusted.ai_adjustments if d["target"]["package_id"] == "WP-001")
    assert abs(adjusted.base_by_line["R-001"] - (baseline.base_by_line["R-001"] - sfp_savings)) < D("1e-20")
    assert adjusted.base_by_line["WP-002"] == D(40) + D(60) / D(3)
    assert adjusted.packages[0].base_hours == adjusted.sfp.base
    assert adjusted.packages[1].base_hours == adjusted.base_by_line["WP-002"]
    assert abs(sum(adjusted.role_hours.values(), D(0)) - adjusted.base) < D("1e-20")
    for percentile in (50, 70, 80):
        assert abs(sum(adjusted.line_hours[percentile].values(), D(0)) - adjusted.totals[percentile]) < D("1e-20")
        assert adjusted.displayed[percentile].total == sum(adjusted.displayed[percentile].requirements.values(), D(0))


def test_aggregate_leaves_original_scope_and_package_estimates_immutable():
    data = feature_implementation()
    packages = [sfp_package(), bottom_up("WP-002", functional=False)]
    options = EstimateOptions(priced_state="apd")
    scope = assess_mixed_scope(
        [i.requirement for i in data.requirements], data.runs[0], packages, [],
        "software_implementation", registry(), load_catalog(), options,
    )
    before_lines = [(ln.quantity, ln.hours_per_unit) for ln in packages[1].lines]
    mixed = estimate_mixed_scope(
        scope, data.classifications[0], registry(), options, {},
        ai_input=ai_input([application([AiTarget(package_id="WP-002", coverage_key="delivery.environments")])]),
        ai_catalog=load_ai_catalog(),
    )
    assert [(ln.quantity, ln.hours_per_unit) for ln in packages[1].lines] == before_lines
    assert scope.packages[1] is packages[1]
    assert mixed.packages[1].lines[0].hours == D(20)


def needs_review(match, function, *args, **kwargs):
    with pytest.raises(EstimationError, match=match) as caught:
        function(*args, **kwargs)
    assert caught.value.status == "needs_review"


def test_mixed_rejects_overlapping_targets_before_aggregation():
    app = application([target("build")])
    duplicate = ai_input([]).model_copy(update={"applications": [app, app]})
    needs_review("overlapping AI target", mixed_case, duplicate)


def test_mixed_rejects_analogy_or_judgment_targets_without_line_decomposition():
    data = feature_implementation()
    judgment = WorkPackageInput(
        package_id="WP-003", title="Security review", package_class="nfr", method="expert_judgment",
        rationale="Judgment fixture", alternatives_rejected=REJECTED, covers=["nfr.security"],
        role_split={"senior": D(1)}, judgment={"estimator": "Lead", "assumptions": ["One review"],
        "low_hours": D(8), "likely_hours": D(10), "high_hours": D(12), "validation_action": "Compare actuals"},
    )
    app = application([AiTarget(package_id="WP-003", coverage_key="nfr.security")])
    needs_review("requires sfp_parametric or bottom_up", mixed_case, ai_input([app]),
                 packages=[sfp_package(), judgment])


def test_mixed_ai_inclusive_benchmark_requires_separate_comparative_evidence():
    scope, baseline, packages = hand_sfp()
    included = replace(scope, benchmark_cohort=replace(scope.benchmark_cohort, ai_inclusion="included"))
    needs_review("already AI-inclusive", apply_mixed_ai, included, baseline, packages,
                 ai_input([application([target("build")])]), load_ai_catalog())
    apply_mixed_ai(included, baseline, packages, ai_input([application(
        [target("build")], incremental_evidence="Separate synthetic same-benchmark comparison",
    )]), load_ai_catalog())


def test_mixed_oversight_failure_stops_before_pricing():
    entries = oversight(**{"ai_oversight.review": {"disposition": "package", "package_id": "WP-099"}})
    app = application([target("build")], oversight=entries)
    needs_review("unknown oversight package", mixed_case, ai_input([app]))


def test_legacy_ai_default_and_multiplier_hooks_preserve_ordinary_behavior():
    ordinary = mixed_case()
    explicit = mixed_case(options=EstimateOptions(
        priced_state="apd", legacy_ai=True, scope_multiplier=D(1), pdr_multiplier=D(1),
        package_hours_multipliers={},
    ))
    assert explicit == ordinary
    assert ordinary.sfp.ai_hours > D(0)


def test_scope_pdr_and_package_multiplier_hooks_are_explicit_and_hand_checkable():
    scope, baseline, packages = hand_sfp()
    assert baseline.base == D(100)
    requirements, functions, classes = hand_input()
    doubled_scope = build_estimate(
        requirements, functions, classes, HAND_REG,
        EstimateOptions(legacy_ai=False, scope_multiplier=D(2)), HAND_PDR,
    )
    assert doubled_scope.size == D(2) and doubled_scope.base == D(200)
    doubled_pdr = build_estimate(
        requirements, functions, classes, HAND_REG,
        EstimateOptions(legacy_ai=False, pdr_multiplier=D(2)), HAND_PDR,
    )
    assert doubled_pdr.base == D(200)
    scaled_package = mixed_case(ai=ai_input([]), options=EstimateOptions(
        priced_state="apd", package_hours_multipliers={"WP-002": D("1.5")},
    ))
    assert scaled_package.base_by_line["WP-002"] == D(150)
