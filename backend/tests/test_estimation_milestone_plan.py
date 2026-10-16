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
