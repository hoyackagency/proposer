import csv
import io
import json
import xml.etree.ElementTree as ET
from copy import deepcopy
from decimal import Decimal, localcontext

import pytest
import yaml
from pydantic import ValidationError

from app.estimation.compute.budget import exact_product, exact_sum
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from app.services.planning_documents.erd import render_erd_svg
from app.services.planning_documents.render import (
    JIRA_CSV_FIELDS,
    _decimal_text,
    render_jira_csv,
    render_json,
    render_markdown,
    render_openapi_yaml,
)
from app.services.planning_documents.schemas import JiraRegister, MAX_FIXED_POINT_CHARS, validate_content
from test_planning_document_schemas import _composite_database, valid_contents


def test_markdown_and_json_are_deterministic_views_for_every_kind() -> None:
    for kind, value in valid_contents().items():
        model = validate_content(kind, value)
        first_markdown = render_markdown(kind, model)
        first_json = render_json(kind, model)
        assert first_markdown == render_markdown(kind, deepcopy(value))
        assert first_json == render_json(kind, deepcopy(value))
        assert first_markdown.startswith(f"# {DOCUMENT_CATALOG[kind]['title']}\n")
        assert first_markdown.endswith("\n")
        assert first_json.endswith("\n")
        parsed = json.loads(first_json)
        if kind == "jira_register":
            assert [row["id"] for row in parsed] == ["ACME-101", "ACME-102"]
            assert [row["hours"] for row in parsed] == ["20", "18"]
        else:
            assert parsed == model.model_dump(mode="json", by_alias=True, exclude_none=kind == "openapi")


def test_markdown_preserves_requirement_acceptance_and_source_detail() -> None:
    markdown = render_markdown("frd", valid_contents()["frd"])
    assert "R-001" in markdown
    assert "Create a job" in markdown
    assert "A saved job receives a unique ID." in markdown
    assert "API test" in markdown
    assert "Discovery meeting" in markdown
    assert "Every job has one customer." in markdown
    assert "Dispatcher" in markdown


def test_missing_upstream_facts_render_not_provided_not_zero() -> None:
    value = deepcopy(valid_contents()["lean_canvas"])
    value["revenue_streams"] = []
    value["unfair_advantage"] = []
    markdown = render_markdown("lean_canvas", value)
    assert markdown.count("not_provided") == 2
    assert "\n0\n" not in markdown

    empty_brd = render_markdown("brd", {})
    assert "not_provided" in empty_brd
    assert "Business problem\n\n0" not in empty_brd


def test_openapi_yaml_round_trip_matches_structured_json() -> None:
    content = valid_contents()["openapi"]
    yaml_text = render_openapi_yaml(content)
    assert yaml_text == render_openapi_yaml(deepcopy(content))
    assert yaml.safe_load(yaml_text) == json.loads(render_json("openapi", content))
    assert yaml.safe_load(yaml_text)["paths"]["/jobs"]["get"]["operationId"] == "listJobs"
    assert (
        yaml.safe_load(yaml_text)["paths"]["/jobs"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        == "#/components/schemas/Job"
    )


def test_openapi_yaml_is_not_silently_generated_from_invalid_content() -> None:
    value = deepcopy(valid_contents()["openapi"])
    value["paths"]["/jobs"]["post"]["responses"]["201"] = "created"
    with pytest.raises(ValidationError):
        render_openapi_yaml(value)


def test_erd_svg_is_well_formed_deterministic_and_complete() -> None:
    content = deepcopy(valid_contents()["database"])
    content["entities"][0]["name"] = "User & Owner"
    content["entities"][1]["attributes"][1]["references"] = "User & Owner.id"
    content["entities"][1]["keys"][0]["references"] = "User & Owner.id"
    content["relationships"][0]["from_entity"] = "User & Owner"
    svg = render_erd_svg(content)
    assert svg == render_erd_svg(deepcopy(content))
    root = ET.fromstring(svg)
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    assert root.attrib["viewBox"].startswith("0 0 ")
    entity_groups = root.findall(".//{http://www.w3.org/2000/svg}g[@data-entity]")
    assert {group.attrib["data-entity"] for group in entity_groups} == {"User & Owner", "Job"}
    relationship_groups = root.findall(".//{http://www.w3.org/2000/svg}g[@data-relationship]")
    assert [group.attrib["data-relationship"] for group in relationship_groups] == ["user_jobs"]
    text = " ".join(element.text or "" for element in root.iter())
    assert "user_jobs (one_to_many)" in text
    assert "PK id: uuid required" in text
    assert "FK user_id: uuid required" in text
    assert "email: text required unique" in text


def test_erd_validation_rejects_broken_entity_references() -> None:
    content = deepcopy(valid_contents()["database"])
    content["relationships"][0]["from_entity"] = "Missing"
    with pytest.raises(ValidationError, match="unknown database entity"):
        render_erd_svg(content)


def test_jira_csv_reconciles_ids_hours_story_points_acceptance_and_evidence() -> None:
    plan = validate_content("jira_plan", valid_contents()["jira_plan"])
    csv_text = render_jira_csv(plan)
    assert csv_text == render_jira_csv(JiraRegister(plan=plan))
    assert csv_text == render_jira_csv(deepcopy(valid_contents()["jira_plan"]))
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert tuple(rows[0]) == JIRA_CSV_FIELDS
    assert [row["id"] for row in rows] == [task.id for task in plan.tasks]
    assert sum((Decimal(row["story_points"]) for row in rows), Decimal(0)) == Decimal("8")
    assert sum((Decimal(row["hours"]) for row in rows), Decimal(0)) == Decimal("38")
    for row, task in zip(rows, plan.tasks, strict=True):
        assert Decimal(row["story_points"]) == task.story_points
        assert Decimal(row["hours_per_story_point"]) == task.hours_per_story_point
        assert Decimal(row["hours"]) == task.story_points * task.hours_per_story_point
        assert json.loads(row["requirement_ids"]) == task.requirement_ids
        assert json.loads(row["dependencies"]) == task.dependencies
        acceptance = json.loads(row["acceptance_criteria"])
        assert acceptance[0]["statement"] == task.acceptance_criteria[0].statement
        assert row["evidence_status"] == task.evidence_basis.status
        assert row["evidence_note"] == task.evidence_basis.note
        assert json.loads(row["evidence_sources"])[0]["source_id"] == "discovery-1"
        assert row["delivery_block_id"] == "BLOCK-1"


def test_jira_markdown_and_register_json_use_the_same_task_calculations() -> None:
    plan_value = valid_contents()["jira_plan"]
    markdown = render_markdown("jira_plan", plan_value)
    register_markdown = render_markdown("jira_register", {"plan": plan_value})
    register_json = json.loads(render_json("jira_register", {"plan": plan_value}))
    assert "ACME-101" in markdown
    assert "20" in markdown
    assert "18" in markdown
    assert "Observed on three comparable delivery tasks." in markdown
    assert "A dispatcher can save a valid job." in markdown
    assert "BLOCK-1" in markdown
    assert register_json[0]["hours"] == "20"
    assert register_json[1]["hours"] == "18"
    assert "Observed on three comparable delivery tasks." in register_markdown
    assert "A dispatcher can save a valid job." in register_markdown


def test_renderers_reject_content_for_the_wrong_kind() -> None:
    with pytest.raises(ValidationError):
        render_markdown("frd", valid_contents()["brd"])
    with pytest.raises(ValidationError):
        render_json("jira_plan", {"plan": valid_contents()["jira_plan"]})
    with pytest.raises(ValidationError):
        render_jira_csv({"tasks": []})


def test_jira_exports_preserve_exact_high_precision_hours_under_ambient_context() -> None:
    story_points = ["9999999999.9999999999", "0.00000000000000000001"]
    rates = ["8888888888.8888888888", "10000000000000000001"]
    with localcontext() as context:
        context.prec = 4
        context.Emax = 5
        context.Emin = -5
        expected_task_hours = [
            exact_product(Decimal(points), Decimal(rate)) for points, rate in zip(story_points, rates, strict=True)
        ]
        value = deepcopy(valid_contents()["jira_plan"])
        for task, points, rate in zip(value["tasks"], story_points, rates, strict=True):
            task["story_points"] = points
            task["hours_per_story_point"] = rate
        value["delivery_blocks"][0]["story_points"] = str(exact_sum(Decimal(points) for points in story_points))
        value["delivery_blocks"][0]["hours"] = str(exact_sum(expected_task_hours))
        plan = validate_content("jira_plan", value)
        rows = list(csv.DictReader(io.StringIO(render_jira_csv(plan))))
        assert [Decimal(row["hours"]) for row in rows] == expected_task_hours
        markdown = render_markdown("jira_plan", plan)
        for hours in expected_task_hours:
            assert _decimal_text(hours) in markdown


def test_fixed_point_output_rejects_excessive_allocation_before_formatting() -> None:
    with pytest.raises(ValueError, match="fixed-point decimal output exceeds"):
        _decimal_text(Decimal(f"1E+{MAX_FIXED_POINT_CHARS}"))
    with pytest.raises(ValueError, match="nonfinite"):
        _decimal_text(Decimal("NaN"))
    assert _decimal_text(Decimal("1.25")) == "1.25"


@pytest.mark.parametrize("character", ["\x00", "\x0b", "\x1f", "\ud800", "\udfff"])
def test_erd_rejects_xml_10_invalid_characters(character: str) -> None:
    content = deepcopy(valid_contents()["database"])
    content["entities"][0]["description"] = f"Invalid{character}character"
    with pytest.raises(ValueError, match="XML 1.0-invalid character"):
        render_erd_svg(content)


def test_erd_markers_include_composite_entity_key_declarations() -> None:
    content = _composite_database()
    for attribute in content["entities"][1]["attributes"]:
        if attribute["name"] in {"user_id", "user_email"}:
            attribute["references"] = None
    root = ET.fromstring(render_erd_svg(content))
    text = "\n".join(element.text or "" for element in root.iter())
    assert "PK id: uuid required" in text
    assert "PK email: text required unique" in text
    assert "FK user_id: uuid required" in text
    assert "FK user_email: text required" in text
