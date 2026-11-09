import csv
import io
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction

import pytest

from app.services.planning_documents.jira import build_delivery_blocks, jira_register, validate_jira_plan
from app.services.planning_documents.render import render_jira_csv
from test_planning_document_schemas import valid_contents


def _plan_without_blocks() -> dict:
    value = deepcopy(valid_contents()["jira_plan"])
    value["delivery_blocks"] = []
    return value


def _two_epic_plan() -> dict:
    value = _plan_without_blocks()
    value["epics"].append(
        {
            "id": "EPIC-2",
            "title": "Customer notification",
            "outcome": "Customers receive confirmed schedules.",
            "requirement_ids": ["R-002"],
        }
    )
    value["tasks"][1]["epic_id"] = "EPIC-2"
    return value


def test_coherent_block_has_exact_hours_and_includes_supporting_roles() -> None:
    blocks = build_delivery_blocks(_plan_without_blocks(), cap_hours=100)

    assert len(blocks) == 1
    block = blocks[0]
    assert block.id == "BLOCK-001"
    assert block.task_ids == ["ACME-101", "ACME-102"]
    assert block.story_points == Decimal("8")
    assert block.hours == Decimal("38")
    assert block.hours == Decimal("5") * Decimal("4") + Decimal("3") * Decimal("6")
    assert block.primary_role == "senior"
    assert block.acceptance_criteria[0].statement == "One shared job record."
    assert block.acceptance_criteria[0].id == "AC-103"


def test_fractional_task_products_sum_to_exact_block_hours() -> None:
    value = _plan_without_blocks()
    value["tasks"][0]["story_points"] = "2.5"
    value["tasks"][0]["hours_per_story_point"] = "3.5"
    value["tasks"][1]["story_points"] = "1.25"
    value["tasks"][1]["hours_per_story_point"] = "4.4"

    blocks = build_delivery_blocks(value, cap_hours=100)

    assert blocks[0].hours == Decimal("14.25")
    assert blocks[0].hours == Decimal("8.75") + Decimal("5.50")
    assert blocks[0].story_points == Decimal("3.75")


def test_derived_primary_role_is_stable_when_task_and_dependency_order_reverses() -> None:
    original = build_delivery_blocks(_plan_without_blocks(), cap_hours=100)[0]
    value = _plan_without_blocks()
    value["tasks"].reverse()
    value["tasks"][0]["dependencies"] = []
    value["tasks"][1]["dependencies"] = ["ACME-102"]

    reversed_block = build_delivery_blocks(value, cap_hours=100)[0]

    assert reversed_block.task_ids == ["ACME-102", "ACME-101"]
    assert reversed_block.hours == original.hours == Decimal("38")
    assert reversed_block.primary_role == original.primary_role == "senior"


def test_single_role_block_inherits_that_role() -> None:
    value = _plan_without_blocks()
    for task in value["tasks"]:
        task["primary_role"] = "engineer_qa"

    blocks = build_delivery_blocks(value, cap_hours=100)

    assert blocks[0].primary_role == "engineer_qa"


def test_tied_role_hours_require_and_preserve_an_explicit_authored_role() -> None:
    value = _plan_without_blocks()
    value["tasks"][1]["story_points"] = "4"
    value["tasks"][1]["hours_per_story_point"] = "5"

    with pytest.raises(ValueError, match=r"BLOCK-001 primary-role hours are tied at 20.*explicitly authored"):
        build_delivery_blocks(value, cap_hours=100)

    value["delivery_blocks"] = deepcopy(valid_contents()["jira_plan"]["delivery_blocks"])
    value["delivery_blocks"][0]["primary_role"] = "delivery_lead"
    value["delivery_blocks"][0]["story_points"] = "9"
    value["delivery_blocks"][0]["hours"] = "40"
    blocks = build_delivery_blocks(value, cap_hours=100)
    assert blocks[0].hours == Decimal("40")
    assert blocks[0].primary_role == "delivery_lead"


def test_cross_epic_dependencies_map_to_blocks_and_dependency_order() -> None:
    blocks = build_delivery_blocks(_two_epic_plan(), cap_hours=100)

    assert [block.id for block in blocks] == ["BLOCK-001", "BLOCK-002"]
    assert [block.task_ids for block in blocks] == [["ACME-101"], ["ACME-102"]]
    assert [block.hours for block in blocks] == [Decimal("20"), Decimal("18")]
    assert blocks[0].dependencies == []
    assert blocks[1].dependencies == ["BLOCK-001"]


def test_explicit_blocks_must_reconcile_dependencies_with_task_links() -> None:
    value = _two_epic_plan()
    value["delivery_blocks"] = [
        {
            "id": "BLOCK-A",
            "title": "Create jobs",
            "epic_id": "EPIC-1",
            "primary_role": "senior",
            "task_ids": ["ACME-101"],
            "acceptance_criteria": [
                {"id": "AC-201", "statement": "Jobs can be created.", "verification": "End-to-end test"}
            ],
            "dependencies": [],
            "story_points": "5",
            "hours": "20",
        },
        {
            "id": "BLOCK-B",
            "title": "Notify customers",
            "epic_id": "EPIC-2",
            "primary_role": "engineer_qa",
            "task_ids": ["ACME-102"],
            "acceptance_criteria": [
                {"id": "AC-202", "statement": "Customers are notified.", "verification": "Provider test"}
            ],
            "dependencies": [],
            "story_points": "3",
            "hours": "18",
        },
    ]
    with pytest.raises(ValueError, match="BLOCK-B dependencies do not match task dependencies"):
        validate_jira_plan(value)

    value["delivery_blocks"][1]["dependencies"] = ["BLOCK-A"]
    blocks = build_delivery_blocks(value, cap_hours=100)
    assert [block.id for block in blocks] == ["BLOCK-A", "BLOCK-B"]
    assert blocks[1].dependencies == ["BLOCK-A"]


@pytest.mark.parametrize("field,unknown_id", [("requirement_ids", "R-999"), ("dependencies", "ACME-999")])
def test_unknown_task_links_are_refused(field: str, unknown_id: str) -> None:
    value = _plan_without_blocks()
    value["tasks"][0][field] = [unknown_id]
    with pytest.raises(ValueError, match="unknown"):
        validate_jira_plan(value)


def test_task_dependency_cycles_are_refused() -> None:
    value = _plan_without_blocks()
    value["tasks"][0]["dependencies"] = ["ACME-102"]
    with pytest.raises(ValueError, match="dependency cycle"):
        build_delivery_blocks(value, cap_hours=100)


def test_oversized_task_is_refused_without_arbitrary_splitting() -> None:
    value = _plan_without_blocks()
    value["tasks"][0]["story_points"] = "30"
    with pytest.raises(ValueError, match=r"ACME-101 has 120 hours.*decompose the task explicitly"):
        build_delivery_blocks(value, cap_hours=100)


def test_oversized_coherent_block_is_refused_including_supporting_effort() -> None:
    with pytest.raises(ValueError, match=r"BLOCK-001 has 38 hours.*explicit coherent decomposition"):
        build_delivery_blocks(_plan_without_blocks(), cap_hours=25)


def test_exactly_100_hours_is_allowed_and_elapsed_time_requires_capacity() -> None:
    value = _plan_without_blocks()
    value["tasks"][0]["story_points"] = "15"
    value["tasks"][1]["story_points"] = "5"
    value["tasks"][1]["hours_per_story_point"] = "8"

    blocks = build_delivery_blocks(value, cap_hours=100)

    assert blocks[0].hours == Decimal("100")
    assert blocks[0].story_points == Decimal("20")
    elapsed_weeks_at_30_hours = Fraction(blocks[0].hours) / 30
    assert elapsed_weeks_at_30_hours == Fraction(10, 3)
    assert elapsed_weeks_at_30_hours != 2


def test_register_and_csv_reconcile_with_packaged_plan() -> None:
    plan = validate_jira_plan(_plan_without_blocks())
    packed = validate_jira_plan(plan.model_copy(update={"delivery_blocks": build_delivery_blocks(plan, 100)}))

    rows = jira_register(packed)
    csv_rows = list(csv.DictReader(io.StringIO(render_jira_csv(packed))))

    assert [row.id for row in rows] == ["ACME-101", "ACME-102"]
    assert [row.hours for row in rows] == [Decimal("20"), Decimal("18")]
    assert sum((row.story_points for row in rows), Decimal(0)) == Decimal("8")
    assert sum((row.hours for row in rows), Decimal(0)) == Decimal("38")
    assert {row.delivery_block_id for row in rows} == {"BLOCK-001"}
    assert [row["hours"] for row in csv_rows] == ["20", "18"]
    assert sum((Decimal(row["story_points"]) for row in csv_rows), Decimal(0)) == Decimal("8")
    assert sum((Decimal(row["hours"]) for row in csv_rows), Decimal(0)) == Decimal("38")
    for row, task in zip(rows, packed.tasks, strict=True):
        assert row.hours == task.story_points * task.hours_per_story_point
