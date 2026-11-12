"""Engine-chain reliability: job-title roles reach the engine as engine roles, and the three failing model shapes
(duplicate acceptance ids, non-numeric hours, several primary keys) recover or fail with a clear reason."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest
from pydantic import ValidationError
from sqlmodel import Session

from app.services import hermes_client, write_jobs
from app.services.planning_documents import service as planning_service
from app.services.planning_documents.schemas import CONTENT_MODELS, DatabaseEntity, engine_role
from test_planning_document_generation import request, seed  # noqa: F401
from test_planning_document_generation import engine  # noqa: F401
from test_planning_document_schemas import valid_contents
from tests.test_ledger_attribution import gateway  # noqa: F401
from tests.test_mixed_pipeline import db  # noqa: F401
from tests.test_story_point_engine import jira_plan, persist_jira_version

JOB_TITLES = ["n8n Automation Developer", "AWS Data Engineer", "Senior Solutions Architect", "Project Manager",
              "DevOps Engineer", "Quality Assurance Analyst", "Technical Writer"]
ENGINE_ROLES = {"project_management", "senior", "engineer_qa", "devops"}


@pytest.mark.parametrize("title,expected", [
    ("n8n Automation Developer", "engineer_qa"), ("AWS Data Engineer", "engineer_qa"),
    ("Senior Solutions Architect", "senior"), ("Technical Lead", "senior"),
    ("Project Manager", "project_management"), ("Scrum Master", "project_management"),
    ("DevOps Engineer", "devops"), ("Site Reliability Engineer", "devops"),
    ("QA Engineer", "engineer_qa"), ("senior", "senior"), ("Engineer QA", "engineer_qa"),
    ("Technical Writer", "engineer_qa"), ("", "engineer_qa"),
])
def test_engine_role_maps_titles_with_one_default(title, expected):
    assert engine_role(title) == expected


def test_job_title_roles_in_a_stored_plan_still_create_a_valid_run(db):  # noqa: F811
    session, proposal = db
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    session.add(proposal)
    session.commit()
    plan = jira_plan()
    for index, task in enumerate(plan["tasks"]):
        task["primary_role"] = JOB_TITLES[index % len(JOB_TITLES)]
    for index, block in enumerate(plan.get("delivery_blocks") or []):
        block["primary_role"] = JOB_TITLES[index % len(JOB_TITLES)]
    version = persist_jira_version(proposal, plan)

    run = planning_service.create_run_from_jira(session, proposal.id, version.document_id, version.id)

    assert run.status == "complete", run.reason
    roles = {task["primary_role"] for block in run.inputs["delivery_blocks"] for task in block["tasks"]}
    assert roles <= ENGINE_ROLES and len(roles) > 1


def test_jira_schema_offers_only_engine_roles_to_the_model():
    schema = json.dumps(CONTENT_MODELS["jira_plan"].model_json_schema())
    for role in ENGINE_ROLES:
        assert role in schema




def _generate(gateway, engine, kind, replies):  # noqa: F811
    proposal, snapshot = seed(engine)
    answers = iter(replies)
    gateway["respond"] = lambda _system, _user: next(answers)
    with Session(engine) as session:
        run = write_jobs.run_write(session, proposal.id, "planning_documents", request(snapshot, [kind]))
    return run, proposal


def test_duplicate_acceptance_ids_are_renumbered_without_a_second_model_call(gateway, engine):  # noqa: F811
    plan = deepcopy(valid_contents()["jira_plan"])
    ids = [c for t in plan["tasks"] for c in t["acceptance_criteria"]]
    for criterion in ids:
        criterion["id"] = "AC-001"
    run, _ = _generate(gateway, engine, "jira_plan", [json.dumps(plan)])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1


def test_non_numeric_hours_get_one_correction_request_naming_the_field(gateway, engine):  # noqa: F811
    bad = deepcopy(valid_contents()["jira_plan"])
    bad["tasks"][0]["hours_per_story_point"] = "not_provided"
    run, _ = _generate(gateway, engine, "jira_plan", [json.dumps(bad), json.dumps(valid_contents()["jira_plan"])])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 2
    correction = gateway["sent"][1][-1]["content"]
    assert "tasks.0.hours_per_story_point" in correction and "valid decimal" in correction


def test_non_numeric_hours_twice_fails_the_kind_with_a_reason(gateway, engine):  # noqa: F811
    bad = deepcopy(valid_contents()["jira_plan"])
    bad["tasks"][0]["hours_per_story_point"] = "not_provided"
    run, _ = _generate(gateway, engine, "jira_plan", [json.dumps(bad), json.dumps(bad)])
    assert run.status == "failed"
    assert "hours_per_story_point" in run.error_message


def _database_with(mutate):
    content = deepcopy(valid_contents()["database"])
    mutate(content["entities"][0])
    return content


def _flag_and_key(entity):  # id flagged primary_key AND a primary key entry on the same attribute
    entity["keys"] = [{"kind": "primary", "attributes": ["id"]}]


def _duplicate_key_entries(entity):
    entity["attributes"][0]["primary_key"] = False
    entity["keys"] = [{"kind": "primary", "attributes": ["id"]}, {"kind": "primary", "attributes": ["id"]}]


def _composite_flags(entity):
    entity["attributes"][1]["primary_key"] = True  # id + email both flagged: one composite key


@pytest.mark.parametrize("mutate", [_flag_and_key, _duplicate_key_entries, _composite_flags])
def test_redundant_or_composite_primary_keys_are_accepted_without_a_second_call(gateway, engine, mutate):  # noqa: F811
    run, _ = _generate(gateway, engine, "database", [json.dumps(_database_with(mutate))])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1


def test_conflicting_primary_keys_get_one_correction_request(gateway, engine):  # noqa: F811
    def conflicting(entity):
        entity["keys"] = [{"kind": "primary", "attributes": ["id"]}, {"kind": "primary", "attributes": ["email"]}]
    good = valid_contents()["database"]
    run, _ = _generate(gateway, engine, "database", [json.dumps(_database_with(conflicting)), json.dumps(good)])
    assert run.status == "completed", run.error_message
    assert "multiple primary keys" in gateway["sent"][1][-1]["content"]


def test_entity_model_still_rejects_conflicting_primary_keys():
    with pytest.raises(ValidationError, match="multiple primary keys"):
        DatabaseEntity(name="X", attributes=[{"name": "a", "data_type": "t"}, {"name": "b", "data_type": "t"}],
                       keys=[{"kind": "primary", "attributes": ["a"]}, {"kind": "primary", "attributes": ["b"]}])
