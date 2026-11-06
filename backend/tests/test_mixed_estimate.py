# backend/tests/test_mixed_estimate.py
"""Mixed-method aggregation (MET-01, MET-04): an SFP package plus bottom-up and judgment packages, one cone, one
allocation and one milestone set. Hand-checkable against a direct build_estimate of the SFP scope."""
from datetime import date
from decimal import Decimal as D

import pytest

from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import ROLES, EstimateOptions, build_estimate
from app.estimation.engine.schemas import (
    ElementaryProcess, FunctionList, ItemClassification, LogicalFile, Requirement, UncertaintyFlags,
)
from app.estimation.engine.uncertainty import multiplier
from app.estimation.methods.aggregate import build_mixed_estimate
from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.packages import WorkPackageInput
from app.estimation.registry import Registry, registry
from app.services.engine_runs.schemas import CapacitySettings, EngineRunInput, EstimateSettings, Maturity, RequirementInput
from tests.fixtures.estimation.pilots import feature_implementation

REJ = [{"method": "analogy", "reason": "no comparable project on record"}]
JUDGED = {"status": "judgment", "note": "estimator experience"}
FUNCTIONAL_KEYS = [f"functional.{a}" for a in ("plan", "specify", "design", "build", "test", "implement")]


def sfp_package(r_ids=("R-001", "R-002", "R-003"), **extra) -> WorkPackageInput:
    return WorkPackageInput(**{"package_id": "WP-001", "title": "Application features", "package_class": "functional",
                               "method": "sfp_parametric", "rationale": "The features are countable user functions.",
                               "alternatives_rejected": REJ, "r_ids": list(r_ids),
                               "boundary": "The web application and its database.", **extra})


def delivery_package(**extra) -> WorkPackageInput:
    """Environments two x eight, CI/CD one x sixteen, hand-off one x eight: forty devops hours."""
    def line(key, qty, rate, unit):
        return {"coverage_key": key, "role": "devops", "quantity": D(qty), "unit": unit, "hours_per_unit": D(rate),
                "basis": JUDGED}
    return WorkPackageInput(**{"package_id": "WP-002", "title": "Delivery setup", "package_class": "delivery",
                               "method": "bottom_up", "rationale": "Known tasks with known effort.",
                               "alternatives_rejected": REJ,
                               "covers": ["delivery.environments", "delivery.ci_cd", "delivery.handoff"],
                               "lines": [line("delivery.environments", 2, 8, "environment"),
                                         line("delivery.ci_cd", 1, 16, "pipeline"),
                                         line("delivery.handoff", 1, 8, "session")], **extra})


def security_package(**extra) -> WorkPackageInput:
    return WorkPackageInput(**{"package_id": "WP-003", "title": "Security review", "package_class": "nfr",
                               "method": "expert_judgment", "rationale": "No benchmark covers this review.",
                               "alternatives_rejected": REJ, "covers": ["nfr.security"],
                               "role_split": {"senior": D(1)},
                               "judgment": {"estimator": "Lead engineer", "assumptions": ["one review round"],
                                            "low_hours": D(16), "likely_hours": D(24), "high_hours": D(40),
                                            "validation_action": "Compare with the next security review."}, **extra})


def case(packages=None, *, depends=None, **kw):
    data = feature_implementation()
    requirements = [i.requirement for i in data.requirements]
    packages = packages if packages is not None else [sfp_package(), delivery_package(), security_package()]
    options = EstimateOptions(priced_state="apd")
    mixed = build_mixed_estimate(requirements, data.runs[0], data.classifications[0], packages, kw.get("exclusions", []),
                                 "software_implementation", registry(), load_catalog(), options, depends or {})
    return mixed, data, options


def tiny_integration() -> EngineRunInput:
    """Synthetic acceptance fixture: one requirement, 1 ILF + 2 EI = 7 + 2 x 4.6 = 16.2 SFP (below 25, no table).
    Shaped like tests/fixtures/estimation/pilots.py `_pilot`; Task 13 moves it there."""
    r_id, title = "R-001", "Order feed"
    lf = LogicalFile(lf_id="LF-R-001-1", name=f"{title} records alpha", kind="ILF", r_ids=[r_id],
                     quote=f"The {title.lower()} system keeps alpha records for {r_id}.", provenance="client_stated")
    eps = [ElementaryProcess(ep_id=f"EP-R-001-{j}", name=f"{title} {word} {j}", subtype="EI", maintains=[lf.lf_id],
                             r_ids=[r_id], quote=f"Users of {title.lower()} can perform the {word} EI function {j} for {r_id}.",
                             provenance="client_stated") for j, word in ((1, "alpha"), (2, "bravo"))]
    classes = [ItemClassification(item_id=i, ai_activity_class="feature_code", complexity="nominal")
               for i in (lf.lf_id, *(e.ep_id for e in eps))]
    function_list = FunctionList(logical_files=[lf], elementary_processes=eps)
    return EngineRunInput(
        requirements=[RequirementInput(requirement=Requirement(r_id=r_id, provenance="client_stated"), title=title)],
        runs=[function_list] * 3, classifications=[classes] * 3,
        maturity=Maturity(state="apd", evidence="Synthetic acceptance fixture scope.", sources=["pilot"]),
        estimate=EstimateSettings(),
        capacity=CapacitySettings(start_date=date(2026, 11, 2), paces=[D("30")], resources_min=1, resources_max=3),
    )


def functional_bottom_up(r_ids=("R-001",)) -> WorkPackageInput:
    line = {"coverage_key": "functional.build", "role": "engineer_qa", "quantity": D(4), "unit": "screen",
            "hours_per_unit": D(10), "basis": JUDGED}
    return WorkPackageInput(package_id="WP-001", title="Order feed build", package_class="functional", method="bottom_up",
                            rationale="Too small for a published benchmark.", alternatives_rejected=REJ,
                            r_ids=list(r_ids), covers=FUNCTIONAL_KEYS, lines=[line])


def tiny_case(packages):
    data = tiny_integration()
    return build_mixed_estimate([i.requirement for i in data.requirements], data.runs[0], data.classifications[0],
                                packages, [], "software_implementation", registry(), load_catalog(),
                                EstimateOptions(priced_state="apd"), {})


def test_base_is_sfp_base_plus_packages():
    mixed, data, options = case()
    direct = build_estimate([i.requirement for i in data.requirements], data.runs[0], data.classifications[0], registry(),
                            options)
    assert mixed.sfp.base == direct.base
    assert mixed.base == direct.base + D(40) + D(24)
    assert mixed.base_by_line["WP-002"] == D(40) and mixed.base_by_line["WP-003"] == D(24)
    assert mixed.line_order == ["R-001", "R-002", "R-003", "WP-002", "WP-003"]
    assert mixed.line_package == {"R-001": "WP-001", "R-002": "WP-001", "R-003": "WP-001", "WP-002": "WP-002",
                                  "WP-003": "WP-003"}
    assert mixed.size == D("127.0") and mixed.benchmark.selected == "isbsg_sar2010_t7_team_1_4"
    assert [p.method for p in mixed.packages] == ["sfp_parametric", "bottom_up", "expert_judgment"]
    assert mixed.packages[0].base_hours == direct.base


def test_totals_use_maturity_multiplier():
    mixed, _, _ = case()
    reg = registry()
    for p in (50, 70, 80):
        assert mixed.totals[p] == mixed.base * multiplier("apd", p, reg)


def test_package_lines_take_policy_cv():
    mixed, _, _ = case()
    reg = registry()
    assert mixed.cv_class_by_line["WP-002"] == "low" and mixed.cv_by_line["WP-002"] == reg["cv.low"]
    assert mixed.cv_class_by_line["WP-003"] == "low"


def test_package_cv_takes_highest_linked_flag_class():
    data = feature_implementation()
    flagged = data.requirements[1].requirement.model_copy(update={"flags": UncertaintyFlags(derived=True, new_technology=True)})
    requirements = [data.requirements[0].requirement, flagged, data.requirements[2].requirement]
    security = security_package(r_ids=["R-001", "R-002"])
    mixed = build_mixed_estimate(requirements, data.runs[0], data.classifications[0],
                                 [sfp_package(), delivery_package(), security], [], "software_implementation",
                                 registry(), load_catalog(), EstimateOptions(priced_state="apd"), {})
    assert mixed.cv_class_by_line["WP-003"] == "high" and mixed.cv_class_by_line["R-002"] == "high"


def test_line_hours_sum_to_totals():
    mixed, _, _ = case()
    for p in (50, 70, 80):
        assert abs(sum(mixed.line_hours[p].values(), D(0)) - mixed.totals[p]) < D("1e-20")
    assert mixed.line_hours[50] == mixed.base_by_line


def test_displayed_rounds_hierarchically():
    mixed, _, _ = case()
    for p in (50, 70, 80):
        shown = mixed.displayed[p]
        assert shown.total == mixed.totals[p].quantize(D("0.1"), rounding="ROUND_HALF_UP")
        assert sum(shown.requirements.values(), D(0)) == shown.total
        assert sum(shown.milestones.values(), D(0)) == shown.total
        assert list(shown.requirements) == mixed.line_order  # one milestone here: line order
    groups = mixed.displayed_milestone_requirements(70)
    assert [k for _, lines in groups for k, _ in lines] == mixed.line_order
    with pytest.raises(EstimationError, match="P90 was not computed"):
        mixed.displayed_milestone_requirements(90)


def test_role_hours_add_up():
    mixed, data, options = case()
    direct = build_estimate([i.requirement for i in data.requirements], data.runs[0], data.classifications[0], registry(),
                            options)
    assert set(mixed.role_hours) == set(ROLES)
    assert mixed.role_hours["devops"] == direct.role_hours["devops"] + D(40)
    assert mixed.role_hours["senior"] == direct.role_hours["senior"] + D(24)
    assert abs(sum(mixed.role_hours.values(), D(0)) - mixed.base) < D("1e-20")  # 28-digit sums


def test_package_dependencies_order_milestones():
    # Small cut so every line is its own milestone; the order follows the dependencies, not the input order.
    class OneHourCut(Registry):
        def __getitem__(self, key):
            return D(1) if key == "milestone.cut_hours" else super().__getitem__(key)

    cut = OneHourCut(registry()._constants)
    data = feature_implementation()
    requirements = [i.requirement for i in data.requirements]
    packages = [sfp_package(), delivery_package(depends_on=["WP-003"]), security_package(depends_on=["R-002"])]
    mixed = build_mixed_estimate(requirements, data.runs[0], data.classifications[0], packages, [],
                                 "software_implementation", cut, load_catalog(), EstimateOptions(priced_state="apd"),
                                 {"R-001": {"WP-002"}})
    assert mixed.dependencies == {"WP-002": {"WP-003"}, "WP-003": {"R-002"}, "R-001": {"WP-002"}}
    assert mixed.milestone_groups == [["R-002"], ["R-003"], ["WP-003"], ["WP-002"], ["R-001"]]


def test_dependency_cycle_stops_needs_review():
    packages = [sfp_package(depends_on=["WP-002"]), delivery_package(depends_on=["R-001"]), security_package()]
    with pytest.raises(EstimationError) as caught:
        case(packages)
    assert caught.value.status == "needs_review" and "cycle" in str(caught.value)


def test_ledger_block_stops():
    duplicate = security_package(package_id="WP-004")
    with pytest.raises(EstimationError) as caught:
        case([sfp_package(), delivery_package(), security_package(), duplicate])
    assert caught.value.status == "needs_review"
    assert str(caught.value).startswith("coverage ledger: ")
    assert "WP-003 and WP-004 both own nfr.security" in str(caught.value)


def test_ledger_block_comes_before_benchmark_stop():
    duplicate = functional_bottom_up()
    with pytest.raises(EstimationError) as caught:
        tiny_case([sfp_package(r_ids=["R-001"]), duplicate.model_copy(update={"package_id": "WP-002"})])
    assert str(caught.value).startswith("coverage ledger: ") and caught.value.status == "needs_review"


def test_requested_inapplicable_cohort_blocks():
    with pytest.raises(EstimationError) as caught:
        case([sfp_package(cohort_id="isbsg_enh2022"), delivery_package(), security_package()])
    assert caught.value.status == "needs_review" and "isbsg_enh2022 is not applicable" in str(caught.value)


def test_small_sfp_only_package_stops_with_fallback_hint():
    with pytest.raises(EstimationError) as caught:
        tiny_case([sfp_package(r_ids=["R-001"])])
    assert caught.value.status == "owner_judgment"
    assert "bottom_up" in str(caught.value) and "16.2" in str(caught.value)


def test_small_job_bottom_up_fallback_completes():
    mixed = tiny_case([functional_bottom_up()])
    assert mixed.size == D("16.2")
    assert mixed.benchmark is None and mixed.sfp is None
    assert mixed.base == D(40) and mixed.line_order == ["WP-001"]
    assert mixed.role_hours["engineer_qa"] == D(40)
    assert mixed.displayed[70].requirements == {"WP-001": mixed.displayed[70].total}
    assert [i.code for i in mixed.ledger.blocking()] == []
