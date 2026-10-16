"""The milestone plan in the run API and the pipeline (WS6 spec A1, A2)."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import EstimateSettings, PlanMilestoneInput
from app.services.pricing.sliding_rate import money
from tests.engine_run_fixtures import LMI_PLAN, SYNTHETIC_PLAN, synthetic_input
from tests.test_engine_run_routes import api, body  # noqa: F401

D = Decimal
REST_ALL = [{"r_ids": "rest", "activities": "all"}]


def test_the_lmi_plan_shape_parses() -> None:
    settings = EstimateSettings(milestone_plan=LMI_PLAN)
    assert settings.milestone_plan[0].lines[1].r_ids == "rest" and settings.milestone_plan[1].rule is True
    assert settings.milestone_plan[2].note == "Purchased only after a positive A2 go decision."


@pytest.mark.parametrize("plan", [
    [],
    [{"rule": True, "activities": "all"}, {"rule": True, "activities": ["build"]}],
    [{"label": "X", "lines": []}],
    [{"lines": [{"r_ids": [], "activities": "all"}]}],
    [{"lines": [{"r_ids": ["R-001", "R-001"], "activities": "all"}]}],
    [{"lines": [{"r_ids": "rest", "activities": []}]}],
    [{"lines": [{"r_ids": "rest", "activities": ["plan", "plan"]}]}],
    [{"lines": [{"r_ids": "rest", "activities": ["deploy"]}]}],
    [{"lines": [{"r_ids": "others", "activities": "all"}]}],
    [{"lines": REST_ALL, "colour": "red"}],
    [{"label": "   ", "lines": REST_ALL}],
    [{"label": "x" * 81, "lines": REST_ALL}],
    [{"note": "y" * 301, "lines": REST_ALL}],
])
def test_bad_plan_shapes_are_refused(plan) -> None:
    with pytest.raises(ValidationError):
        EstimateSettings(milestone_plan=plan)


@pytest.mark.parametrize("text", ["Costs $5,000", "About 20% of the work", "Takes 40 hours", "An 8h sprint", "24 hrs of support",
                                  "A 40-hour sprint", "An 8-hr day"])
def test_labels_and_notes_never_carry_figures(text) -> None:
    for field in ("label", "note"):
        with pytest.raises(ValidationError):
            PlanMilestoneInput(**{field: text, "lines": REST_ALL})


def test_plain_words_with_digits_pass_and_whitespace_collapses() -> None:
    milestone = PlanMilestoneInput(label="  Phase 2 of 3:\n A2 hand-off ", note="M1 hold point", lines=REST_ALL)
    assert milestone.label == "Phase 2 of 3: A2 hand-off" and milestone.note == "M1 hold point"


def test_a_plan_run_carries_labels_lines_and_rounded_hours() -> None:
    result = run_engines(synthetic_input(milestone_plan=SYNTHETIC_PLAN))
    assert result.status == "complete", result.reason
    est = result.outputs["estimate"]["milestones"]
    assert [(m["id"], m["label"], m["hours"]) for m in est] == [("M1", "Discovery and design", "483.7"), ("M2", None, "572.3"),
                                                                ("M3", None, "400.1")]
    assert est[0]["note"] == "Paid before the build starts." and est[0]["r_ids"] == ["R-001", "R-002", "R-003", "R-004", "R-005"]
    assert [line["key"] for line in est[2]["lines"]] == ["R-004 build+test+implement", "R-005 build+test+implement"]
    assert sum(D(line["hours"]) for line in est[1]["lines"]) == D(est[1]["hours"])
    client = result.outputs["client"]
    assert [m["hours"] for m in client["milestones"]] == ["483.7", "572.3", "400.1"]
    assert sum(D(m["hours"]) for m in client["milestones"]) == D(client["hours"]["P70"])
    assert client["milestones"][0]["parts"] == [{"activities": "plan+specify+design", "r_ids": ["R-001", "R-002", "R-003", "R-004", "R-005"]}]
    assert client["milestones"][1]["parts"] == [{"activities": "build+test+implement", "r_ids": ["R-001", "R-002", "R-003"]}]
    assert client["milestones"][1]["titles"] == ["Accounts", "Ordering", "Catalog"]
    assert (client["milestones"][0]["label"], client["milestones"][2]["label"]) == ("Discovery and design", None)


def test_every_priced_row_ties_its_milestone_amounts_and_invoices_to_the_fee() -> None:
    client = run_engines(synthetic_input(milestone_plan=SYNTHETIC_PLAN)).outputs["client"]
    priced = [row for row in client["menu"] if row["priced"]]
    assert priced
    for row in priced:
        assert list(row["milestone_amounts"]) == ["M1", "M2", "M3"]
        assert sum(D(a) for a in row["milestone_amounts"].values()) == D(row["fee"])
        assert [i["milestone"] for i in row["invoices"]] == ["M1", "M2", "M3"]


def test_a_premium_requirement_bills_every_one_of_its_lines_at_the_premium_unit() -> None:
    data = synthetic_input(milestone_plan=SYNTHETIC_PLAN)
    requirements = list(data.requirements)
    last = requirements[4]
    requirements[4] = last.model_copy(update={"requirement": last.requirement.model_copy(update={"premium": True})})
    out = run_engines(data.model_copy(update={"requirements": requirements})).outputs
    row = next(r for r in out["client"]["menu"] if r["row_id"] == "R1@30")  # one person: coordination factor 1
    unit, premium_unit = D(row["unit"]), D(row["premium_unit"])
    assert premium_unit > unit
    for m in out["estimate"]["milestones"][:2]:  # the last milestone also absorbs the minimum-fee line and the cents
        expected = money(sum((premium_unit if line["r_id"] == "R-005" else unit) * D(line["hours"]) for line in m["lines"]))
        assert D(row["milestone_amounts"][m["id"]]) == expected


def test_without_a_plan_the_run_outputs_keep_their_shape() -> None:
    out = run_engines(synthetic_input()).outputs
    assert all(set(m) == {"id", "r_ids"} for m in out["estimate"]["milestones"])
    assert all(set(m) == {"id", "r_ids", "titles", "hours"} for m in out["client"]["milestones"])


def test_coverage_errors_are_needs_review_runs_naming_the_problem() -> None:
    plan = [{"lines": [{"r_ids": ["R-099"], "activities": "all"}]}, {"rule": True, "activities": "all"}]
    result = run_engines(synthetic_input(milestone_plan=plan))
    assert result.status == "needs_review" and "unknown requirement R-099" in result.reason


def test_the_route_refuses_bad_shapes_and_stores_coverage_errors(api) -> None:
    http, proposal = api
    base = f"/api/v1/proposals/{proposal.id}/engine-runs"
    bad = body()
    bad["estimate"]["milestone_plan"] = [{"rule": True, "activities": "all"}, {"rule": True, "activities": "all"}]
    assert http.post(base, json=bad).status_code == 422
    assert http.get(base).json() == []
    stored = body()
    stored["estimate"]["milestone_plan"] = [{"lines": [{"r_ids": "rest", "activities": ["plan"]}]}]
    created = http.post(base, json=stored)
    assert created.status_code == 201 and created.json()["status"] == "needs_review"
    assert "unassigned" in created.json()["reason"]
