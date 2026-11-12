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


def _stored(engine, proposal, kind):
    from sqlmodel import select
    from app.models import PlanningDocument, PlanningDocumentVersion
    with Session(engine) as session:
        return session.exec(select(PlanningDocumentVersion).join(
            PlanningDocument, PlanningDocument.id == PlanningDocumentVersion.document_id).where(
            PlanningDocument.proposal_id == proposal.id, PlanningDocument.kind == kind)).one().content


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
    run, proposal = _generate(gateway, engine, "jira_plan", [json.dumps(plan)])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    stored = _stored(engine, proposal, "jira_plan")
    assert [c["id"] for t in stored["tasks"] for c in t["acceptance_criteria"]] == ["AC-001", "AC-202"]  # the fixture's block holds AC-201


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
    run, _ = _generate(gateway, engine, "jira_plan", [json.dumps(bad)] * 3)
    assert run.status == "failed" and len(gateway["sent"]) == 3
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


@pytest.mark.parametrize("mutate", [_flag_and_key, _duplicate_key_entries])
def test_a_primary_key_declared_twice_is_repaired_without_a_second_call(gateway, engine, mutate):  # noqa: F811
    run, proposal = _generate(gateway, engine, "database", [json.dumps(_database_with(mutate))])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    entity = _stored(engine, proposal, "database")["entities"][0]
    declared = [a["name"] for a in entity["attributes"] if a.get("primary_key")]
    declared += [key["attributes"] for key in entity.get("keys") or [] if key["kind"] == "primary"]
    assert len(declared) == 1  # one declaration of the key, not two


def test_a_composite_key_of_flagged_attributes_needs_no_repair(gateway, engine):  # noqa: F811
    run, proposal = _generate(gateway, engine, "database", [json.dumps(_database_with(_composite_flags))])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    entity = _stored(engine, proposal, "database")["entities"][0]
    assert [a["name"] for a in entity["attributes"] if a.get("primary_key")] == ["id", "email"]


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


# --- the Jira plan inside the correction loop: derived block dependencies, the hour cap, mapped roles -------------

def _sp_plan(mutate=None):
    plan = jira_plan()
    if mutate:
        mutate(plan)
    return plan


def _generate_capped(gateway, engine, replies, cap=100):  # noqa: F811
    proposal, snapshot = seed(engine)
    with Session(engine) as session:
        row = session.get(type(proposal), proposal.id)
        row.max_block_hours = cap
        session.add(row)
        session.commit()
    answers = iter(replies)
    gateway["respond"] = lambda _system, _user: next(answers)
    with Session(engine) as session:
        run = write_jobs.run_write(session, proposal.id, "planning_documents", request(snapshot, ["jira_plan"]))
        stored = None
        if run.status == "completed":
            from sqlmodel import select
            from app.models import PlanningDocument, PlanningDocumentVersion
            stored = session.exec(select(PlanningDocumentVersion).join(
                PlanningDocument, PlanningDocument.id == PlanningDocumentVersion.document_id).where(
                PlanningDocument.proposal_id == proposal.id, PlanningDocument.kind == "jira_plan")).one().content
    return run, stored


def _wrong_block_dependencies(plan):
    plan["delivery_blocks"][1]["dependencies"] = []  # BLOCK-B is derived to depend on BLOCK-A
    plan["delivery_blocks"][2]["dependencies"] = ["BLOCK-A", "BLOCK-B"]  # BLOCK-C is derived to depend on BLOCK-B only


def test_wrong_block_dependencies_are_replaced_by_the_derived_ones_without_a_second_call(gateway, engine):  # noqa: F811
    run, stored = _generate_capped(gateway, engine, [json.dumps(_sp_plan(_wrong_block_dependencies))])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    assert {b["id"]: b["dependencies"] for b in stored["delivery_blocks"]} == {
        "BLOCK-A": [], "BLOCK-B": ["BLOCK-A"], "BLOCK-C": ["BLOCK-B"]}


def _over_cap_task(plan):
    plan["tasks"][0]["hours_per_story_point"] = "12"  # JIRA-1: 10 x 12 = 120 hours
    plan["delivery_blocks"][0]["hours"] = "140"  # with JIRA-2's 20: the block's totals still reconcile


def _over_cap_block(plan):
    for task in plan["tasks"][:2]:  # JIRA-1 and JIRA-2 are BLOCK-A: 60 + 60 = 120 hours, each task within the cap
        task["story_points"], task["hours_per_story_point"] = "10", "6"
    plan["delivery_blocks"][0].update(story_points="20", hours="120")


@pytest.mark.parametrize("mutate,message", [
    (_over_cap_task, "JIRA-1 has 120 hours, exceeding the 100-hour cap"),
    (_over_cap_block, "BLOCK-A has 120 hours, exceeding the 100-hour cap"),
])
def test_an_over_cap_plan_gets_the_exact_message_as_a_correction(gateway, engine, mutate, message):  # noqa: F811
    run, stored = _generate_capped(gateway, engine, [json.dumps(_sp_plan(mutate)), json.dumps(_sp_plan())])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 2
    assert message in gateway["sent"][1][-1]["content"]


def test_the_jira_plan_gets_two_correction_requests_and_other_kinds_one(gateway, engine):  # noqa: F811
    bad = json.dumps(_sp_plan(_over_cap_task))
    run, _ = _generate_capped(gateway, engine, [bad, bad, json.dumps(_sp_plan())])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 3
    gateway["sent"].clear()
    run, _ = _generate_capped(gateway, engine, [bad, bad, bad])
    assert run.status == "failed" and len(gateway["sent"]) == 3 and "exceeding the 100-hour cap" in run.error_message


def test_roles_are_mapped_before_the_tie_check_and_stored_as_engine_roles(gateway, engine):  # noqa: F811
    def titles_in_one_epic(plan):
        plan.pop("delivery_blocks")  # one derived block per epic
        plan["tasks"][0]["primary_role"] = "Python Developer"
        plan["tasks"][1]["primary_role"] = "Backend Engineer"  # both engineer_qa: no tie once mapped
        plan["tasks"][0]["hours_per_story_point"] = plan["tasks"][1]["hours_per_story_point"] = "4"
        plan["tasks"][0]["story_points"] = plan["tasks"][1]["story_points"] = "5"
    run, stored = _generate_capped(gateway, engine, [json.dumps(_sp_plan(titles_in_one_epic))])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    assert {t["primary_role"] for t in stored["tasks"]} <= set(ENGINE_ROLES)


def test_the_jira_prompt_states_the_cap_only_when_one_is_set_and_other_kinds_get_no_jira_rules():
    from app.services.planning_documents import generate
    capped = generate._system("jira_plan", 100)
    assert "No task and no delivery block may exceed 100 hours" in capped
    assert "story_points x hours_per_story_point" in capped and "numbers too" in capped
    assert "may exceed" not in generate._system("jira_plan", None)
    assert "Plan rules" not in generate._system("database") and "Plan rules" not in generate._system("brd")
    assert "exactly one primary key" in generate._system("database")
    assert "exactly one primary key" not in generate._system("jira_plan", 100)


# --- the repair's own rules, asserted on the values it produces --------------------------------------------------

def test_renumbering_gives_later_holders_the_next_unused_numbers_tasks_then_blocks():
    from app.services.planning_documents.repair import repair_content
    plan = _sp_plan()
    for owner in [*plan["tasks"], *plan["delivery_blocks"]]:
        owner["acceptance_criteria"][0]["id"] = "AC-007"
    fixed = repair_content("jira_plan", plan)
    task_ids = [c["id"] for t in fixed["tasks"] for c in t["acceptance_criteria"]]
    block_ids = [c["id"] for b in fixed["delivery_blocks"] for c in b["acceptance_criteria"]]
    assert task_ids == ["AC-007", "AC-008", "AC-009", "AC-010"]
    assert block_ids == ["AC-011", "AC-012", "AC-013"]  # the block branch
    assert plan["tasks"][1]["acceptance_criteria"][0]["id"] == "AC-007"  # the input is not changed


def test_frd_duplicate_acceptance_ids_are_renumbered_without_a_second_call(gateway, engine):  # noqa: F811
    frd = deepcopy(valid_contents()["frd"])
    for requirement in frd["requirements"]:
        requirement["acceptance_criteria"][0]["id"] = "AC-001"
    run, proposal = _generate(gateway, engine, "frd", [json.dumps(frd)])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    stored = _stored(engine, proposal, "frd")
    assert [c["id"] for r in stored["requirements"] for c in r["acceptance_criteria"]] == ["AC-001", "AC-002"]


def test_only_a_true_primary_key_flag_counts_and_a_non_list_keys_is_left_alone():
    from app.services.planning_documents.repair import repair_content
    entity = _database_with(lambda e: e.update(keys=[{"kind": "primary", "attributes": ["email"]}]))["entities"][0]
    entity["attributes"][0]["primary_key"] = "false"  # truthy text is not the flag
    entity["attributes"][1]["primary_key"] = True
    fixed = repair_content("database", {"entities": [entity]})["entities"][0]
    assert fixed["keys"] == []  # email flagged True and listed as the primary key: the same key declared twice
    odd = {"name": "X", "attributes": [], "keys": "primary"}
    assert repair_content("database", {"entities": [odd]})["entities"][0]["keys"] == "primary"
