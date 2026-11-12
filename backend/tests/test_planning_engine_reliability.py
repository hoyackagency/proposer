"""Engine-chain reliability: job-title roles reach the engine as engine roles, and the three failing model shapes
(duplicate acceptance ids, non-numeric hours, several primary keys) recover or fail with a clear reason."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest
from pydantic import BaseModel, ValidationError
from sqlmodel import Session

from app.services import hermes_client, write_jobs
from app.services.planning_documents import service as planning_service
from app.services.planning_documents.schemas import CONTENT_MODELS, ENGINE_ROLES, DatabaseEntity, engine_role
from app.estimation.methods.packages import Role
from typing import get_args
from test_planning_document_generation import request, seed  # noqa: F401
from test_planning_document_generation import engine  # noqa: F401
from test_planning_document_schemas import valid_contents
from tests.test_ledger_attribution import gateway  # noqa: F401
from tests.test_mixed_pipeline import db  # noqa: F401
from tests.test_story_point_engine import jira_plan, persist_jira_version

JOB_TITLES = ["n8n Automation Developer", "AWS Data Engineer", "Senior Solutions Architect", "Project Manager",
              "DevOps Engineer", "Quality Assurance Analyst", "Technical Writer"]


@pytest.mark.parametrize("title,expected", [
    ("n8n Automation Developer", "engineer_qa"), ("AWS Data Engineer", "engineer_qa"),
    ("Senior Solutions Architect", "senior"), ("Technical Lead", "senior"),
    ("Project Manager", "project_management"), ("Scrum Master", "project_management"),
    ("DevOps Engineer", "devops"), ("Site Reliability Engineer", "devops"),
    ("QA Engineer", "engineer_qa"), ("senior", "senior"), ("Engineer QA", "engineer_qa"),
    ("Technical Writer", "engineer_qa"), ("", "engineer_qa"),
    ("PM", "project_management"), ("Product Manager", "project_management"),
    ("Dev Ops Engineer", "devops"), ("DevSecOps Engineer", "devops"), ("Sr Developer", "senior"),
    ("Lead Generation Specialist", "engineer_qa"), ("Senior Lead Generation Analyst", "senior"),
])
def test_engine_role_maps_titles_with_one_default(title, expected):
    assert engine_role(title) == expected


def test_engine_roles_are_the_engines_own_list():
    assert ENGINE_ROLES == get_args(Role)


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
    assert roles <= set(ENGINE_ROLES) and len(roles) > 1
    stored = {task["primary_role"] for task in version.content["tasks"]}
    assert stored <= set(JOB_TITLES) and not stored <= set(ENGINE_ROLES)  # the stored content is untouched


def test_stored_job_title_draft_still_reviews_and_its_register_downloads(db):  # noqa: F811
    session, proposal = db
    plan = jira_plan()
    for index, task in enumerate(plan["tasks"]):
        task["primary_role"] = JOB_TITLES[index % len(JOB_TITLES)]
    for index, block in enumerate(plan.get("delivery_blocks") or []):
        block["primary_role"] = JOB_TITLES[index % len(JOB_TITLES)]
    version = persist_jira_version(proposal, plan, status="draft")
    assert "n8n Automation Developer" in version.content_json

    reviewed = planning_service.review_document(session, proposal.id, version.document_id)
    assert reviewed.status == "reviewed" and "n8n Automation Developer" in reviewed.content_json
    register = planning_service._derive_register(session, reviewed)
    download = planning_service.download(session, proposal.id, register.document_id, "csv")
    assert "n8n Automation Developer" in download.content


def test_jira_prompt_names_the_engine_roles_and_other_kinds_do_not():
    from app.services.planning_documents import generate
    assert all(role in generate._system("jira_plan") for role in ENGINE_ROLES)
    assert "primary_role is exactly one of" not in generate._system("brd")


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


def _jira_with(mutate):
    content = deepcopy(valid_contents()["jira_plan"])
    mutate(content)
    return content


def _criterion_without_id(plan):
    del plan["tasks"][0]["acceptance_criteria"][0]["id"]


def _criterion_with_unhashable_id(plan):
    plan["tasks"][0]["acceptance_criteria"][0]["id"] = ["AC-001"]


@pytest.mark.parametrize("mutate", [_criterion_without_id, _criterion_with_unhashable_id])
def test_a_reply_the_jira_repair_cannot_read_gets_the_normal_correction_request(gateway, engine, mutate):  # noqa: F811
    run, _ = _generate(gateway, engine, "jira_plan",
                       [json.dumps(_jira_with(mutate)), json.dumps(valid_contents()["jira_plan"])])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 2


def test_database_keys_holding_dicts_get_the_normal_correction_request(gateway, engine):  # noqa: F811
    def dict_attributes(entity):
        entity["keys"] = [{"kind": "primary", "attributes": [{"name": "id"}]},
                          {"kind": "primary", "attributes": [{"name": "id"}]}]
    run, _ = _generate(gateway, engine, "database",
                       [json.dumps(_database_with(dict_attributes)), json.dumps(valid_contents()["database"])])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 2


@pytest.mark.parametrize("kind,mutate", [("jira_plan", _criterion_without_id),
                                         ("jira_plan", _criterion_with_unhashable_id)])
def test_repair_content_returns_the_original_when_it_cannot_repair(kind, mutate):
    from app.services.planning_documents.repair import repair_content
    value = _jira_with(mutate)
    assert repair_content(kind, value) == value


class _Number(BaseModel):
    value: int


def test_check_failure_is_sent_back_like_a_validation_problem(gateway):  # noqa: F811
    replies = iter(['{"value": 1}', '{"value": 2}'])
    gateway["respond"] = lambda _s, _u: next(replies)

    def check(model):
        if model.value < 2:
            raise ValueError("value must be at least 2")

    model = hermes_client.chat_json("p", "sys", "usr", _Number, timeout=5, check=check)
    assert model.value == 2 and len(gateway["sent"]) == 2
    assert "value must be at least 2" in gateway["sent"][1][-1]["content"]


def test_check_failing_after_the_last_attempt_fails_the_call(gateway):  # noqa: F811
    gateway["respond"] = lambda _s, _u: '{"value": 1}'

    def check(model):
        raise ValueError("never good enough")

    with pytest.raises(hermes_client.HermesError, match="never good enough"):
        hermes_client.chat_json("p", "sys", "usr", _Number, timeout=5, check=check, retries=2)
    assert len(gateway["sent"]) == 3


def test_correction_names_every_problem_not_the_first_500_characters(gateway, engine):  # noqa: F811
    bad = deepcopy(valid_contents()["jira_plan"])
    template = bad["tasks"][0]
    bad["tasks"] = []
    for number in range(1, 13):
        task = deepcopy(template)
        task["id"] = f"JIRA-{number}"
        task["acceptance_criteria"][0]["id"] = f"AC-{number:03d}"
        task["story_points"] = task["hours_per_story_point"] = "not_provided"
        bad["tasks"].append(task)
    run, _ = _generate(gateway, engine, "jira_plan", [json.dumps(bad), json.dumps(bad)])
    correction = gateway["sent"][1][-1]["content"]
    assert "tasks.11.hours_per_story_point" in correction and "tasks.11.story_points" in correction
    assert run.status == "failed"


def test_correction_text_is_capped_and_says_how_many_were_left_out():
    exc = ValidationError.from_exception_data("M", [
        {"type": "missing", "loc": ("tasks", index, "x"), "input": {}} for index in range(100)])
    text = hermes_client._problems(exc)
    assert text.count("tasks.") == 40 and "(and 60 more problems not shown)" in text and len(text) < 4200
