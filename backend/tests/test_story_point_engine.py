from copy import deepcopy
from datetime import date
from decimal import Decimal, localcontext
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import object_session

from app.estimation.compute.budget import exact_product, exact_sum
from app.estimation.engine.schemas import FunctionList
from app.estimation.trace import reconcile
from app.models import PlanningDocument, PlanningDocumentVersion, Proposal
from app.services.engine_runs import pipeline
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import EngineRunInput
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from app.services.planning_documents.service import canonical_content, engine_input_from_jira
from tests.test_engine_run_routes import api  # noqa: F401
from tests.test_mixed_estimate import sfp_package


def jira_plan() -> dict:
    requirements = [
        {"id": "R-001", "title": "Job intake"},
        {"id": "R-002", "title": "Schedule optimization"},
        {"id": "R-003", "title": "Production deployment"},
    ]
    epics = [
        {"id": "EPIC-A", "title": "Intake", "outcome": "Accepted jobs enter the queue.", "requirement_ids": ["R-001"]},
        {"id": "EPIC-B", "title": "Scheduling", "outcome": "Schedules are optimized.", "requirement_ids": ["R-002"]},
        {"id": "EPIC-C", "title": "Deployment", "outcome": "The accepted system runs in production.", "requirement_ids": ["R-003"]},
    ]

    def task(
        number: int,
        epic: str,
        requirement: str,
        role: str,
        coverage: str,
        points: str,
        rate: str,
        dependencies: list[str],
    ) -> dict:
        return {
            "id": f"JIRA-{number}",
            "epic_id": epic,
            "requirement_ids": [requirement],
            "title": f"Reviewed task {number}",
            "prd_description": f"Deliver the reviewed outcome for task {number}.",
            "acceptance_criteria": [{
                "id": f"AC-{100 + number:03d}",
                "statement": f"Task {number} satisfies its reviewed outcome.",
                "verification": "Reviewed acceptance test",
            }],
            "dependencies": dependencies,
            "primary_role": role,
            "coverage_key": coverage,
            "story_points": points,
            "hours_per_story_point": rate,
            "evidence_basis": {
                "status": "judgment",
                "note": f"Reviewed task-specific rate evidence for JIRA-{number}.",
                "sources": [{
                    "source_id": "reviewed-jira-plan",
                    "title": "Reviewed Jira plan",
                    "locator": f"tasks/JIRA-{number}",
                    "excerpt": "Task rate and basis reviewed together.",
                }],
            },
        }

    tasks = [
        task(1, "EPIC-A", "R-001", "senior", "functional.build", "10", "4", []),
        task(2, "EPIC-A", "R-001", "engineer_qa", "functional.test", "5", "4", ["JIRA-1"]),
        task(3, "EPIC-B", "R-002", "senior", "functional.design", "10", "6", ["JIRA-2"]),
        task(4, "EPIC-C", "R-003", "devops", "functional.implement", "5", "8", ["JIRA-3"]),
    ]

    def block(
        suffix: str,
        epic: str,
        role: str,
        task_ids: list[str],
        points: str,
        hours: str,
        dependencies: list[str],
        acceptance_number: int,
    ) -> dict:
        return {
            "id": f"BLOCK-{suffix}",
            "title": f"Coherent outcome {suffix}",
            "epic_id": epic,
            "primary_role": role,
            "task_ids": task_ids,
            "acceptance_criteria": [{
                "id": f"AC-{acceptance_number:03d}",
                "statement": f"Outcome {suffix} is accepted end to end.",
                "verification": "Reviewed outcome demonstration",
            }],
            "dependencies": dependencies,
            "story_points": points,
            "hours": hours,
        }

    return {
        "functional_requirements": requirements,
        "epics": epics,
        "tasks": tasks,
        "delivery_blocks": [
            block("A", "EPIC-A", "senior", ["JIRA-1", "JIRA-2"], "15", "60", [], 201),
            block("B", "EPIC-B", "senior", ["JIRA-3"], "10", "60", ["BLOCK-A"], 202),
            block("C", "EPIC-C", "devops", ["JIRA-4"], "5", "40", ["BLOCK-B"], 203),
        ],
        "complexity_drivers": [],
        "methodology": {
            "name": "story_points",
            "assumptions": ["Every task uses its own reviewed hours-per-point rate."],
            "calibration_status": "not_calibrated",
            "sources": [],
        },
        "sources": [],
    }


def reviewed_jira_version(
    content: dict | None = None,
    *,
    status: str = "reviewed",
    cap: int | None = 100,
    methodology: str = "story_points",
) -> tuple[Proposal, PlanningDocumentVersion]:
    proposal = Proposal(
        client_id=uuid4(),
        title="Story-point delivery",
        bidding_methodology=methodology,
        max_block_hours=cap,
    )
    document = PlanningDocument(
        proposal_id=proposal.id,
        kind="jira_plan",
        title=DOCUMENT_CATALOG["jira_plan"]["title"],
    )
    content_json, content_sha256 = canonical_content("jira_plan", deepcopy(content or jira_plan()))
    version = PlanningDocumentVersion(
        document_id=document.id,
        version=1,
        status=status,
        content_json=content_json,
        content_sha256=content_sha256,
        channel="owner",
    )
    version.document = document
    document.versions = [version]
    return proposal, version


def story_input() -> EngineRunInput:
    proposal, version = reviewed_jira_version()
    return engine_input_from_jira(proposal, version)


def reconcile_block_totals(content: dict) -> None:
    tasks = {task["id"]: task for task in content["tasks"]}
    for block in content["delivery_blocks"]:
        owned = [tasks[task_id] for task_id in block["task_ids"]]
        block["story_points"] = str(exact_sum(Decimal(task["story_points"]) for task in owned))
        block["hours"] = str(exact_sum(
            exact_product(Decimal(task["story_points"]), Decimal(task["hours_per_story_point"]))
            for task in owned
        ))


def test_conversion_builds_exact_bottom_up_lines_with_task_rates_and_evidence() -> None:
    inputs = story_input()

    assert inputs.bidding_methodology == "story_points"
    assert inputs.delivery_block_cap_hours == Decimal(100)
    assert inputs.runs == [] and inputs.classifications == []
    assert inputs.capacity.start_date == date.today()
    assert [package.package_id for package in inputs.packages] == ["WP-001", "WP-002", "WP-003"]
    assert [package.depends_on for package in inputs.packages] == [[], ["WP-001"], ["WP-002"]]
    lines = [line for package in inputs.packages for line in package.lines]
    assert [line.unit for line in lines] == ["story_point"] * 4
    assert [(line.quantity, line.hours_per_unit) for line in lines] == [
        (Decimal(10), Decimal(4)), (Decimal(5), Decimal(4)), (Decimal(10), Decimal(6)), (Decimal(5), Decimal(8))
    ]
    assert [line.quantity * line.hours_per_unit for line in lines] == [40, 20, 60, 40]
    assert all(line.basis.note == f"Reviewed task-specific rate evidence for JIRA-{index}."
               for index, line in enumerate(lines, start=1))
    assert all(line.basis.source_id == "reviewed-jira-plan" for line in lines)
    serialized = inputs.model_dump(mode="json")
    assert serialized["bidding_methodology"] == "story_points"
    assert serialized["delivery_block_cap_hours"] == "100"
    assert len(serialized["delivery_blocks"]) == 3
    assert EngineRunInput.model_validate_json(inputs.model_dump_json()) == inputs


def test_hand_calculated_multi_block_run_skips_sfp_and_reconciles_hours_roles_and_milestones(monkeypatch) -> None:
    monkeypatch.setattr(pipeline, "majority_list", lambda *args: (_ for _ in ()).throw(AssertionError("SFP called")))

    result = run_engines(story_input())

    assert result.status == "complete", result.reason
    out = result.outputs
    assert out["gate"]["status"] == "not_applicable"
    assert out["validate"]["status"] == "not_applicable"
    assert out["classify"]["status"] == "not_applicable"
    assert out["estimate"]["size_sfp"] is None and out["estimate"]["pdr"] is None
    assert Decimal(out["estimate"]["base_hours"]) == Decimal(160)
    assert Decimal(out["estimate"]["hours"]["P50"]) == Decimal(160)
    assert {role: Decimal(hours) for role, hours in out["estimate"]["role_hours"].items()} == {
        "project_management": Decimal(0), "senior": Decimal(100), "engineer_qa": Decimal(20), "devops": Decimal(40)
    }
    assert [milestone["r_ids"] for milestone in out["estimate"]["milestones"]] == [["WP-001"], ["WP-002", "WP-003"]]
    package_hours = {package["package_id"]: Decimal(package["base_hours"]) for package in out["packages"]}
    assert package_hours == {"WP-001": Decimal(60), "WP-002": Decimal(60), "WP-003": Decimal(40)}
    for milestone in out["estimate"]["milestones"]:
        assert sum((package_hours[package_id] for package_id in milestone["r_ids"]), Decimal(0)) <= 100
    assert result.trace and result.trace_error is None
    assert reconcile(result.trace, out) == []


def test_client_delivery_blocks_preserve_acceptance_dependencies_hours_points_and_coverage() -> None:
    result = run_engines(story_input())
    assert result.status == "complete", result.reason
    client = result.outputs["client"]

    assert client["bidding_methodology"] == "story_points"
    assert [(block["id"], block["hours"], block["story_points"]) for block in client["delivery_blocks"]] == [
        ("BLOCK-A", "60", "15"), ("BLOCK-B", "60", "10"), ("BLOCK-C", "40", "5")
    ]
    assert [block["dependencies"] for block in client["delivery_blocks"]] == [[], ["BLOCK-A"], ["BLOCK-B"]]
    first_task = client["delivery_blocks"][0]["tasks"][0]
    assert first_task["id"] == "JIRA-1" and first_task["hours"] == "40" and first_task["story_points"] == "10"
    assert first_task["hours_per_story_point"] == "4"
    assert first_task["acceptance_criteria"][0]["statement"] == "Task 1 satisfies its reviewed outcome."
    assert first_task["evidence_basis"]["note"] == "Reviewed task-specific rate evidence for JIRA-1."
    assert client["delivery_blocks"][0]["tasks"][1]["dependencies"] == ["JIRA-1"]
    assert not [issue for issue in result.outputs["coverage"]["issues"] if issue["severity"] == "block"]
    for requirement in ("R-001", "R-002", "R-003"):
        owners = [package["package_id"] for package in result.outputs["packages"] if requirement in package["r_ids"]]
        assert len(owners) == 1


def test_legacy_and_mixed_inputs_do_not_serialize_new_fields() -> None:
    from tests.engine_run_fixtures import synthetic_input
    from tests.test_mixed_pipeline import mixed_input

    for inputs in (synthetic_input(), mixed_input()):
        serialized = inputs.model_dump(mode="json")
        assert "bidding_methodology" not in serialized
        assert "delivery_block_cap_hours" not in serialized
        assert "delivery_blocks" not in serialized
        assert "bidding_methodology" not in inputs.model_dump_json()


def test_non_story_empty_identification_is_rejected() -> None:
    data = story_input().model_dump(mode="json")
    data.update(bidding_methodology=None, delivery_block_cap_hours=None, delivery_blocks=None)

    with pytest.raises(ValidationError, match="non-story-point runs require exactly three"):
        EngineRunInput.model_validate(data)


@pytest.mark.parametrize("mixing", ["identification", "sfp_package"])
def test_story_point_sfp_mixing_is_rejected(mixing: str) -> None:
    data = story_input().model_dump(mode="json")
    if mixing == "identification":
        data["runs"] = [FunctionList().model_dump(mode="json")] * 3
        data["classifications"] = [[], [], []]
    else:
        data["packages"][0] = sfp_package().model_dump(mode="json")

    with pytest.raises(ValidationError, match="story-point runs"):
        EngineRunInput.model_validate(data)


@pytest.mark.parametrize("problem", ["missing_rate", "zero_rate", "missing_evidence"])
def test_missing_or_invalid_task_rates_and_evidence_are_rejected(problem: str) -> None:
    content = jira_plan()
    if problem == "missing_rate":
        content["tasks"][0].pop("hours_per_story_point")
    elif problem == "zero_rate":
        content["tasks"][0]["hours_per_story_point"] = "0"
    else:
        content["tasks"][0]["evidence_basis"]["status"] = "not_provided"

    with pytest.raises((ValidationError, ValueError)):
        reviewed_jira_version(content)


def test_oversized_task_is_refused_before_engine_pricing() -> None:
    content = jira_plan()
    content["tasks"][0]["story_points"] = "30"
    reconcile_block_totals(content)
    proposal, version = reviewed_jira_version(content)

    with pytest.raises(ValueError, match=r"JIRA-1 has 120 hours.*decompose the task explicitly"):
        engine_input_from_jira(proposal, version)


def test_oversized_block_including_supporting_roles_is_refused() -> None:
    content = jira_plan()
    content["tasks"][2]["story_points"] = "5"
    content["tasks"][2]["hours_per_story_point"] = "8"
    reconcile_block_totals(content)
    proposal, version = reviewed_jira_version(content, cap=50)

    with pytest.raises(ValueError, match=r"BLOCK-A has 60 hours.*explicit coherent decomposition"):
        engine_input_from_jira(proposal, version)


def test_jira_dependency_cycle_is_rejected() -> None:
    content = jira_plan()
    content["tasks"][0]["dependencies"] = ["JIRA-4"]

    with pytest.raises(ValueError, match="dependency cycle"):
        reviewed_jira_version(content)


@pytest.mark.parametrize("ownership", ["unowned", "double_owned"])
def test_every_functional_requirement_needs_exactly_one_owner(ownership: str) -> None:
    content = jira_plan()
    if ownership == "unowned":
        for task in content["tasks"]:
            task["requirement_ids"] = []
    else:
        content["tasks"][2]["requirement_ids"] = ["R-001", "R-002"]
    proposal, version = reviewed_jira_version(content)

    with pytest.raises(ValidationError, match="exactly one functional owner"):
        engine_input_from_jira(proposal, version)


def test_bottom_up_line_must_match_reviewed_task_rate() -> None:
    data = story_input().model_dump(mode="json")
    data["packages"][0]["lines"][0]["hours_per_unit"] = "5"

    with pytest.raises(ValidationError, match="does not match its reviewed Jira task"):
        EngineRunInput.model_validate(data)


def test_direct_nfr_delivery_block_cannot_share_another_blocks_package() -> None:
    data = story_input().model_dump(mode="json")
    data["requirements"] = data["requirements"][:1]
    data["delivery_blocks"] = data["delivery_blocks"][:2]
    data["packages"] = data["packages"][:1]
    nfr_block = data["delivery_blocks"][1]
    nfr_block["package_id"] = "WP-001"
    nfr_block["tasks"][0]["requirement_ids"] = []
    nfr_block["tasks"][0]["coverage_key"] = "nfr.security"

    with pytest.raises(ValidationError, match="duplicate delivery block package ids"):
        EngineRunInput.model_validate(data)


@pytest.mark.parametrize("problem", ["missing", "contradictory"])
def test_direct_block_dependencies_must_equal_edges_derived_from_task_ownership(problem: str) -> None:
    data = story_input().model_dump(mode="json")
    if problem == "missing":
        data["delivery_blocks"][1]["dependencies"] = []
        data["packages"][1]["depends_on"] = []
    else:
        data["delivery_blocks"][2]["dependencies"] = ["BLOCK-B", "BLOCK-A"]
        data["packages"][2]["depends_on"] = ["WP-002", "WP-001"]

    with pytest.raises(ValidationError, match="dependencies do not match task dependencies"):
        EngineRunInput.model_validate(data)


def test_reviewed_jira_conversion_repackages_only_task_derived_dependencies() -> None:
    content = jira_plan()
    content["delivery_blocks"][1]["dependencies"] = []
    proposal, version = reviewed_jira_version(content)

    with pytest.raises(ValueError, match=r"BLOCK-B dependencies do not match task dependencies.*BLOCK-A"):
        engine_input_from_jira(proposal, version)


def test_high_precision_reviewed_jira_run_reconciles_all_totals_and_cap_grouping() -> None:
    content = jira_plan()
    precise = {
        0: ("10.00000000000000000000000000000001", "4"),
        1: ("5.00000000000000000000000000000001", "4"),
        2: ("10.00000000000000000000000000000001", "6.00000000000000000000000000000002"),
        3: ("5.00000000000000000000000000000001", "8"),
    }
    for index, (points, rate) in precise.items():
        content["tasks"][index]["story_points"] = points
        content["tasks"][index]["hours_per_story_point"] = rate
    reconcile_block_totals(content)
    proposal, version = reviewed_jira_version(content)
    expected_tasks = {
        task["id"]: exact_product(Decimal(task["story_points"]), Decimal(task["hours_per_story_point"]))
        for task in content["tasks"]
    }
    expected_blocks = {
        block["id"]: exact_sum(expected_tasks[task_id] for task_id in block["task_ids"])
        for block in content["delivery_blocks"]
    }
    assert exact_sum((expected_blocks["BLOCK-B"], expected_blocks["BLOCK-C"])) > 100

    with localcontext() as context:
        context.prec = 20
        result = run_engines(engine_input_from_jira(proposal, version))
        assert result.status == "complete", result.reason
        assert result.trace and result.trace_error is None
        assert reconcile(result.trace, result.outputs) == []

    out = result.outputs
    assert [milestone["r_ids"] for milestone in out["estimate"]["milestones"]] == [
        ["WP-001"], ["WP-002"], ["WP-003"]
    ]
    for block in out["client"]["delivery_blocks"]:
        assert Decimal(block["hours"]) == expected_blocks[block["id"]]
        for task in block["tasks"]:
            assert Decimal(task["hours"]) == expected_tasks[task["id"]]
    for block, package in zip(content["delivery_blocks"], out["packages"], strict=True):
        assert Decimal(package["base_hours"]) == expected_blocks[block["id"]]
        for task_id, line in zip(block["task_ids"], package["lines"], strict=True):
            assert Decimal(line["hours"]) == expected_tasks[task_id]
    expected_roles = {
        "project_management": Decimal(0),
        "senior": exact_sum((expected_tasks["JIRA-1"], expected_tasks["JIRA-3"])),
        "engineer_qa": expected_tasks["JIRA-2"],
        "devops": expected_tasks["JIRA-4"],
    }
    assert {role: Decimal(hours) for role, hours in out["estimate"]["role_hours"].items()} == expected_roles
    assert Decimal(out["estimate"]["base_hours"]) == exact_sum(expected_tasks.values())
    assert Decimal(out["estimate"]["hours"]["P50"]) == Decimal(out["estimate"]["base_hours"]).quantize(Decimal("0.1"))


def persist_jira_version(proposal: Proposal, content: dict, *, status: str = "reviewed") -> PlanningDocumentVersion:
    session = object_session(proposal)
    document = PlanningDocument(
        proposal_id=proposal.id, kind="jira_plan", title=DOCUMENT_CATALOG["jira_plan"]["title"]
    )
    session.add(document)
    session.commit()
    content_json, content_sha256 = canonical_content("jira_plan", content)
    version = PlanningDocumentVersion(
        document_id=document.id,
        version=1,
        status=status,
        content_json=content_json,
        content_sha256=content_sha256,
        channel="owner",
    )
    session.add(version)
    document.current_version = 1
    session.add(document)
    session.commit()
    session.refresh(version)
    return version


def test_api_creates_run_from_exact_reviewed_jira_version(api) -> None:  # noqa: F811
    http, proposal = api
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    session = object_session(proposal)
    session.add(proposal)
    session.commit()
    version = persist_jira_version(proposal, jira_plan())

    response = http.post(
        f"/api/v1/proposals/{proposal.id}/planning-documents/{version.document_id}/versions/{version.id}/engine-run"
    )

    assert response.status_code == 201, response.text
    run = response.json()
    assert run["status"] == "complete" and run["inputs"]["bidding_methodology"] == "story_points"
    assert run["inputs"]["delivery_block_cap_hours"] == "100"
    assert run["outputs"]["client"]["delivery_blocks"][0]["tasks"][0]["id"] == "JIRA-1"
    assert run["outputs"]["gate"]["status"] == "not_applicable"
    assert len(http.get(f"/api/v1/proposals/{proposal.id}/engine-runs").json()) == 1


def test_api_refuses_draft_jira_version(api) -> None:  # noqa: F811
    http, proposal = api
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    session = object_session(proposal)
    session.add(proposal)
    session.commit()
    version = persist_jira_version(proposal, jira_plan(), status="draft")

    response = http.post(
        f"/api/v1/proposals/{proposal.id}/planning-documents/{version.document_id}/versions/{version.id}/engine-run"
    )

    assert response.status_code == 409 and "reviewed Jira plan" in response.text
    assert http.get(f"/api/v1/proposals/{proposal.id}/engine-runs").json() == []
