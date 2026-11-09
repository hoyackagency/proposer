from copy import deepcopy
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from app.services.planning_documents.schemas import (
    CONTENT_MODELS,
    AcceptanceCriterion,
    ComplexityAnalysis,
    ComplexityFactor,
    DeliveryBlock,
    EvidenceBasis,
    JiraTask,
    NfrRequirement,
    Requirement,
    SourceRef,
    validate_content,
)


SOURCE = {
    "source_id": "discovery-1",
    "title": "Discovery meeting",
    "locator": "00:12:00",
    "excerpt": "Dispatchers re-enter every job.",
}
EVIDENCE = {
    "status": "measured",
    "note": "Observed on three comparable delivery tasks.",
    "sources": [SOURCE],
}
REQUIREMENTS = [
    {"id": "R-001", "title": "Create a job"},
    {"id": "R-002", "title": "Notify the customer"},
]


def valid_contents() -> dict[str, dict]:
    frd = {
        "actors": [{"name": "Dispatcher", "description": "Schedules field work."}],
        "data_definitions": [
            {"name": "Job", "data_type": "object", "description": "A scheduled job.", "required": True}
        ],
        "requirements": [
            {
                "id": "R-001",
                "title": "Create a job",
                "actor": "Dispatcher",
                "workflow": ["Enter customer and site details.", "Save the job."],
                "business_rules": ["Every job has one customer."],
                "data": ["Job"],
                "acceptance_criteria": [
                    {"id": "AC-001", "statement": "A saved job receives a unique ID.", "verification": "API test"}
                ],
                "dependencies": [],
                "priority": "must",
                "sources": [SOURCE],
            },
            {
                "id": "R-002",
                "title": "Notify the customer",
                "actor": "Dispatcher",
                "workflow": ["Open the job.", "Send the schedule notification."],
                "business_rules": [],
                "data": ["Job"],
                "acceptance_criteria": [
                    {"id": "AC-002", "statement": "The customer receives the scheduled time.", "verification": "End-to-end test"}
                ],
                "dependencies": ["R-001"],
                "priority": "should",
                "sources": [SOURCE],
            },
        ],
        "sources": [SOURCE],
    }
    jira_plan = {
        "functional_requirements": REQUIREMENTS,
        "epics": [
            {"id": "EPIC-1", "title": "Job coordination", "outcome": "One shared job record.", "requirement_ids": ["R-001", "R-002"]}
        ],
        "tasks": [
            {
                "id": "ACME-101",
                "epic_id": "EPIC-1",
                "requirement_ids": ["R-001"],
                "title": "Implement job creation",
                "prd_description": "Build the validated job creation workflow and persistence.",
                "acceptance_criteria": [
                    {"id": "AC-101", "statement": "A dispatcher can save a valid job.", "verification": "End-to-end test"}
                ],
                "dependencies": [],
                "primary_role": "senior",
                "coverage_key": "job-create",
                "story_points": "5",
                "hours_per_story_point": "4",
                "evidence_basis": EVIDENCE,
            },
            {
                "id": "ACME-102",
                "epic_id": "EPIC-1",
                "requirement_ids": ["R-002"],
                "title": "Implement customer notification",
                "prd_description": "Send the confirmed schedule through the configured notification provider.",
                "acceptance_criteria": [
                    {"id": "AC-102", "statement": "A confirmed job sends one notification.", "verification": "Provider contract test"}
                ],
                "dependencies": ["ACME-101"],
                "primary_role": "engineer_qa",
                "coverage_key": "job-notify",
                "story_points": "3",
                "hours_per_story_point": "6",
                "evidence_basis": {
                    "status": "judgment",
                    "note": "Comparable provider integrations averaged six hours per point.",
                    "sources": [SOURCE],
                },
            },
        ],
        "delivery_blocks": [
            {
                "id": "BLOCK-1",
                "title": "Coordinated job record",
                "epic_id": "EPIC-1",
                "primary_role": "senior",
                "task_ids": ["ACME-101", "ACME-102"],
                "acceptance_criteria": [
                    {"id": "AC-201", "statement": "A saved job notifies its customer.", "verification": "End-to-end demonstration"}
                ],
                "dependencies": [],
                "story_points": "8",
                "hours": "38",
            }
        ],
        "complexity_drivers": [
            {"name": "External notification provider", "description": "Delivery semantics need a contract test.", "evidence": EVIDENCE}
        ],
        "methodology": {
            "name": "story_points",
            "assumptions": ["Rates are per task; no universal conversion is used."],
            "calibration_status": "not_calibrated",
            "sources": [SOURCE],
        },
        "sources": [SOURCE],
    }
    return {
        "lean_canvas": {
            "problem": ["Job details are entered twice."],
            "customer_segments": ["Field service dispatch teams"],
            "unique_value_proposition": ["One validated job record drives scheduling."],
            "solution": ["Job creation and notification workflow"],
            "channels": ["Direct sales"],
            "revenue_streams": [],
            "cost_structure": ["Implementation and support"],
            "key_metrics": ["Duplicate entries per job"],
            "unfair_advantage": [],
            "assumptions": [{"statement": "Dispatchers will use one shared queue.", "evidence": EVIDENCE}],
            "sources": [SOURCE],
        },
        "brd": {
            "business_problem": "Duplicate job entry causes schedule errors.",
            "objectives": ["Capture each job once."],
            "stakeholders": [{"name": "Operations lead", "role": "Owner", "interest": "Reliable scheduling"}],
            "current_state": "Spreadsheet and calendar re-entry.",
            "future_state": "One job record feeds the schedule.",
            "scope": ["Job creation and customer notification"],
            "exclusions": ["Accounting migration"],
            "constraints": ["Existing notification provider"],
            "success_measures": [{"name": "Duplicate entry", "metric": "Entries per job", "target": "One", "evidence": EVIDENCE}],
            "acceptance_authority": "Operations lead",
            "sources": [SOURCE],
        },
        "frd": frd,
        "nfr": {
            "functional_requirements": REQUIREMENTS,
            "requirements": [
                {
                    "id": "NFR-001",
                    "category": "availability",
                    "requirement": "Job creation remains available during business hours.",
                    "metric": "Successful requests",
                    "target": "TBD",
                    "verification": "Availability test; target requires owner review.",
                    "affected_requirement_ids": ["R-001"],
                    "severity": "high",
                    "evidence": {"status": "not_provided", "note": "No uptime history was provided.", "sources": []},
                }
            ],
            "sources": [SOURCE],
        },
        "ux": {
            "functional_requirements": REQUIREMENTS,
            "personas": [
                {"name": "Dispatcher", "description": "Coordinates daily work.", "goals": ["Avoid re-entry"], "pain_points": ["Conflicting calendars"], "sources": [SOURCE]}
            ],
            "journeys": [
                {
                    "name": "Schedule a job",
                    "persona": "Dispatcher",
                    "steps": [{"name": "Save", "actor_action": "Submits job details.", "system_response": "Confirms the job."}],
                    "requirement_ids": ["R-001"],
                }
            ],
            "views": [
                {
                    "id": "VIEW-JOB",
                    "name": "Job editor",
                    "purpose": "Create and confirm a job.",
                    "states": [{"name": "empty", "behavior": "Shows required fields.", "content": ["Customer", "Site"]}],
                    "content": ["Save job", "Send notification"],
                    "requirement_ids": ["R-001", "R-002"],
                }
            ],
            "accessibility": ["Keyboard-operable workflow"],
            "responsive_behavior": ["Single column below 768 pixels"],
            "prototype_notes": "not_provided",
            "sources": [SOURCE],
        },
        "backend": {
            "functional_requirements": REQUIREMENTS,
            "components": [
                {"id": "C-JOBS", "name": "Job service", "responsibilities": ["Validate and store jobs."], "requirement_ids": ["R-001"]},
                {"id": "C-NOTIFY", "name": "Notification service", "responsibilities": ["Send confirmations."], "requirement_ids": ["R-002"]},
            ],
            "integrations": [
                {"name": "Notification provider", "direction": "outbound", "protocol": "HTTPS", "authentication": "API key", "error_handling": "Retry with backoff", "requirement_ids": ["R-002"]}
            ],
            "jobs": [
                {"name": "Notification retry", "trigger": "Queue message", "responsibility": "Retry failed sends.", "idempotency": "Provider idempotency key", "requirement_ids": ["R-002"]}
            ],
            "controls": [{"name": "Job authorization", "description": "Only dispatchers can edit jobs.", "requirement_ids": ["R-001"]}],
            "error_handling": ["Return field-level validation errors."],
            "observability": ["Structured job and notification logs"],
            "deployment": ["Run database migrations before application rollout."],
            "requirement_traceability": [
                {"requirement_id": "R-001", "component_ids": ["C-JOBS"]},
                {"requirement_id": "R-002", "component_ids": ["C-NOTIFY"]},
            ],
            "sources": [SOURCE],
        },
        "openapi": {
            "openapi": "3.1.0",
            "info": {"title": "Jobs API", "version": "1.0.0", "description": "Job coordination endpoints."},
            "paths": {
                "/jobs": {
                    "get": {
                        "operationId": "listJobs",
                        "summary": "List jobs",
                        "responses": {
                            "200": {
                                "description": "Jobs returned",
                                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Job"}}},
                            },
                            "default": {
                                "description": "Error",
                                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}},
                            },
                        },
                    },
                    "post": {
                        "operationId": "createJob",
                        "requestBody": {
                            "required": True,
                            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Job"}}},
                        },
                        "responses": {"201": {"description": "Job created"}},
                    },
                }
            },
            "components": {
                "schemas": {
                    "Job": {
                        "type": "object",
                        "required": ["customer"],
                        "properties": {"customer": {"type": "string"}, "site": {"type": "string"}},
                    },
                    "Error": {"type": "object", "properties": {"message": {"type": "string"}}},
                }
            },
        },
        "database": {
            "entities": [
                {
                    "name": "User",
                    "description": "A dispatcher account.",
                    "attributes": [
                        {"name": "id", "data_type": "uuid", "required": True, "primary_key": True},
                        {"name": "email", "data_type": "text", "required": True, "unique": True},
                    ],
                },
                {
                    "name": "Job",
                    "description": "A scheduled unit of work.",
                    "attributes": [
                        {"name": "id", "data_type": "uuid", "required": True, "primary_key": True},
                        {"name": "user_id", "data_type": "uuid", "required": True, "references": "User.id"},
                        {"name": "customer", "data_type": "text", "required": True},
                    ],
                    "keys": [{"kind": "foreign", "attributes": ["user_id"], "references": "User.id"}],
                },
            ],
            "relationships": [
                {
                    "name": "user_jobs",
                    "from_entity": "User",
                    "from_attributes": ["id"],
                    "to_entity": "Job",
                    "to_attributes": ["user_id"],
                    "cardinality": "one_to_many",
                    "description": "A dispatcher owns jobs.",
                }
            ],
            "indexes": [{"name": "job_user_idx", "entity": "Job", "attributes": ["user_id"]}],
            "retention": "Retain job history for seven years.",
            "migration_notes": "Backfill existing jobs before requiring user_id.",
            "sources": [SOURCE],
        },
        "jira_plan": jira_plan,
        "jira_register": {"plan": jira_plan},
    }


def test_valid_fixtures_cover_every_document_kind() -> None:
    fixtures = valid_contents()
    assert set(fixtures) == set(DOCUMENT_CATALOG) == set(CONTENT_MODELS)
    for kind, value in fixtures.items():
        model = validate_content(kind, value)
        assert isinstance(model, CONTENT_MODELS[kind])
        assert validate_content(kind, model) is model


@pytest.mark.parametrize("kind", list(DOCUMENT_CATALOG))
def test_content_forbids_unknown_fields(kind: str) -> None:
    value = deepcopy(valid_contents()[kind]) | {"unexpected": True}
    with pytest.raises(ValidationError, match="unexpected"):
        validate_content(kind, value)


def test_shared_structures_preserve_evidence_and_acceptance_detail() -> None:
    source = SourceRef(**SOURCE)
    evidence = EvidenceBasis(**EVIDENCE)
    criterion = AcceptanceCriterion(id="AC-900", statement="It works.", verification="Review")
    assert evidence.sources == [source]
    assert criterion.verification == "Review"


def test_missing_acceptance_criteria_are_rejected() -> None:
    value = deepcopy(valid_contents()["frd"])
    value["requirements"][0]["acceptance_criteria"] = []
    with pytest.raises(ValidationError, match="acceptance_criteria"):
        validate_content("frd", value)

    task = deepcopy(valid_contents()["jira_plan"]["tasks"][0])
    task["acceptance_criteria"] = []
    with pytest.raises(ValidationError, match="acceptance_criteria"):
        JiraTask(**task)

    block = deepcopy(valid_contents()["jira_plan"]["delivery_blocks"][0])
    block["acceptance_criteria"] = []
    with pytest.raises(ValidationError, match="acceptance_criteria"):
        DeliveryBlock(**block)


def test_duplicate_requirement_and_acceptance_ids_are_rejected() -> None:
    duplicate_requirement = deepcopy(valid_contents()["frd"])
    duplicate_requirement["requirements"][1]["id"] = "R-001"
    duplicate_requirement["requirements"][1]["dependencies"] = []
    with pytest.raises(ValidationError, match="duplicate requirement ID"):
        validate_content("frd", duplicate_requirement)

    duplicate_acceptance = deepcopy(valid_contents()["frd"])
    duplicate_acceptance["requirements"][1]["acceptance_criteria"][0]["id"] = "AC-001"
    with pytest.raises(ValidationError, match="duplicate acceptance criterion ID"):
        validate_content("frd", duplicate_acceptance)


def test_unknown_requirement_actor_data_and_dependency_links_are_rejected() -> None:
    unknown_dependency = deepcopy(valid_contents()["frd"])
    unknown_dependency["requirements"][0]["dependencies"] = ["R-999"]
    with pytest.raises(ValidationError, match="unknown requirements"):
        validate_content("frd", unknown_dependency)

    unknown_actor = deepcopy(valid_contents()["frd"])
    unknown_actor["requirements"][0]["actor"] = "Unknown"
    with pytest.raises(ValidationError, match="unknown actor"):
        validate_content("frd", unknown_actor)

    unknown_data = deepcopy(valid_contents()["frd"])
    unknown_data["requirements"][0]["data"] = ["Missing"]
    with pytest.raises(ValidationError, match="unknown data"):
        validate_content("frd", unknown_data)


def test_requirement_dependency_cycles_are_rejected() -> None:
    value = deepcopy(valid_contents()["frd"])
    value["requirements"][0]["dependencies"] = ["R-002"]
    with pytest.raises(ValidationError, match="dependency cycle"):
        validate_content("frd", value)


def test_nfr_unknown_requirement_link_is_rejected_and_tbd_is_not_a_commitment() -> None:
    value = deepcopy(valid_contents()["nfr"])
    model = validate_content("nfr", value)
    assert model.requirements[0].target == "TBD"
    assert model.requirements[0].evidence.status == "not_provided"
    value["requirements"][0]["affected_requirement_ids"] = ["R-999"]
    with pytest.raises(ValidationError, match="unknown requirements"):
        validate_content("nfr", value)


def test_backend_unknown_component_and_requirement_links_are_rejected() -> None:
    unknown_component = deepcopy(valid_contents()["backend"])
    unknown_component["requirement_traceability"][0]["component_ids"] = ["C-MISSING"]
    with pytest.raises(ValidationError, match="unknown component"):
        validate_content("backend", unknown_component)

    unknown_requirement = deepcopy(valid_contents()["backend"])
    unknown_requirement["components"][0]["requirement_ids"] = ["R-999"]
    with pytest.raises(ValidationError, match="unknown requirement"):
        validate_content("backend", unknown_requirement)


@pytest.mark.parametrize("version", ["2.0", "3.1", "4.0.0"])
def test_openapi_rejects_unsupported_versions(version: str) -> None:
    value = deepcopy(valid_contents()["openapi"])
    value["openapi"] = version
    with pytest.raises(ValidationError, match="openapi"):
        validate_content("openapi", value)


def test_openapi_rejects_duplicate_operation_ids() -> None:
    value = deepcopy(valid_contents()["openapi"])
    value["paths"]["/jobs"]["put"] = deepcopy(value["paths"]["/jobs"]["post"])
    with pytest.raises(ValidationError, match="duplicate OpenAPI operationId"):
        validate_content("openapi", value)


@pytest.mark.parametrize("response", ["ok", {}, {"content": {}}])
def test_openapi_rejects_invalid_response_objects(response) -> None:
    value = deepcopy(valid_contents()["openapi"])
    value["paths"]["/jobs"]["post"]["responses"]["201"] = response
    with pytest.raises(ValidationError):
        validate_content("openapi", value)


def test_openapi_rejects_invalid_response_codes() -> None:
    value = deepcopy(valid_contents()["openapi"])
    value["paths"]["/jobs"]["post"]["responses"] = {"success": {"description": "No"}}
    with pytest.raises(ValidationError, match="invalid OpenAPI response code"):
        validate_content("openapi", value)


@pytest.mark.parametrize("reference", ["#/components/schemas/Missing", "https://example.com/schema.json"])
def test_openapi_rejects_unresolved_or_external_references(reference: str) -> None:
    value = deepcopy(valid_contents()["openapi"])
    value["paths"]["/jobs"]["get"]["responses"]["200"]["content"]["application/json"]["schema"] = {"$ref": reference}
    with pytest.raises(ValidationError, match="OpenAPI reference|local OpenAPI references"):
        validate_content("openapi", value)


def test_openapi_rejects_nonfinite_arbitrary_schema_numbers() -> None:
    value = deepcopy(valid_contents()["openapi"])
    value["components"]["schemas"]["Job"]["properties"]["customer"]["maxLength"] = float("inf")
    with pytest.raises(ValidationError):
        validate_content("openapi", value)


def test_database_rejects_duplicate_attributes_and_unknown_relationship_references() -> None:
    duplicate = deepcopy(valid_contents()["database"])
    duplicate["entities"][0]["attributes"].append(deepcopy(duplicate["entities"][0]["attributes"][0]))
    with pytest.raises(ValidationError, match="duplicate User attribute ID"):
        validate_content("database", duplicate)

    unknown = deepcopy(valid_contents()["database"])
    unknown["relationships"][0]["to_attributes"] = ["missing"]
    with pytest.raises(ValidationError, match="unknown attributes"):
        validate_content("database", unknown)


@pytest.mark.parametrize("rate", [float("inf"), float("-inf"), float("nan"), Decimal("Infinity"), Decimal("NaN")])
def test_jira_rejects_nonfinite_hours_per_story_point(rate) -> None:
    value = deepcopy(valid_contents()["jira_plan"])
    value["tasks"][0]["hours_per_story_point"] = rate
    with pytest.raises(ValidationError):
        validate_content("jira_plan", value)


def test_jira_rejects_missing_or_not_provided_estimate_evidence() -> None:
    missing = deepcopy(valid_contents()["jira_plan"])
    del missing["tasks"][0]["evidence_basis"]
    with pytest.raises(ValidationError, match="evidence_basis"):
        validate_content("jira_plan", missing)

    not_provided = deepcopy(valid_contents()["jira_plan"])
    not_provided["tasks"][0]["evidence_basis"] = {"status": "not_provided", "note": "Unknown"}
    with pytest.raises(ValidationError, match="requires an evidence basis"):
        validate_content("jira_plan", not_provided)


def test_jira_rejects_duplicate_tasks_and_unknown_requirement_links() -> None:
    duplicate = deepcopy(valid_contents()["jira_plan"])
    duplicate["tasks"][1]["id"] = "ACME-101"
    with pytest.raises(ValidationError, match="duplicate Jira task ID"):
        validate_content("jira_plan", duplicate)

    unknown = deepcopy(valid_contents()["jira_plan"])
    unknown["tasks"][0]["requirement_ids"] = ["R-999"]
    with pytest.raises(ValidationError, match="unknown requirements"):
        validate_content("jira_plan", unknown)


def test_jira_rejects_cycles_unknown_block_tasks_and_unreconciled_totals() -> None:
    cycle = deepcopy(valid_contents()["jira_plan"])
    cycle["tasks"][0]["dependencies"] = ["ACME-102"]
    with pytest.raises(ValidationError, match="dependency cycle"):
        validate_content("jira_plan", cycle)

    unknown = deepcopy(valid_contents()["jira_plan"])
    unknown["delivery_blocks"][0]["task_ids"][0] = "ACME-999"
    with pytest.raises(ValidationError, match="unknown task"):
        validate_content("jira_plan", unknown)

    totals = deepcopy(valid_contents()["jira_plan"])
    totals["delivery_blocks"][0]["hours"] = "0"
    with pytest.raises(ValidationError, match="expected 8 points and 38 hours"):
        validate_content("jira_plan", totals)


def test_jira_register_is_derived_from_the_plan() -> None:
    value = deepcopy(valid_contents()["jira_register"])
    register = validate_content("jira_register", value)
    assert [row.id for row in register.rows] == ["ACME-101", "ACME-102"]
    assert [row.hours for row in register.rows] == [Decimal("20"), Decimal("18")]
    value["plan"]["tasks"][0]["story_points"] = "6"
    with pytest.raises(ValidationError, match="totals do not reconcile"):
        validate_content("jira_register", value)


def test_complexity_missing_state_cannot_invent_a_zero_score() -> None:
    factor = ComplexityFactor(
        name="FRD requirements",
        document_kind="frd",
        weight=Decimal("0"),
        score=None,
        status="not_provided",
        evidence={"status": "not_provided", "note": "FRD was not supplied."},
    )
    analysis = ComplexityAnalysis(factors=[factor], missing_documents=["frd"])
    assert analysis.factors[0].score is None
    with pytest.raises(ValidationError, match="cannot have a score"):
        ComplexityFactor(
            name="FRD requirements",
            document_kind="frd",
            weight=Decimal("0"),
            score=Decimal("0"),
            status="not_provided",
            evidence={"status": "not_provided", "note": "FRD was not supplied."},
        )


def test_unknown_document_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown planning document kind"):
        validate_content("custom", {})
