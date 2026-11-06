from decimal import Decimal
from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from app.estimation.canonical import canonical_json
from app.estimation.engine.estimate import ROLES
from app.estimation.methods.packages import (
    Basis, BottomUpLine, Comparable, CostInputs, CostItem, Exclusion, JudgmentBasis, Role, WorkPackageInput)
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import CapacitySettings, EngineRunInput, PlanLineInput, PlanMilestoneInput
from tests.engine_run_fixtures import synthetic_input

FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "synthetic_outputs.json"
BASIS = {"status": "judgment", "note": "Owner estimate"}
REJECTED = [{"method": "analogy", "reason": "No comparable project exists"}]


def package(**over) -> dict:
    base = {"package_id": "WP-001", "title": "Core build", "package_class": "functional", "method": "sfp_parametric",
            "rationale": "Sized from the functional scope", "alternatives_rejected": REJECTED,
            "r_ids": ["R-001"], "boundary": "All user-facing functions"}
    return base | over


def bottom_up(**over) -> dict:
    line = {"coverage_key": "delivery.ci_cd", "role": "devops", "quantity": "2", "unit": "pipeline",
            "hours_per_unit": "8", "basis": BASIS}
    return package(package_id="WP-002", package_class="delivery", method="bottom_up", r_ids=[], boundary=None,
                   covers=["delivery.ci_cd"], lines=[line]) | over


def analogy(**over) -> dict:
    comparable = {"project_ref": "PRJ-1", "version": "1", "actual_hours": "400", "actuals_status": "reviewed",
                  "scope_note": "Similar portal"}
    return package(package_id="WP-003", package_class="nfr", method="analogy", r_ids=[], boundary=None,
                   covers=["nfr.security"], comparables=[comparable], role_split={"senior": "0.5", "engineer_qa": "0.5"}) | over


def judgment(**over) -> dict:
    basis = {"estimator": "Owner", "assumptions": ["Vendor API is stable"], "low_hours": "10", "likely_hours": "20",
             "high_hours": "40", "validation_action": "Confirm with vendor"}
    return package(package_id="WP-004", package_class="delivery", method="expert_judgment", r_ids=[], boundary=None,
                   covers=["delivery.training"], judgment=basis, role_split={"senior": "1"}) | over


def make(**over):
    return WorkPackageInput(**over)


def rejects(match: str, **kw):
    with pytest.raises(ValidationError, match=match):
        WorkPackageInput(**kw)


def with_packages(*packages, **over) -> EngineRunInput:
    data = synthetic_input().model_dump(mode="python")
    data["packages"] = list(packages)
    data.update(over)
    return EngineRunInput(**data)


def test_role_literal_matches_engine_roles():
    assert set(get_args(Role)) == set(ROLES)


def test_valid_packages_of_every_method():
    for raw in (package(), bottom_up(), analogy(), judgment()):
        assert make(**raw).package_id == raw["package_id"]


def test_package_id_pattern_and_unknown_fields():
    rejects("String should match", **package(package_id="WP-1"))
    rejects("Extra inputs", **package(surprise=1))
    rejects("at least 1", **package(alternatives_rejected=[]))


def test_sfp_needs_boundary_and_r_ids_and_nothing_else():
    rejects("needs a boundary", **package(boundary=None))
    rejects("at least one r_id", **package(r_ids=[], package_class="nfr"))
    rejects("takes no covers", **package(covers=["delivery.ci_cd"]))
    rejects("takes no covers", **package(lines=bottom_up()["lines"]))
    rejects("takes no covers", **package(comparables=analogy()["comparables"]))
    rejects("takes no covers", **package(judgment=judgment()["judgment"]))
    rejects("no role_split", **package(role_split={"senior": "1"}))
    rejects(r"WP-001: an sfp_parametric package takes no wait_weeks \(waits apply to the other methods' packages\)",
            **package(wait_weeks="2"))


def test_bottom_up_needs_lines_and_covers():
    rejects("at least one line", **bottom_up(lines=[]))
    rejects("at least one covers", **bottom_up(covers=[]))
    rejects("not a role_split", **bottom_up(role_split={"senior": "1"}))
    rejects("another method", **bottom_up(comparables=analogy()["comparables"]))


def test_analogy_needs_comparables_split_and_covers():
    rejects("at least one comparable", **analogy(comparables=[]))
    rejects("needs a role_split", **analogy(role_split=None))
    rejects("at least one covers", **analogy(covers=[]))


def test_expert_judgment_needs_judgment_split_and_covers():
    rejects("needs a judgment", **judgment(judgment=None))
    rejects("needs a role_split", **judgment(role_split=None))
    rejects("at least one covers", **judgment(covers=[]))


def test_judgment_hours_ordered():
    basis = judgment()["judgment"] | {"low_hours": "30"}
    rejects("low <= likely <= high", **judgment(judgment=basis))
    rejects("at least 1", **judgment(judgment=judgment()["judgment"] | {"assumptions": []}))
    rejects("greater than 0", **judgment(judgment=judgment()["judgment"] | {"low_hours": "0"}))


def test_role_split_must_sum_to_exactly_one():
    rejects("sum to exactly 1", **analogy(role_split={"senior": "0.5", "engineer_qa": "0.4"}))
    rejects("sum to exactly 1", **analogy(role_split={"senior": "0.6", "engineer_qa": "0.6"}))
    rejects("greater than 0", **analogy(role_split={"senior": "1.5", "engineer_qa": "-0.5"}))
    rejects("Input should be", **analogy(role_split={"manager": "1"}))
    assert make(**analogy(role_split={"senior": "0.25", "engineer_qa": "0.25", "devops": "0.5"}))


def test_functional_package_needs_r_ids():
    rejects("functional package needs", **bottom_up(package_class="functional"))
    assert make(**bottom_up(package_class="functional", r_ids=["R-001"]))


def test_cohort_id_only_on_sfp():
    assert make(**package(cohort_id="dotnet2021"))
    rejects("only allowed on an sfp_parametric", **bottom_up(cohort_id="dotnet2021"))


@pytest.mark.parametrize("field", ["title", "rationale"])
@pytest.mark.parametrize("text", ["Costs $5", "Saves 20%", "Takes 12 hours", "About 8h"])
def test_titles_and_rationales_carry_no_figures(field, text):
    rejects("must not carry money", **package(**{field: text}))


def test_text_limits_and_other_free_text():
    rejects("at most 120", **package(title="x" * 121))
    rejects("at most 500", **package(rationale="x" * 501))
    rejects("must not carry money", **package(alternatives_rejected=[{"method": "analogy", "reason": "Costs $9"}]))
    rejects("must not carry money", **bottom_up(lines=[bottom_up()["lines"][0] | {"basis": {"status": "judgment", "note": "50%"}}]))


def test_line_values_validated():
    for bad, message in (({"quantity": "0"}, "greater than 0"), ({"hours_per_unit": "-1"}, "greater than 0"),
                         ({"unit": ""}, "at least 1"), ({"unit": "u" * 41}, "at most 40")):
        rejects(message, **bottom_up(lines=[bottom_up()["lines"][0] | bad]))
    rejects("Input should be", **bottom_up(lines=[bottom_up()["lines"][0] | {"role": "pm"}]))
    rejects("greater than or equal to 0", **package(wait_weeks="-1"))


def test_models_are_strict_and_reusable():
    assert Basis(status="measured", note="From logs").locator is None
    assert BottomUpLine(coverage_key="k", role="senior", quantity=1, unit="u", hours_per_unit=1, basis=BASIS).quantity == Decimal(1)
    assert Comparable(project_ref="p", version="1", actuals_status="missing", scope_note="n").actual_hours is None
    with pytest.raises(ValidationError):
        Comparable(project_ref="p", version="1", actual_hours=0, actuals_status="reviewed", scope_note="n")
    with pytest.raises(ValidationError):
        Exclusion(coverage_key="k", responsibility="someone", reason="r")
    with pytest.raises(ValidationError):
        CostItem(label="Hosting", amount=-1, basis=BASIS)
    assert JudgmentBasis  # exported


# --- EngineRunInput ------------------------------------------------------------------------------------------

def test_valid_run_with_packages():
    run = with_packages(package(), bottom_up(), exclusions=[Exclusion(coverage_key="x.y", r_ids=["R-001"], responsibility="client", reason="Client hosts")],
                        costs=CostInputs(external=[CostItem(label="Hosting", amount=100, basis=Basis(**BASIS))]))
    assert [p.package_id for p in run.packages] == ["WP-001", "WP-002"]


def test_duplicate_package_ids_rejected():
    with pytest.raises(ValidationError, match="duplicate package ids"):
        with_packages(package(), bottom_up(package_id="WP-001"))


def test_two_sfp_packages_rejected():
    with pytest.raises(ValidationError, match="at most one sfp_parametric"):
        with_packages(package(), package(package_id="WP-009", r_ids=["R-002"]))


def test_unknown_requirement_rejected():
    with pytest.raises(ValidationError, match="unknown requirements: R-999"):
        with_packages(package(r_ids=["R-999"]))
    with pytest.raises(ValidationError, match="unknown requirements: R-999"):
        with_packages(package(), exclusions=[Exclusion(coverage_key="x.y", r_ids=["R-999"], responsibility="client", reason="r")])


def test_exclusions_or_costs_without_packages_rejected():
    data = synthetic_input().model_dump(mode="python")
    with pytest.raises(ValidationError, match="need work packages"):
        EngineRunInput(**(data | {"exclusions": [Exclusion(coverage_key="x.y", responsibility="client", reason="r")]}))
    with pytest.raises(ValidationError, match="need work packages"):
        EngineRunInput(**(data | {"costs": CostInputs()}))


def test_milestone_plan_with_packages_rejected():
    plan = [PlanMilestoneInput(label="One", lines=[PlanLineInput(r_ids="rest", activities="all")])]
    data = synthetic_input(milestone_plan=plan).model_dump(mode="python")
    with pytest.raises(ValidationError, match="not supported with work packages"):
        EngineRunInput(**(data | {"packages": [package()]}))


def test_depends_on_must_name_known_ids():
    assert with_packages(package(depends_on=["R-002"]), bottom_up(depends_on=["WP-001"]))
    with pytest.raises(ValidationError, match="depends_on names unknown ids: WP-099"):
        with_packages(package(depends_on=["WP-099"]))
    with pytest.raises(ValidationError, match="depends_on names unknown ids: R-999"):
        with_packages(package(depends_on=["R-999"]))


def test_new_settings():
    data = synthetic_input().model_dump(mode="python")
    assert synthetic_input().estimate.lane == "software_implementation"
    capacity = data["capacity"] | {"role_availability": {"senior": "20"}}
    assert CapacitySettings(**capacity).role_availability == {"senior": Decimal(20)}
    with pytest.raises(ValidationError, match="greater than 0"):
        CapacitySettings(**(data["capacity"] | {"role_availability": {"senior": "0"}}))
    with pytest.raises(ValidationError):
        CapacitySettings(**(data["capacity"] | {"role_availability": {"manager": "5"}}))


def test_legacy_input_dump_unchanged_outputs():
    assert canonical_json(run_engines(synthetic_input()).outputs) == FIXTURE.read_text(encoding="utf-8")


def test_bottom_up_line_coverage_key_must_be_in_covers():
    second = {"coverage_key": "delivery.environments", "role": "devops", "quantity": "1", "unit": "environment",
              "hours_per_unit": "6", "basis": BASIS}
    first = bottom_up()["lines"][0]
    assert make(**bottom_up(covers=["delivery.ci_cd", "delivery.environments"], lines=[first, second]))
    rejects("WP-002: line 2 coverage_key delivery.environments is not in covers",
            **bottom_up(lines=[first, second]))
    rejects("WP-002: line 1 coverage_key delivery.ci_cd is not in covers", **bottom_up(covers=["delivery.handoff"]))


def test_role_availability_and_lane_need_work_packages():
    data = synthetic_input().model_dump(mode="python")
    available = data | {"capacity": data["capacity"] | {"role_availability": {"senior": Decimal(20)}}}
    with pytest.raises(ValidationError, match="capacity.role_availability needs work packages"):
        EngineRunInput(**available)
    modern = data | {"estimate": data["estimate"] | {"lane": "modernization_integration"}}
    with pytest.raises(ValidationError, match="estimate.lane needs work packages"):
        EngineRunInput(**modern)
    assert EngineRunInput(**(data | {"estimate": data["estimate"] | {"lane": "software_implementation"}}))
    assert with_packages(package(), capacity=available["capacity"], estimate=modern["estimate"])
