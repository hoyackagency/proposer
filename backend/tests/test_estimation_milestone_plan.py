"""Owner milestone plans with activity carve-outs (WS6 spec A1): the pure resolution, then the estimate."""

from decimal import Decimal

import pytest

from app.estimation.engine.activities import ACTIVITIES
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.milestones import (
    PlanLineSpec, PlanMilestoneSpec, PlanRuleSpec, line_key, resolve_plan, rounding_order,
)

D = Decimal
PSD = ("plan", "specify", "design")
BTI = ("build", "test", "implement")
R_ORDER = ["R-001", "R-002", "R-003"]
# R-004 is withdrawn; R-005 is a live requirement with no priced work (no base-scope items).
WITHDRAWN = {"R-001": False, "R-002": False, "R-003": False, "R-004": True, "R-005": False}
P50 = {r: {a: D("10") for a in ACTIVITIES} for r in R_ORDER}  # 10 h per pair: build+test+implement is 30 h


def resolve(plan, *, cut="100", dependencies=None, in_scope=ACTIVITIES):
    return resolve_plan(tuple(plan), WITHDRAWN, R_ORDER, tuple(in_scope), P50, dependencies, D(cut))


def keys(resolved):
    return [[line.key for line in m.lines] for m in resolved]


def test_rest_then_rule_carves_planning_out_first() -> None:
    resolved = resolve([PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),), label="Planning", note="Paid first."),
                        PlanRuleSpec(BTI)])
    assert [m.milestone_id for m in resolved] == ["M1", "M2"]
    assert [(m.label, m.note) for m in resolved] == [("Planning", "Paid first."), (None, None)]
    assert keys(resolved) == [
        ["R-001 plan+specify+design", "R-002 plan+specify+design", "R-003 plan+specify+design"],
        ["R-001 build+test+implement", "R-002 build+test+implement", "R-003 build+test+implement"],
    ]
    assert resolved[1].lines[0].activities == BTI


def test_the_rule_expands_in_place_with_the_size_cut() -> None:
    resolved = resolve([PlanRuleSpec(BTI), PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),), label="Planning")], cut="50")
    # 30 h of build work per requirement: 30 + 30 passes the 50 h cut, so each one is its own milestone, then planning.
    assert [m.milestone_id for m in resolved] == ["M1", "M2", "M3", "M4"]
    assert keys(resolved)[:3] == [["R-001 build+test+implement"], ["R-002 build+test+implement"], ["R-003 build+test+implement"]]
    assert resolved[3].label == "Planning" and len(resolved[3].lines) == 3


def test_named_lines_claim_first_even_in_a_later_milestone() -> None:
    resolved = resolve([PlanMilestoneSpec(lines=(PlanLineSpec(None, None),)),
                        PlanMilestoneSpec(lines=(PlanLineSpec(("R-002",), None),), label="Ordering")])
    assert keys(resolved) == [["R-001", "R-003"], ["R-002"]]


def test_the_rule_follows_dependency_order() -> None:
    resolved = resolve([PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),)), PlanRuleSpec(None)], cut="50",
                       dependencies={"R-001": {"R-003"}})
    assert [m.lines[0].r_id for m in resolved[1:]] == ["R-002", "R-003", "R-001"]
    assert resolved[1].lines[0].key == "R-002 build+test+implement"  # "all" takes only the unclaimed activities


def test_line_keys_and_rounding_order() -> None:
    assert line_key("R-005", ACTIVITIES, ACTIVITIES) == "R-005"
    assert line_key("R-005", ("design", "plan"), ACTIVITIES) == "R-005 plan+design"
    in_scope = tuple(a for a in ACTIVITIES if a != "implement")
    assert line_key("R-005", in_scope, in_scope) == "R-005"
    resolved = resolve([
        PlanMilestoneSpec(lines=(PlanLineSpec(("R-003",), BTI), PlanLineSpec(("R-001",), None), PlanLineSpec(("R-003",), PSD))),
        PlanMilestoneSpec(lines=(PlanLineSpec(("R-002",), None),)),
    ])
    assert [line.key for line in resolved[0].lines] == ["R-003 build+test+implement", "R-001", "R-003 plan+specify+design"]
    assert [line.key for line in rounding_order(resolved[0].lines)] == ["R-001", "R-003 plan+specify+design", "R-003 build+test+implement"]


def test_an_activity_out_of_scope_is_refused_and_all_means_in_scope() -> None:
    in_scope = tuple(a for a in ACTIVITIES if a != "implement")
    with pytest.raises(EstimationError) as exc:
        resolve([PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),)), PlanRuleSpec(BTI)], in_scope=in_scope)
    assert exc.value.status == "needs_review" and "activity implement, which is not in scope" in str(exc.value)
    resolved = resolve([PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),)), PlanRuleSpec(None)], in_scope=in_scope)
    assert resolved[1].lines[0].key == "R-001 build+test"


@pytest.mark.parametrize("plan, message", [
    ([PlanMilestoneSpec(lines=(PlanLineSpec(("R-099",), None),))], "unknown requirement R-099"),
    ([PlanMilestoneSpec(lines=(PlanLineSpec(("R-004",), None),))], "withdrawn requirement R-004"),
    ([PlanMilestoneSpec(lines=(PlanLineSpec(("R-005",), None),))], "R-005, which has no priced work"),
    ([PlanMilestoneSpec(lines=(PlanLineSpec(("R-001",), None),)),
      PlanMilestoneSpec(lines=(PlanLineSpec(("R-001",), ("build",)),))], "claims R-001 build twice"),
    ([PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),)),
      PlanMilestoneSpec(lines=(PlanLineSpec(None, ("plan", "build")),))], "two rest lines in the milestone plan both claim plan"),
    ([PlanRuleSpec(PSD), PlanRuleSpec(BTI)], "more than one rule entry"),
    ([PlanMilestoneSpec(lines=(PlanLineSpec(None, None),)), PlanRuleSpec(BTI)], "rule entry has nothing left to group"),
    ([PlanMilestoneSpec(lines=(PlanLineSpec(("R-001", "R-002", "R-003"), None),)),
      PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),))], "milestone plan entry 2 has no work left after resolution"),
    ([PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),))],
     "leaves 9 pair(s) unassigned: R-001 build, R-001 test, R-001 implement, R-002 build, R-002 test"),
    ([PlanMilestoneSpec(lines=(PlanLineSpec(("R-001",), ()),))], "a milestone plan line has no activities"),
])
def test_plan_errors_name_the_problem(plan, message) -> None:
    with pytest.raises(EstimationError) as exc:
        resolve(plan)
    assert exc.value.status == "needs_review"
    assert message in str(exc.value)


# --- the estimate (Appendix B, rc) ------------------------------------------------------------------------------------

from app.estimation.engine.changes import scope_variant  # noqa: E402
from app.estimation.engine.estimate import EstimateOptions, build_estimate, plan_line_hours  # noqa: E402
from app.estimation.engine.schemas import Requirement  # noqa: E402
from app.estimation.registry import registry  # noqa: E402
from estimation_fixtures import appendix_b  # noqa: E402

REG = registry()
P1 = (PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),), label="Discovery and design"), PlanRuleSpec(BTI))
P2 = (PlanMilestoneSpec(lines=(PlanLineSpec(("R-005",), None), PlanLineSpec(None, PSD)), label="Core payments",
                        note="Delivered first."), PlanRuleSpec(BTI))


def estimate(plan=None, *, requirements=None, **kw):
    reqs, fl, classes = appendix_b()
    return build_estimate(requirements or reqs, fl, classes, REG, EstimateOptions(priced_state="rc", milestone_plan=plan, **kw))


def test_planning_carve_out_hours_on_appendix_b() -> None:
    est = estimate(P1)
    assert [m.milestone_id for m in est.plan] == ["M1", "M2", "M3"]
    expected = {50: ("1096.5", ["364.0", "450.0", "282.5"]), 70: ("1294.4", ["429.8", "517.3", "347.3"]),
                80: ("1431.1", ["475.3", "563.8", "392.0"])}
    for p, (total, milestones) in expected.items():
        shown = est.plan_displayed[p]
        assert shown.total == D(total) == est.displayed[p].total
        assert [shown.milestones[m] for m in ("M1", "M2", "M3")] == [D(x) for x in milestones]
    assert est.plan_displayed[70].requirements == {
        "R-001 plan+specify+design": D("58.8"), "R-002 plan+specify+design": D("106.3"), "R-003 plan+specify+design": D("90.8"),
        "R-004 plan+specify+design": D("90.8"), "R-005 plan+specify+design": D("83.1"),
        "R-001 build+test+implement": D("119.2"), "R-002 build+test+implement": D("213.9"),
        "R-003 build+test+implement": D("184.2"), "R-004 build+test+implement": D("184.3"),
        "R-005 build+test+implement": D("163.0"),
    }


def test_a_named_whole_requirement_and_the_milestone_requirements_view() -> None:
    est = estimate(P2)
    assert [(m.label, m.note) for m in est.plan] == [("Core payments", "Delivered first."), (None, None), (None, None)]
    assert [est.plan_displayed[70].milestones[m] for m in ("M1", "M2", "M3")] == [D("592.9"), D("517.3"), D("184.2")]
    view = est.displayed_milestone_requirements(70)
    assert view[0] == ("M1", [("R-001 plan+specify+design", D("58.8")), ("R-002 plan+specify+design", D("106.4")),
                              ("R-003 plan+specify+design", D("90.8")), ("R-004 plan+specify+design", D("90.8")),
                              ("R-005", D("246.1"))])
    assert view[2] == ("M3", [("R-004 build+test+implement", D("184.2"))])


def test_a_line_with_every_activity_is_its_requirement_and_lines_add_up() -> None:
    est = estimate(P2)
    q = D("0.0001")
    whole = next(line for line in est.plan[0].lines if line.key == "R-005")
    assert plan_line_hours(est.items, est.item_hours[70], whole).quantize(q) == est.requirement_hours[70]["R-005"].quantize(q)
    for r_id in ("R-001", "R-002", "R-003", "R-004"):
        parts = [line for m in est.plan for line in m.lines if line.r_id == r_id]
        assert len(parts) == 2
        total = sum(plan_line_hours(est.items, est.item_hours[70], line) for line in parts)
        assert total.quantize(q) == est.requirement_hours[70][r_id].quantize(q)


def test_requirement_hours_and_the_rule_grouping_are_unchanged_by_a_plan() -> None:
    plain, planned = estimate(), estimate(P1)
    assert plain.plan is None and plain.plan_displayed is None
    for p in (50, 70, 80):
        assert planned.displayed[p] == plain.displayed[p]
    assert planned.milestone_groups == plain.milestone_groups
    assert plain.displayed_milestone_requirements(70)[0] == ("M1", [("R-001", D("177.9")), ("R-002", D("320.3"))])


def test_with_implement_excluded_all_means_the_activities_in_scope() -> None:
    est = estimate((PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),)), PlanRuleSpec(None)), activities_excluded=("implement",))
    assert est.plan[1].lines[0].key == "R-001 build+test"
    assert est.plan_displayed[70].total == est.displayed[70].total
    with pytest.raises(EstimationError) as exc:
        estimate((PlanMilestoneSpec(lines=(PlanLineSpec(None, PSD),)), PlanRuleSpec(BTI)), activities_excluded=("implement",))
    assert "activity implement, which is not in scope" in str(exc.value)


def test_a_requirement_without_priced_work_is_named_in_the_error() -> None:
    reqs, _, _ = appendix_b()
    extra = reqs + [Requirement(r_id="R-006", provenance="client_stated"),
                    Requirement(r_id="R-007", provenance="client_stated", withdrawn=True)]
    for r_id, message in (("R-006", "R-006, which has no priced work"), ("R-007", "withdrawn requirement R-007")):
        plan = (PlanMilestoneSpec(lines=(PlanLineSpec((r_id,), None),)), PlanMilestoneSpec(lines=(PlanLineSpec(None, None),)))
        with pytest.raises(EstimationError) as exc:
            estimate(plan, requirements=extra)
        assert exc.value.status == "needs_review" and message in str(exc.value)


def test_a_plan_and_an_owner_grouping_together_are_refused() -> None:
    with pytest.raises(EstimationError) as exc:
        estimate(P1, milestone_groups=(("R-001", "R-002", "R-003", "R-004", "R-005"),))
    assert exc.value.status == "needs_review" and "either milestone_groups or milestone_plan" in str(exc.value)


def test_a_scope_variant_drops_the_plan_as_it_drops_the_owner_grouping() -> None:
    reqs, fl, classes = appendix_b()
    reqs = [r.model_copy(update={"provenance": "derived"}) if r.r_id == "R-004" else r for r in reqs]  # derived, so it can be struck
    plan = tuple(PlanMilestoneSpec(lines=(PlanLineSpec((r_id,), None),)) for r_id in ("R-001", "R-002", "R-003", "R-004", "R-005"))
    plain = scope_variant(reqs, fl, classes, REG, EstimateOptions(priced_state="rc"), 70, strike=("R-004",))
    planned = scope_variant(reqs, fl, classes, REG, EstimateOptions(priced_state="rc", milestone_plan=plan), 70, strike=("R-004",))
    # The base keeps the plan; the variant, which no longer prices R-004, is built without it (and so does not refuse it).
    assert planned.base.plan is not None and planned.variant.plan is None
    assert planned.delta_hours == plain.delta_hours < 0
