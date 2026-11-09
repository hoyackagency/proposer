import hashlib
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.estimation.ai.catalog_loader import load_ai_catalog
from app.estimation.ai.schemas import (
    AiApplicability,
    AiApplication,
    AiScenarioInput,
    AiTarget,
    OversightDisposition,
)
from app.estimation.canonical import canonical_json
from app.estimation.compute.schemas import ComputeBudget, ComputeUsage
from app.estimation.methods.packages import Basis
from app.estimation.risk.schemas import (
    PackageUncertainty,
    RiskAllocation,
    RiskEvent,
    RiskModelInput,
    ScenarioAllowance,
    SharedDriver,
)
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import EngineRunInput, QuotePolicy, ScenarioInput
from tests.engine_run_fixtures import synthetic_input
from tests.fixtures.estimation.pilots import MIXED_PILOTS

BASIS = {"status": "judgment", "note": "Synthetic schema fixture"}
REJECTED = [{"method": "analogy", "reason": "No comparable project exists"}]
INPUT_SHA256 = {
    "synthetic": "2cba5f85bd7bfc4732c75c6be59ce116dbd08cc891c1c8cd378b746ffa364b2b",
    "mixed_small_integration": "66257892f7757e400001b50094f255ce61e9497cadf39ada4285bd913a1d6786",
    "mixed_legacy_modernization": "84381af2d66074fb0fd2341fb1eb590430ad32d5d8f1724f952df329e3adc26e",
    "mixed_feature_implementation": "a83fe7f7b460d205e9a14a54a1c5d682f4948237b34cb7a6346633dccb5c2dd6",
}
OUTPUT_SHA256 = {
    "synthetic": "50d99324e27e7cfe6c5e98090b8a70cb0aa91bd4f957449ef213e23d009c2cd8",
    "mixed_small_integration": "74dbd20819747973c18481737b5c7d95ddd9e943fe25502864f1b70add21e2c7",
    "mixed_legacy_modernization": "e9eb54ef8c5495cbbb4ecf7569bc0e30d284192e7b07057e713e65a59a62291b",
    "mixed_feature_implementation": "1868065682703223d29bab477f8b75cc5ee5e7be388f4fde245c06feedca788d",
}
OVERSIGHT_KEYS = ("ai_oversight.orchestration", "ai_oversight.review", "ai_oversight.rework")


def sfp(**over):
    return {
        "package_id": "WP-001", "title": "Core build", "package_class": "functional",
        "method": "sfp_parametric", "rationale": "Sized from the functional scope",
        "alternatives_rejected": REJECTED, "r_ids": ["R-001"], "boundary": "User functions",
    } | over


def bottom_up(**over):
    line = {
        "coverage_key": "delivery.ci_cd", "role": "devops", "quantity": "2", "unit": "pipeline",
        "hours_per_unit": "8", "basis": BASIS,
    }
    return sfp(
        package_id="WP-002", package_class="delivery", method="bottom_up", r_ids=[], boundary=None,
        covers=["delivery.ci_cd"], lines=[line],
    ) | over


def oversight_package(**over):
    line = {
        "coverage_key": "ai_oversight.review", "role": "senior", "quantity": "1", "unit": "review",
        "hours_per_unit": "4", "basis": BASIS,
    }
    return sfp(
        package_id="WP-003", package_class="ai_oversight", method="bottom_up", r_ids=[], boundary=None,
        covers=["ai_oversight.review"], lines=[line],
    ) | over


def dispositions():
    return [
        OversightDisposition(key=key, disposition="not_applicable", reason="Outside the source measurement")
        for key in OVERSIGHT_KEYS
    ]


def target(**over):
    return {"package_id": "WP-001", "coverage_key": "functional.build", "r_id": "R-001"} | over


def application(**over):
    return {
        "assumption_id": "hypothesis.2x",
        "targets": [target()],
        "transfer_rationale": "The synthetic task boundary matches the assumption hypothesis.",
        "applicability": {"status": "reviewed_scenario", "rationale": "Synthetic transfer review"},
        "oversight": dispositions(),
    } | over


def uncertainty(package_id="WP-001", **over):
    if package_id == "WP-001":
        base = {
            "package_id": package_id, "distribution": "split_lognormal", "p50": "1", "p10": "0.8", "p90": "1.3",
            "basis": BASIS, "driver_id": "market", "loading": "0.5",
        }
    else:
        base = {
            "package_id": package_id, "distribution": "point_mass", "rationale": "No uncertainty in this synthetic fixture",
            "basis": BASIS,
        }
    return base | over


def event(**over):
    return {
        "risk_id": "RSK-001", "title": "Integration delay", "driver": "External interface changes",
        "owner": "Delivery lead", "probability": "0.25", "low_hours": "2", "mode_hours": "4", "high_hours": "8",
        "treatment": "Confirm the interface before build", "allocations": [
            {"package_id": "WP-001", "share": "0.6"}, {"package_id": "WP-002", "share": "0.4"},
        ], "impact_basis": BASIS, "overlap": "separate",
    } | over


def allowance(**over):
    return {
        "hours": "3", "allocations": [{"package_id": "WP-002", "share": "1"}], "basis": BASIS, "risk_ids": [],
    } | over


def risk(**over):
    return {
        "trials": 1000, "seed": 42,
        "packages": [uncertainty(), uncertainty("WP-002"), uncertainty("WP-003")],
        "drivers": [{"driver_id": "market", "title": "Shared market uncertainty"}],
        "events": [event()], "allowances": [allowance()],
    } | over


def usage(usage_id="tokens-in", **over):
    return {
        "usage_id": usage_id, "kind": "input_tokens", "quantity": "1000", "unit": "input_token",
        "price_id": "synthetic.input", "basis": "Synthetic usage forecast",
    } | over


def phase3_run(**over):
    data = synthetic_input().model_dump(mode="python")
    data["packages"] = [sfp(), bottom_up(), oversight_package()]
    data.update(over)
    return EngineRunInput(**data)


def rejects(model, match, **data):
    with pytest.raises(ValidationError, match=match):
        model(**data)


def test_valid_phase3_models_round_trip_with_typed_decimals():
    run = phase3_run(
        ai={"applications": [application()]}, risk_model=risk(),
        compute=[{"purpose": "implementation", "usage": [usage()], "allowance": "2.50"}],
        quote_policy={"percentile": 80},
        scenario={"base_run_id": uuid4(), "comparison_id": uuid4(), "driver": "ai_effect"},
    )
    assert run.ai.applications[0].targets[0].r_id == "R-001"
    assert run.risk_model.packages[0].p10 == Decimal("0.8")
    assert run.compute[0].usage[0].quantity == Decimal("1000")
    assert run.quote_policy == QuotePolicy(percentile=80)
    assert EngineRunInput.model_validate_json(run.model_dump_json()) == run


@pytest.mark.parametrize("model,data", [
    (AiTarget, target(extra="x")),
    (OversightDisposition, {"key": OVERSIGHT_KEYS[0], "disposition": "not_applicable", "reason": "None", "extra": "x"}),
    (AiApplicability, {"status": "unreviewed", "rationale": "Not reviewed", "extra": "x"}),
    (AiApplication, application(extra="x")),
    (AiScenarioInput, {"applications": [], "extra": "x"}),
    (PackageUncertainty, uncertainty(extra="x")),
    (SharedDriver, {"driver_id": "d", "title": "Driver", "extra": "x"}),
    (RiskAllocation, {"package_id": "WP-001", "share": "1", "extra": "x"}),
    (RiskEvent, event(extra="x")),
    (ScenarioAllowance, allowance(extra="x")),
    (RiskModelInput, risk(extra="x")),
    (ComputeUsage, usage(extra="x")),
    (ComputeBudget, {"purpose": "proposal", "usage": [], "extra": "x"}),
    (QuotePolicy, {"extra": "x"}),
    (ScenarioInput, {"base_run_id": uuid4(), "comparison_id": uuid4(), "driver": "no_ai", "extra": "x"}),
])
def test_every_new_model_forbids_unknown_fields(model, data):
    rejects(model, "Extra inputs are not permitted", **data)


@pytest.mark.parametrize("effect", ["0", "-1", "NaN", "Infinity", "-Infinity"])
def test_ai_effect_overrides_reject_nonfinite_zero_and_negative_values(effect):
    rejects(AiApplication, "effect", **application(parameter_type="throughput_multiplier", effect=effect))


@pytest.mark.parametrize("effect", ["0", "-1", "NaN", "Infinity"])
def test_catalog_effects_remain_positive_and_finite(effect):
    assert effect not in {str(item.effect) for item in load_ai_catalog().assumptions.values()}
    rejects(AiApplication, "effect", **application(parameter_type="time_ratio", effect=effect))


def test_ai_override_requires_parameter_type_and_effect_together():
    rejects(AiApplication, "together", **application(effect="2"))
    rejects(AiApplication, "together", **application(parameter_type="time_ratio"))
    value = AiApplication(**application(parameter_type="time_ratio", effect="0.75"))
    assert value.effect == Decimal("0.75")


def test_ai_targets_must_not_overlap_within_or_across_applications():
    rejects(AiScenarioInput, "overlapping AI target", applications=[application(targets=[target(), target()])])
    other = application(assumption_id="hypothesis.5x")
    rejects(AiScenarioInput, "overlapping AI target", applications=[application(), other])
    valid = AiScenarioInput(applications=[application(), application(
        assumption_id="hypothesis.5x", targets=[target(r_id="R-002")],
    )])
    assert len(valid.applications) == 2


def test_ai_oversight_has_each_key_exactly_once():
    rejects(AiApplication, "exactly three", **application(oversight=dispositions()[:2]))
    duplicate = [dispositions()[0], dispositions()[0], dispositions()[2]]
    rejects(AiApplication, "exactly once", **application(oversight=duplicate))


@pytest.mark.parametrize("disposition", ["source_included", "package", "not_applicable"])
def test_oversight_disposition_shapes(disposition):
    raw = {"key": OVERSIGHT_KEYS[0], "disposition": disposition, "reason": "Synthetic disposition basis"}
    if disposition == "package":
        raw["package_id"] = "WP-003"
    assert OversightDisposition(**raw).disposition == disposition


def test_oversight_package_id_only_with_package_disposition():
    rejects(OversightDisposition, "requires package_id", key=OVERSIGHT_KEYS[0], disposition="package", reason="Named package")
    rejects(OversightDisposition, "only allowed", key=OVERSIGHT_KEYS[0], disposition="not_applicable", reason="None", package_id="WP-003")


def test_unknown_ai_target_and_oversight_packages_are_rejected():
    with pytest.raises(ValidationError, match="unknown AI target package"):
        phase3_run(ai={"applications": [application(targets=[target(package_id="WP-099")])]})
    named = dispositions()
    named[1] = OversightDisposition(key=OVERSIGHT_KEYS[1], disposition="package", package_id="WP-099", reason="Named review")
    with pytest.raises(ValidationError, match="unknown oversight package"):
        phase3_run(ai={"applications": [application(oversight=named)]})


def test_oversight_package_must_cover_the_named_key():
    named = dispositions()
    named[0] = OversightDisposition(key=OVERSIGHT_KEYS[0], disposition="package", package_id="WP-003", reason="Named orchestration")
    with pytest.raises(ValidationError, match="does not cover ai_oversight.orchestration"):
        phase3_run(ai={"applications": [application(oversight=named)]})


@pytest.mark.parametrize("coverage_key", ["functional.plan", "functional.test", "functional.implement", "delivery.ci_cd"])
def test_sfp_ai_target_only_supports_selected_activities(coverage_key):
    with pytest.raises(ValidationError, match="SFP AI coverage_key"):
        phase3_run(ai={"applications": [application(targets=[target(coverage_key=coverage_key)])]})


def test_sfp_ai_target_requires_one_known_requirement():
    with pytest.raises(ValidationError, match="requires r_id"):
        phase3_run(ai={"applications": [application(targets=[target(r_id=None)])]})
    with pytest.raises(ValidationError, match="unknown requirement"):
        phase3_run(ai={"applications": [application(targets=[target(r_id="R-999")])]})


def test_bottom_up_target_forbids_r_id_and_requires_a_covered_line_key():
    with pytest.raises(ValidationError, match="non-SFP AI target takes no r_id"):
        phase3_run(ai={"applications": [application(targets=[target(package_id="WP-002", coverage_key="delivery.ci_cd")])]})
    with pytest.raises(ValidationError, match="no bottom_up line"):
        phase3_run(ai={"applications": [application(targets=[target(package_id="WP-002", coverage_key="delivery.other", r_id=None)])]})
    with pytest.raises(ValidationError, match="no bottom_up line"):
        phase3_run(
            packages=[sfp(), bottom_up(covers=["delivery.ci_cd", "delivery.other"]), oversight_package()],
            ai={"applications": [application(targets=[target(package_id="WP-002", coverage_key="delivery.other", r_id=None)])]},
        )


def test_analogy_and_expert_packages_cannot_be_ai_targets_without_decomposition():
    raw = bottom_up(method="analogy", lines=[], comparables=[{
        "project_ref": "SYN-1", "version": "v1", "actuals_status": "missing", "scope_note": "Synthetic comparable",
    }], role_split={"senior": "1"})
    with pytest.raises(ValidationError, match="requires sfp_parametric or bottom_up"):
        phase3_run(packages=[sfp(), raw], ai={"applications": [application(targets=[target(package_id="WP-002", coverage_key="delivery.ci_cd", r_id=None)])]})


@pytest.mark.parametrize("field,updates", [
    ("p10", {"p10": "0"}), ("p10", {"p10": "-1"}), ("p10", {"p10": "NaN"}),
    ("p90", {"p90": "0"}), ("p90", {"p90": "Infinity"}),
])
def test_split_lognormal_bounds_are_positive_and_finite(field, updates):
    rejects(PackageUncertainty, field, **uncertainty(**updates))


@pytest.mark.parametrize("updates", [
    {"p50": "0.9"}, {"p50": "1.1"}, {"p10": "1"}, {"p90": "1"}, {"p10": "1.4", "p90": "1.3"},
    {"p10": None}, {"p90": None},
])
def test_split_lognormal_is_ordered_around_required_p50_one(updates):
    rejects(PackageUncertainty, "split_lognormal", **uncertainty(**updates))


def test_point_mass_requires_rationale_and_forbids_distribution_parameters():
    rejects(PackageUncertainty, "rationale", **uncertainty(distribution="point_mass", rationale=None))
    rejects(PackageUncertainty, "point_mass", **uncertainty(distribution="point_mass", rationale="Fixed synthetic estimate"))
    rejects(PackageUncertainty, "point_mass", **uncertainty("WP-002", rationale=None))
    rejects(PackageUncertainty, "point_mass", **uncertainty("WP-002", p10="0.9", p90="1.1"))
    rejects(PackageUncertainty, "point_mass", **uncertainty("WP-002", driver_id="market", loading="0.5"))


def test_shared_loading_is_bounded_and_point_mass_defaults_to_no_loading():
    rejects(PackageUncertainty, "loading", **uncertainty(loading="1.01"))
    rejects(PackageUncertainty, "loading", **uncertainty(loading="-1.01"))
    rejects(PackageUncertainty, "loading", **uncertainty(loading="NaN"))
    rejects(PackageUncertainty, "requires driver_id", **uncertainty(driver_id=None, loading="0.5"))
    assert PackageUncertainty(**uncertainty("WP-002")).loading == Decimal(0)


def test_triangular_hours_probability_and_allocations_are_validated():
    rejects(RiskEvent, "low_hours <= mode_hours <= high_hours", **event(low_hours="5"))
    rejects(RiskEvent, "low_hours <= mode_hours <= high_hours", **event(mode_hours="9"))
    rejects(RiskEvent, "low_hours", **event(low_hours="-1"))
    rejects(RiskEvent, "probability", **event(probability="1.1"))
    rejects(RiskEvent, "probability", **event(probability="-0.1"))
    rejects(RiskEvent, "probability", **event(probability="NaN"))
    rejects(RiskEvent, "sum to exactly 1", **event(allocations=[{"package_id": "WP-001", "share": "0.5"}]))
    rejects(RiskEvent, "duplicate package allocation", **event(allocations=[
        {"package_id": "WP-001", "share": "0.5"}, {"package_id": "WP-001", "share": "0.5"},
    ]))
    rejects(ScenarioAllowance, "sum to exactly 1", **allowance(allocations=[{"package_id": "WP-001", "share": "0.9"}]))


def test_risk_ids_driver_ids_and_package_uncertainty_are_unique_and_complete():
    rejects(RiskModelInput, "duplicate package uncertainty", **risk(packages=[uncertainty(), uncertainty()]))
    rejects(RiskModelInput, "duplicate shared driver", **risk(drivers=[
        {"driver_id": "market", "title": "One"}, {"driver_id": "market", "title": "Two"},
    ]))
    rejects(RiskModelInput, "duplicate risk event", **risk(events=[event(), event()]))
    rejects(RiskModelInput, "unknown shared driver", **risk(packages=[
        uncertainty(driver_id="missing"), uncertainty("WP-002"), uncertainty("WP-003"),
    ]))
    rejects(RiskModelInput, "unknown risk allocation package", **risk(events=[event(allocations=[{"package_id": "WP-099", "share": "1"}])]))
    rejects(RiskModelInput, "unknown risk allocation package", **risk(allowances=[allowance(allocations=[{"package_id": "WP-099", "share": "1"}])]))
    rejects(RiskModelInput, "unknown covered risk", **risk(allowances=[allowance(risk_ids=["RSK-999"])]))


def test_allowance_risk_coverage_is_unique_within_and_across_allowances():
    rejects(RiskModelInput, "duplicate covered risk", **risk(allowances=[allowance(risk_ids=["RSK-001", "RSK-001"])]))
    rejects(RiskModelInput, "covered by multiple allowances", **risk(allowances=[
        allowance(risk_ids=["RSK-001"]), allowance(risk_ids=["RSK-001"]),
    ]))


def test_event_and_allowance_covering_same_risk_is_duplicate_contingency():
    rejects(RiskModelInput, "duplicate contingency", **risk(allowances=[allowance(risk_ids=["RSK-001"])]))


def test_engine_requires_exactly_one_uncertainty_for_every_work_package():
    with pytest.raises(ValidationError, match="missing package uncertainty: WP-003"):
        phase3_run(risk_model=risk(packages=[uncertainty(), uncertainty("WP-002")]))
    with pytest.raises(ValidationError, match="unknown package uncertainty: WP-099"):
        phase3_run(risk_model=risk(packages=[uncertainty(), uncertainty("WP-002"), uncertainty("WP-003"), uncertainty("WP-099")]))


def test_risk_trials_and_seed_are_typed_and_bounded():
    rejects(RiskModelInput, "trials", **risk(trials=0))
    rejects(RiskModelInput, "seed", **risk(seed=-1))
    rejects(RiskModelInput, "seed", **risk(seed=2**64))
    assert RiskModelInput(**risk(trials=None, seed=None)).trials is None


@pytest.mark.parametrize("purpose", ["proposal", "implementation", "operation"])
def test_compute_purposes_and_usage_kinds(purpose):
    budget = ComputeBudget(purpose=purpose, usage=[ComputeUsage(**usage())], allowance=Decimal("2.5"))
    assert budget.purpose == purpose
    for kind in ("input_tokens", "output_tokens", "cached_input_tokens", "calls", "retries", "tool_calls", "gpu_runtime", "storage", "egress"):
        assert ComputeUsage(**usage(kind=kind)).kind == kind


def test_compute_quantities_and_allowances_are_finite_and_nonnegative():
    for value in ("-1", "NaN", "Infinity"):
        rejects(ComputeUsage, "quantity", **usage(quantity=value))
    rejects(ComputeBudget, "allowance", purpose="proposal", allowance="-1")
    rejects(ComputeBudget, "allowance", purpose="proposal", allowance="NaN")
    assert ComputeUsage(**usage(quantity=None, price_id=None, basis="Usage is not yet known")).quantity is None


def test_unknown_compute_quantity_requires_a_basis_note():
    rejects(ComputeUsage, "basis", **usage(quantity=None, basis=None))
    rejects(ComputeUsage, "basis", **usage(quantity=None, basis="   "))
    assert ComputeUsage(**usage(quantity="1", basis=None)).quantity == Decimal(1)


def test_duplicate_compute_usage_within_budget_and_across_run_are_rejected():
    rejects(ComputeBudget, "duplicate compute usage", purpose="proposal", usage=[usage(), usage()])
    with pytest.raises(ValidationError, match="duplicate compute purpose"):
        phase3_run(compute=[{"purpose": "proposal"}, {"purpose": "proposal"}])
    with pytest.raises(ValidationError, match="duplicate compute usage"):
        phase3_run(compute=[{"purpose": "proposal", "usage": [usage()]}, {"purpose": "operation", "usage": [usage()]}])


def test_quote_policy_defaults_to_p70_and_only_allows_supported_percentiles():
    assert QuotePolicy().version == "quote.v1"
    assert QuotePolicy().percentile == 70
    assert QuotePolicy(percentile=50).percentile == 50
    assert QuotePolicy(percentile=80).percentile == 80
    rejects(QuotePolicy, "percentile", percentile=60)
    rejects(QuotePolicy, "version", version="quote.v2")


def test_scenario_metadata_is_typed_for_internal_comparisons():
    base_id, comparison_id = uuid4(), uuid4()
    scenario = ScenarioInput(base_run_id=base_id, comparison_id=comparison_id, driver="risk_probability")
    assert scenario.base_run_id == base_id and scenario.comparison_id == comparison_id
    rejects(ScenarioInput, "driver", base_run_id=base_id, comparison_id=comparison_id, driver="arbitrary_override")


@pytest.mark.parametrize("field,value", [
    ("ai", {"applications": []}),
    ("risk_model", {"packages": [uncertainty()], "drivers": [{"driver_id": "market", "title": "Market"}]}),
    ("compute", [{"purpose": "proposal"}]),
    ("quote_policy", {}),
    ("scenario", {"base_run_id": uuid4(), "comparison_id": uuid4(), "driver": "no_ai"}),
])
def test_every_phase3_field_requires_work_packages(field, value):
    data = synthetic_input().model_dump(mode="python")
    with pytest.raises(ValidationError, match="require work packages"):
        EngineRunInput(**(data | {field: value}))


@pytest.mark.parametrize("text", ["Costs $5", "Saves 20%", "Takes 12 hours", "About 8h"])
def test_new_narrative_fields_carry_no_figures(text):
    rejects(AiApplicability, "must not carry money", status="unreviewed", rationale=text)
    rejects(AiApplication, "must not carry money", **application(transfer_rationale=text))
    rejects(PackageUncertainty, "must not carry money", **uncertainty("WP-002", rationale=text))
    rejects(RiskEvent, "must not carry money", **event(treatment=text))
    rejects(ComputeUsage, "must not carry money", **usage(quantity=None, basis=text))


def test_phase3_fields_round_trip_only_when_present():
    run = phase3_run(quote_policy={})
    dumped = run.model_dump(mode="json")
    assert dumped["quote_policy"] == {"version": "quote.v1", "percentile": 70}
    assert "ai" not in dumped and "risk_model" not in dumped and "compute" not in dumped and "scenario" not in dumped
    assert EngineRunInput.model_validate(dumped) == run


@pytest.mark.parametrize("name", list(INPUT_SHA256))
def test_legacy_and_phase2_input_dump_bytes_are_unchanged(name):
    data = synthetic_input() if name == "synthetic" else MIXED_PILOTS[name]()
    dumped = data.model_dump_json()
    assert hashlib.sha256(dumped.encode()).hexdigest() == INPUT_SHA256[name]
    assert not {"ai", "risk_model", "compute", "quote_policy", "scenario"} & set(data.model_dump())


@pytest.mark.parametrize("name", list(OUTPUT_SHA256))
def test_legacy_and_phase2_output_bytes_are_unchanged(name):
    data = synthetic_input() if name == "synthetic" else MIXED_PILOTS[name]()
    result = run_engines(data)
    assert result.status == "complete", result.reason
    assert hashlib.sha256(canonical_json(result.outputs).encode()).hexdigest() == OUTPUT_SHA256[name]
