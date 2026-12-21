from copy import deepcopy
from decimal import Decimal, localcontext

import pytest
from pydantic import ValidationError

from app.estimation.compute.budget import exact_product, exact_sum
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
                "coverage_key": "functional.build",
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
                "coverage_key": "functional.test",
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
        "service_catalog": {
            "services": [
                {
                    "name": "Help desk",
                    "description": "Remote support for staff by phone, e-mail and portal.",
                    "category": "Support",
                    "inclusions": ["Password resets", "Software how-to questions"],
                    "exclusions": ["On-site visits"],
                    "coverage": "Business hours, Monday to Friday 08:00-18:00",
                    "unit": "per user",
                    "tier": "Standard",
                    "evidence": EVIDENCE,
                },
                {
                    "name": "Endpoint patching",
                    "description": "Monthly operating system and application updates for managed devices.",
                    "category": "Endpoint management",
                    "inclusions": ["Operating system updates", "Common third-party applications"],
                    "exclusions": ["Line-of-business application upgrades"],
                    "coverage": "Maintenance window, Sunday 22:00-02:00",
                    "unit": "per device",
                },
            ],
            "assumptions": [{"statement": "The client has about 60 staff on one site.", "evidence": EVIDENCE}],
            "sources": [SOURCE],
        },
        "service_levels": {
            "priorities": [
                {
                    "level": "P1",
                    "name": "Critical",
                    "definition": "The whole office cannot work.",
                    "examples": ["Internet outage", "Email down for everyone"],
                    "response_target": "30 minutes",
                    "resolution_target": "4 hours",
                    "update_frequency": "Every hour",
                },
                {
                    "level": "P2",
                    "name": "High",
                    "definition": "One team or a key system is impaired.",
                    "examples": ["Shared printer offline"],
                    "response_target": "2 hours",
                },
            ],
            "availability_targets": [{"service": "Help desk", "target": "not_provided"}],
            "coverage_hours": "Business hours, Monday to Friday 08:00-18:00",
            "escalation_path": [
                {"step": 1, "contact_role": "Service desk lead", "trigger": "Response target missed"},
                {"step": 2, "contact_role": "Account manager"},
            ],
            "measurement_and_reporting": "Monthly report of tickets by priority against targets.",
            "service_credits": "not_provided",
            "exclusions": ["Third-party outages"],
            "sources": [SOURCE],
        },
        "creative_brief": {
            "objective": "Explain the managed IT service to office managers in one short video.",
            "background": "Prospects confuse managed IT with break-fix repair.",
            "audience": ["Office managers at firms of 20 to 100 staff"],
            "key_message": "One team looks after your computers before they break.",
            "supporting_points": ["Help desk in business hours", "Monthly patching"],
            "tone_and_voice": "Plain and reassuring",
            "deliverables": ["60-second explainer video", "Three social cut-downs"],
            "mandatories": ["Client logo on the end card"],
            "success_measures": [{"name": "Video completion", "metric": "Share watched to the end", "target": "not_provided"}],
            "timeline": "not_provided",
            "sources": [SOURCE],
        },
        "assessment_scope": {
            "objectives": ["Record the current state of devices, backups and accounts before onboarding."],
            "assessment_types": ["Configuration review", "Backup restore test"],
            "in_scope": [
                {"category": "Endpoints", "description": "Staff laptops and desktops", "quantity": "about 60"},
                {"category": "Backups", "description": "Nightly file server backup"},
            ],
            "out_of_scope": ["Production line controllers"],
            "methods": ["Remote monitoring agent inventory", "Interview with the office manager"],
            "rules_of_engagement": ["No changes to production systems during the assessment"],
            "access_requirements": ["Administrator account for the file server"],
            "schedule": "First two weeks of the engagement",
            "deliverables": ["Assessment report with findings by priority"],
            "assumptions": [{"statement": "Remote access is available from day one."}],
            "sources": [SOURCE],
        },
        "raci": {
            "roles": [
                {"name": "Service desk lead", "party": "Provider", "description": "Runs the help desk."},
                {"name": "Account manager", "party": "Provider"},
                {"name": "Office manager", "party": "Client"},
            ],
            "activities": [
                {
                    "activity": "Approve monthly patch window",
                    "responsible": ["Service desk lead"],
                    "accountable": "Office manager",
                    "consulted": ["Account manager"],
                    "informed": [],
                },
                {
                    "activity": "Monthly service review",
                    "responsible": ["Account manager"],
                    "accountable": "Account manager",
                    "informed": ["Office manager"],
                },
            ],
            "notes": ["The client names one approver for changes."],
            "sources": [SOURCE],
        },
        "delivery_plan": {
            "phases": [
                {
                    "id": "PH-1",
                    "name": "Onboarding",
                    "objectives": ["Take over day-to-day support safely."],
                    "activities": ["Install monitoring agents", "Document current backups"],
                    "deliverables": ["Onboarding checklist"],
                    "exit_criteria": ["Every device reports to monitoring"],
                    "duration": "Four weeks",
                },
                {
                    "id": "PH-2",
                    "name": "Steady-state service",
                    "activities": ["Help desk", "Monthly patching"],
                    "deliverables": ["Monthly service report"],
                    "depends_on": ["PH-1"],
                },
            ],
            "dependencies": ["Client provides administrator access"],
            "acceptance_approach": "The office manager signs off the onboarding checklist.",
            "sources": [SOURCE],
        },
        "governance": {
            "meetings": [
                {"name": "Monthly service review", "cadence": "Monthly", "attendees": ["Account manager", "Office manager"],
                 "purpose": "Review tickets and targets."},
            ],
            "reports": [
                {"name": "Service report", "frequency": "Monthly", "audience": "Office manager",
                 "contents": ["Tickets by priority", "Patch compliance"]},
            ],
            "success_measures": [{"name": "Patch compliance", "metric": "Devices patched within the window"}],
            "escalation_path": ["Service desk lead", "Account manager"],
            "change_management": "Changes are approved by the office manager before the patch window.",
            "exit_and_handover": "Documentation and admin credentials are handed back within ten working days.",
            "sources": [SOURCE],
        },
        "incident_response": {
            "severity_levels": [
                {"level": "SEV-1", "definition": "Confirmed compromise or loss of data.", "examples": ["Ransomware"],
                 "acknowledge_target": "not_provided", "notify_client_target": "not_provided"},
                {"level": "SEV-2", "definition": "Suspicious activity on one device."},
            ],
            "phases": [
                {"name": "Detect and analyse", "activities": ["Confirm the alert", "Set the severity"], "owner": "Service desk lead"},
                {"name": "Contain and recover", "activities": ["Isolate the device", "Restore from backup"]},
            ],
            "roles": [{"name": "Incident lead", "description": "Coordinates the response."}],
            "notifications": [{"audience": "Office manager", "trigger": "Any SEV-1", "channel": "Phone"}],
            "playbooks": [
                {"scenario": "Phishing e-mail clicked", "triggers": ["User report"],
                 "steps": ["Reset the password", "Check mailbox rules"], "escalation": "Incident lead"},
            ],
            "evidence_and_retention": "not_provided",
            "post_incident_review": "A short written review within five working days.",
            "sources": [SOURCE],
        },
        "compliance_mapping": {
            "frameworks": ["CIS Controls v8.1"],
            "controls": [
                {"framework": "CIS Controls v8.1", "control_id": "7.3", "control_name": "Perform automated operating system patch management",
                 "how_addressed": "Monthly patching of managed devices.", "responsibility": "Provider",
                 "evidence_artifact": "Monthly patch compliance report"},
            ],
            "gaps": ["No asset inventory of personal devices"],
            "assumptions": [{"statement": "The client named CIS Controls as its reference."}],
            "sources": [SOURCE],
        },
        "risk_register": {
            "risks": [
                {"id": "RISK-001", "description": "Backups have never been test-restored.", "likelihood": "Medium",
                 "impact": "High", "mitigation": "Restore test in the assessment.", "owner": "Service desk lead"},
                {"id": "RISK-002", "description": "Administrator access arrives late.", "trigger": "No access by week one"},
            ],
            "sources": [SOURCE],
        },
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


def test_jira_high_precision_products_and_sums_ignore_ambient_context() -> None:
    story_points = ["9999999999.9999999999", "0.00000000000000000001"]
    rates = ["8888888888.8888888888", "10000000000000000001"]
    with localcontext() as context:
        context.prec = 4
        context.Emax = 5
        context.Emin = -5
        task_hours = [exact_product(Decimal(points), Decimal(rate)) for points, rate in zip(story_points, rates, strict=True)]
        expected_points = exact_sum(Decimal(points) for points in story_points)
        expected_hours = exact_sum(task_hours)
        value = deepcopy(valid_contents()["jira_plan"])
        for task, points, rate in zip(value["tasks"], story_points, rates, strict=True):
            task["story_points"] = points
            task["hours_per_story_point"] = rate
        value["delivery_blocks"][0]["story_points"] = str(expected_points)
        value["delivery_blocks"][0]["hours"] = str(expected_hours)

        plan = validate_content("jira_plan", value)
        assert [task.hours for task in plan.tasks] == task_hours
        assert plan.delivery_blocks[0].story_points == expected_points
        assert plan.delivery_blocks[0].hours == expected_hours


@pytest.mark.parametrize(
    "story_points,rate",
    [
        ("1E+1000", "1E+1000"),
        ("1E-1000", "1E-1000"),
    ],
)
def test_jira_rejects_products_with_unreasonable_result_exponents(story_points: str, rate: str) -> None:
    task = deepcopy(valid_contents()["jira_plan"]["tasks"][0])
    task["story_points"] = story_points
    task["hours_per_story_point"] = rate
    with pytest.raises(ValidationError, match="decimal size exceeds"):
        JiraTask(**task)


@pytest.mark.parametrize("value", ["1" * 101, "1E+1001", "1E-1001", "0E+1001"])
def test_jira_rejects_unreasonable_operand_digits_and_exponents(value: str) -> None:
    if value.startswith("0"):
        block = deepcopy(valid_contents()["jira_plan"]["delivery_blocks"][0])
        block["hours"] = value
        with pytest.raises(ValidationError, match="decimal size exceeds"):
            DeliveryBlock(**block)
    else:
        task = deepcopy(valid_contents()["jira_plan"]["tasks"][0])
        task["hours_per_story_point"] = value
        with pytest.raises(ValidationError, match="decimal size exceeds"):
            JiraTask(**task)


@pytest.mark.parametrize("result", [Decimal("Infinity"), Decimal("-Infinity"), Decimal("NaN")])
def test_jira_rejects_nonfinite_exact_product_results(monkeypatch, result: Decimal) -> None:
    monkeypatch.setattr("app.services.planning_documents.schemas.exact_product", lambda left, right: result)
    task = deepcopy(valid_contents()["jira_plan"]["tasks"][0])
    with pytest.raises(ValidationError, match="product is nonfinite"):
        JiraTask(**task)


def test_jira_rejects_product_underflow_to_zero(monkeypatch) -> None:
    monkeypatch.setattr("app.services.planning_documents.schemas.exact_product", lambda left, right: Decimal(0))
    task = deepcopy(valid_contents()["jira_plan"]["tasks"][0])
    with pytest.raises(ValidationError, match="underflowed to zero"):
        JiraTask(**task)


def test_jira_rejects_nonfinite_exact_sum_results(monkeypatch) -> None:
    monkeypatch.setattr("app.services.planning_documents.schemas.exact_sum", lambda values: Decimal("Infinity"))
    with pytest.raises(ValidationError, match="sum is nonfinite"):
        validate_content("jira_plan", valid_contents()["jira_plan"])


def _openapi_with_components() -> dict:
    value = deepcopy(valid_contents()["openapi"])
    value["components"].update(
        {
            "responses": {
                "Created": {
                    "description": "Created",
                    "headers": {"RateLimit": {"$ref": "#/components/headers/RateLimit"}},
                    "links": {"Related": {"$ref": "#/components/links/Job"}},
                }
            },
            "parameters": {
                "JobFilter": {"name": "filter", "in": "query", "schema": {"type": "string"}}
            },
            "examples": {"Job": {"summary": "Example payload", "value": {"$ref": "https://example.invalid/payload"}}},
            "requestBodies": {
                "JobInput": {
                    "description": "Job input",
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Job"}}},
                }
            },
            "headers": {"RateLimit": {"description": "Remaining calls", "schema": {"type": "integer"}}},
            "securitySchemes": {"Bearer": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}},
            "links": {"Job": {"operationId": "listJobs"}},
            "callbacks": {
                "JobEvent": {
                    "{$request.body#/callbackUrl}": {
                        "post": {"operationId": "jobCallback", "responses": {"200": {"description": "Received"}}}
                    }
                }
            },
        }
    )
    value["paths"]["/jobs"]["post"]["responses"]["201"] = {"$ref": "#/components/responses/Created"}
    value["paths"]["/jobs"]["post"]["requestBody"] = {"$ref": "#/components/requestBodies/JobInput"}
    value["paths"]["/jobs"]["get"]["parameters"] = [{"$ref": "#/components/parameters/JobFilter"}]
    media = value["paths"]["/jobs"]["get"]["responses"]["200"]["content"]["application/json"]
    media["examples"] = {"Sample": {"$ref": "#/components/examples/Job"}}
    return value


def test_openapi_typed_components_and_expected_reference_kinds_validate() -> None:
    model = validate_content("openapi", _openapi_with_components())
    assert model.components.responses["Created"].description == "Created"
    assert model.components.security_schemes["Bearer"].scheme == "bearer"
    assert model.components.callbacks["JobEvent"]


@pytest.mark.parametrize(
    "component,value",
    [
        ("schemas", "not-a-schema"),
        ("responses", "created"),
        ("parameters", {"name": "missing-location"}),
        ("examples", {"externalValue": 7}),
        ("requestBodies", {"content": {}}),
        ("headers", {"schema": 7}),
        ("securitySchemes", {"type": "http"}),
        ("links", {"operationId": 7}),
        ("callbacks", {"onEvent": {"post": {"operationId": "broken", "responses": {}}}}),
    ],
)
def test_openapi_rejects_malformed_component_objects(component: str, value) -> None:
    content = _openapi_with_components()
    content["components"][component]["Bad"] = value
    with pytest.raises(ValidationError):
        validate_content("openapi", content)


def test_openapi_reference_must_match_expected_component_kind_even_if_shape_overlaps() -> None:
    content = _openapi_with_components()
    content["paths"]["/jobs"]["post"]["responses"]["201"] = {"$ref": "#/components/requestBodies/JobInput"}
    with pytest.raises(ValidationError, match="expected OpenAPI response object"):
        validate_content("openapi", content)


def test_openapi_skips_payload_refs_but_validates_real_schema_pointer() -> None:
    content = _openapi_with_components()
    content["components"]["schemas"]["Customer"] = {"allOf": [{"type": "object"}]}
    schema = content["components"]["schemas"]["Job"]
    schema["properties"]["customer"] = {"$ref": "#/components/schemas/Customer/allOf/0"}
    schema["example"] = {"$ref": "https://example.invalid/not-a-reference"}
    schema["examples"] = [{"$ref": "#/components/schemas/Missing"}]
    schema["default"] = {"$ref": "#/components/schemas/Missing"}
    schema["enum"] = [{"$ref": "#/components/schemas/Missing"}]
    schema["const"] = {"$ref": "#/components/schemas/Missing"}
    validate_content("openapi", content)


@pytest.mark.parametrize("index", ["-1", "01", "+1", "-"])
def test_openapi_rejects_invalid_json_pointer_array_indices(index: str) -> None:
    content = _openapi_with_components()
    content["components"]["schemas"]["Customer"] = {"allOf": [{"type": "object"}]}
    content["components"]["schemas"]["Job"]["properties"]["customer"] = {
        "$ref": f"#/components/schemas/Customer/allOf/{index}"
    }
    with pytest.raises(ValidationError, match="invalid JSON Pointer array index"):
        validate_content("openapi", content)


def test_openapi_rejects_invalid_json_pointer_escape_and_property_named_payload_still_validates() -> None:
    invalid_escape = _openapi_with_components()
    invalid_escape["components"]["schemas"]["Job"]["properties"]["customer"] = {
        "$ref": "#/components/schemas/Customer~2bad"
    }
    with pytest.raises(ValidationError, match="invalid JSON Pointer escape"):
        validate_content("openapi", invalid_escape)

    payload_property = _openapi_with_components()
    payload_property["components"]["schemas"]["Job"]["properties"]["default"] = {
        "$ref": "#/components/schemas/Missing"
    }
    with pytest.raises(ValidationError, match="unresolved OpenAPI reference"):
        validate_content("openapi", payload_property)

    payload_definition = _openapi_with_components()
    payload_definition["components"]["schemas"]["Job"]["$defs"] = {
        "example": {"$ref": "#/components/schemas/Missing"}
    }
    with pytest.raises(ValidationError, match="unresolved OpenAPI reference"):
        validate_content("openapi", payload_definition)


def _composite_database() -> dict:
    value = deepcopy(valid_contents()["database"])
    user = value["entities"][0]
    for attribute in user["attributes"]:
        attribute["primary_key"] = False
        attribute["unique"] = False
    user["keys"] = [
        {"kind": "primary", "attributes": ["id", "email"]},
        {"kind": "unique", "attributes": ["email"]},
    ]
    job = value["entities"][1]
    job["attributes"].append(
        {"name": "user_email", "data_type": "text", "required": True, "references": "User.email"}
    )
    job["keys"] = [
        {
            "kind": "foreign",
            "attributes": ["user_id", "user_email"],
            "references": ["User.id", "User.email"],
        }
    ]
    value["relationships"][0]["from_attributes"] = ["id", "email"]
    value["relationships"][0]["to_attributes"] = ["user_id", "user_email"]
    return value


def test_database_composite_foreign_declarations_and_relationship_validate() -> None:
    model = validate_content("database", _composite_database())
    assert model.entities[0].keys[0].attributes == ["id", "email"]
    assert model.entities[1].keys[0].references == ["User.id", "User.email"]


def test_database_relationship_requires_equal_attribute_arity() -> None:
    value = _composite_database()
    value["relationships"][0]["to_attributes"] = ["user_id"]
    with pytest.raises(ValidationError, match="relationship source and target attributes must have equal arity"):
        validate_content("database", value)


def test_database_foreign_key_requires_composite_target_arity() -> None:
    value = _composite_database()
    value["entities"][1]["keys"][0]["references"] = "User.id"
    with pytest.raises(ValidationError, match="foreign key attributes and target references must have equal arity"):
        validate_content("database", value)


@pytest.mark.parametrize("attribute_name,target", [("user_id", "User.email"), ("user_email", "User.id")])
def test_database_attribute_and_entity_key_foreign_declarations_must_agree(
    attribute_name: str, target: str
) -> None:
    value = _composite_database()
    attribute = next(item for item in value["entities"][1]["attributes"] if item["name"] == attribute_name)
    attribute["references"] = target
    with pytest.raises(ValidationError, match="foreign declarations disagree"):
        validate_content("database", value)


def test_duplicate_reference_lists_share_validation_across_document_models() -> None:
    cases = []

    frd = deepcopy(valid_contents()["frd"])
    frd["requirements"][0]["dependencies"] = ["R-002", "R-002"]
    cases.append(("frd", frd, "dependencies"))

    nfr = deepcopy(valid_contents()["nfr"])
    nfr["requirements"][0]["affected_requirement_ids"] = ["R-001", "R-001"]
    cases.append(("nfr", nfr, "affected_requirement_ids"))

    backend = deepcopy(valid_contents()["backend"])
    backend["requirement_traceability"][0]["component_ids"] = ["C-JOBS", "C-JOBS"]
    cases.append(("backend", backend, "component_ids"))

    jira = deepcopy(valid_contents()["jira_plan"])
    jira["tasks"][0]["requirement_ids"] = ["R-001", "R-001"]
    cases.append(("jira_plan", jira, "requirement_ids"))

    jira_dependencies = deepcopy(valid_contents()["jira_plan"])
    jira_dependencies["tasks"][1]["dependencies"] = ["ACME-101", "ACME-101"]
    cases.append(("jira_plan", jira_dependencies, "dependencies"))

    block_tasks = deepcopy(valid_contents()["jira_plan"])
    block_tasks["delivery_blocks"][0]["task_ids"] = ["ACME-101", "ACME-101", "ACME-102"]
    cases.append(("jira_plan", block_tasks, "task_ids"))

    database = deepcopy(valid_contents()["database"])
    database["indexes"][0]["attributes"] = ["user_id", "user_id"]
    cases.append(("database", database, "attributes"))

    relationship = _composite_database()
    relationship["relationships"][0]["from_attributes"] = ["id", "id"]
    cases.append(("database", relationship, "from_attributes"))

    for kind, value, field in cases:
        with pytest.raises(ValidationError, match=f"duplicate {field} reference ID"):
            validate_content(kind, value)


def callback_path(operation_id: str) -> dict:
    return {
        "{$request.body#/callbackUrl}": {
            "post": {
                "operationId": operation_id,
                "responses": {"200": {"description": "Callback received"}},
            },
        },
    }


def test_openapi_rejects_duplicate_operation_id_between_path_and_callback() -> None:
    value = deepcopy(valid_contents()["openapi"])
    value["paths"]["/jobs"]["post"]["callbacks"] = {"jobEvent": callback_path("listJobs")}
    with pytest.raises(ValidationError, match="duplicate OpenAPI operationId listJobs"):
        validate_content("openapi", value)


def test_openapi_rejects_duplicate_operation_id_between_callbacks() -> None:
    value = deepcopy(valid_contents()["openapi"])
    callbacks = value["components"].setdefault("callbacks", {})
    callbacks["FirstEvent"] = callback_path("sharedCallback")
    callbacks["SecondEvent"] = callback_path("sharedCallback")
    with pytest.raises(ValidationError, match="duplicate OpenAPI operationId sharedCallback"):
        validate_content("openapi", value)
