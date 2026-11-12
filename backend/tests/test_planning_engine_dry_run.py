"""A generated Jira plan is stored only when the engine would price it (an engine dry run inside the correction loop).

The three plans below are real model replies (fixtures/jira_plans): each failed at the engine after generation had
accepted it. Each is sent as a first reply, the correction must name its exact problem, and a corrected second reply is
stored and prices as a complete run."""

from __future__ import annotations

import functools
import json
import re
import time
from copy import deepcopy
from pathlib import Path

import pytest
from sqlmodel import Session, select

from app.core.config import get_settings
from app.estimation.methods.catalog_loader import load_catalog
from app.models import PlanningDocument, PlanningDocumentVersion, Proposal
from app.services import hermes_client, write_jobs
from app.services.planning_documents import engine_check, generate
from app.services.planning_documents.schemas import validate_content
from test_planning_document_generation import engine, request, seed  # noqa: F401
from tests.test_ledger_attribution import gateway  # noqa: F401
from tests.test_story_point_engine import jira_plan

FIXTURES = Path(__file__).parent / "fixtures" / "jira_plans"


@pytest.fixture
def owner_rate_off(monkeypatch):
    """The owner's hours-per-story-point rule off: for a test whose subject is the model's own rate (hours of a block it
    wrote at another rate, a figure over the cap that only that rate produces)."""
    monkeypatch.setattr(get_settings(), "planning_hours_per_story_point", None)


def real_plan(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def _fix_unknown_keys(plan):
    for task in plan["tasks"]:
        task["coverage_key"] = "functional.build" if task["requirement_ids"] else "delivery.discovery"


def _fix_unowned_requirement(plan):
    ids = [item["id"] for item in plan["functional_requirements"]]
    for index, task in enumerate(plan["tasks"]):
        task["requirement_ids"] = [ids[index]] if index < len(ids) else []
        task["coverage_key"] = "functional.build" if task["requirement_ids"] else "delivery.handoff"


def _fix_over_cap_block(plan):
    owners = {"APP-1": ["R-001"], "APP-2": ["R-002"], "APP-3": ["R-003"], "APP-4": ["R-004"], "APP-5": ["R-005"],
              "APP-6": ["R-006"], "APP-7": ["R-007"], "APP-8": []}  # one block owns each requirement
    for task in plan["tasks"]:
        task["requirement_ids"] = owners[task["id"]]
        task["coverage_key"] = "functional.build" if owners[task["id"]] else "delivery.handoff"
    blocks = plan["delivery_blocks"]
    big = next(block for block in blocks if block["id"] == "DB-2")  # 155 hours: APP-3, APP-4, APP-5, APP-7
    rest = deepcopy(big)
    big.update(task_ids=["APP-3", "APP-4"], story_points="18", hours="90")
    rest.update(id="DB-2B", title="Submission and usability", task_ids=["APP-5", "APP-7"], story_points="13",
                hours="65", dependencies=[],
                acceptance_criteria=[{"id": "AC-901", "statement": "Submission and usability are accepted.",
                                      "verification": "Demonstration"}])
    blocks.insert(blocks.index(big) + 1, rest)


REAL = [
    ("real_unknown_coverage_keys", _fix_unknown_keys,
     ["coverage key R-001 is not in the catalog in BLK-002 (WP-002)", "functional.plan"]),
    ("real_unowned_requirement", _fix_unowned_requirement,
     ["requirement R-001 must have exactly one functional owner; found []"]),
    ("real_block_over_cap", _fix_over_cap_block, ["DB-2 has 155 hours, exceeding the 100-hour cap"]),
]


def generate_plan(gateway, engine, replies, *, cap=100, methodology="story_points", check=True):  # noqa: F811
    """Generate only the Jira plan from scripted replies; (run, stored content or None, the proposal). ``check`` is the
    unattended chain's request for the engine dry run (the manual route does not make it)."""
    proposal, snapshot = seed(engine)
    with Session(engine) as session:
        row = session.get(Proposal, proposal.id)
        row.max_block_hours = cap
        row.bidding_methodology = methodology
        session.add(row)
        session.commit()
    answers = iter(replies)
    gateway["respond"] = lambda _system, _user: next(answers)
    # The chain asks for the dry run; the manual route is the job's own writer, called exactly as the route calls it.
    writer = {"writer": functools.partial(generate.generate_documents, engine_check=True)} if check else {}
    with Session(engine) as session:
        run = write_jobs.run_write(session, proposal.id, "planning_documents", request(snapshot, ["jira_plan"]),
                                   **writer)
        stored = None
        if run.status == "completed":
            stored = session.exec(select(PlanningDocumentVersion).join(
                PlanningDocument, PlanningDocument.id == PlanningDocumentVersion.document_id).where(
                PlanningDocument.proposal_id == proposal.id, PlanningDocument.kind == "jira_plan")).one().content
    return run, stored, proposal


@pytest.mark.parametrize("name,fix,named", REAL, ids=[item[0] for item in REAL])
def test_a_real_plan_the_engine_would_refuse_is_corrected_and_the_corrected_plan_prices(gateway, engine, name, fix, named, monkeypatch):  # noqa: F811
    if name == "real_block_over_cap":  # the 155 hours are the model's rate of 5; the owner's rate would make 124
        monkeypatch.setattr(get_settings(), "planning_hours_per_story_point", None)
    corrected = real_plan(name)
    fix(corrected)
    run, stored, proposal = generate_plan(gateway, engine, [json.dumps(real_plan(name)), json.dumps(corrected)])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 2
    correction = gateway["sent"][1][-1]["content"]
    for text in named:
        assert text in correction
    assert "input_value" not in correction and "errors.pydantic.dev" not in correction
    with Session(engine) as session:
        engine_check.dry_run(session, session.get(Proposal, proposal.id), validate_content("jira_plan", stored))


def test_the_dry_run_is_fast_enough_to_sit_in_the_correction_loop(engine):  # noqa: F811
    proposal, _ = seed(engine)
    plan = real_plan("real_unknown_coverage_keys")
    _fix_unknown_keys(plan)
    model = validate_content("jira_plan", plan)
    with Session(engine) as session:
        row = session.get(Proposal, proposal.id)
        engine_check.dry_run(session, row, model)  # the first run loads the registry and the catalog
        started = time.perf_counter()
        engine_check.dry_run(session, row, model)
        elapsed = time.perf_counter() - started
    print(f"dry run: {elapsed:.3f}s")
    assert elapsed < 2.0


def test_a_plan_that_breaks_no_engine_rule_is_stored_after_one_call(gateway, engine):  # noqa: F811
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(jira_plan())])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1 and stored["tasks"]


def test_an_error_that_is_not_a_value_error_leaves_the_check_unchanged(engine, monkeypatch):  # noqa: F811
    proposal, _ = seed(engine)
    model = validate_content("jira_plan", jira_plan())

    def boom(*_args, **_kwargs):
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr("app.services.engine_runs.pipeline.run_engines", boom)
    with Session(engine) as session, pytest.raises(RuntimeError, match="registry unreadable"):
        engine_check.dry_run(session, session.get(Proposal, proposal.id), model)


# --- rules a model-written plan can break, each verified against the dry run before the prompt states it -------------

def _rejects(plan, text, engine, *, cap=100):  # noqa: F811
    proposal, _ = seed(engine)
    with Session(engine) as session:
        row = session.get(Proposal, proposal.id)
        row.max_block_hours = cap
        with pytest.raises(ValueError, match=re.escape(text)):
            engine_check.dry_run(session, row, validate_content("jira_plan", plan))


def _good_real_plan():
    plan = real_plan("real_unknown_coverage_keys")
    _fix_unknown_keys(plan)
    return plan


def _add_block(plan, number, key, requirements=()):
    task = deepcopy(plan["tasks"][-1])
    task.update(id=f"EXTRA-{number}", requirement_ids=list(requirements), coverage_key=key, dependencies=[],
                epic_id=plan["delivery_blocks"][-1]["epic_id"])
    task["acceptance_criteria"] = [{**task["acceptance_criteria"][0], "id": f"AC-9{number:02d}"}]
    plan["tasks"].append(task)
    block = deepcopy(plan["delivery_blocks"][-1])
    block.update(id=f"BLK-9{number}", task_ids=[task["id"]], dependencies=[], story_points=task["story_points"],
                 hours=str(float(task["story_points"]) * float(task["hours_per_story_point"])))
    block["acceptance_criteria"] = [{**block["acceptance_criteria"][0], "id": f"AC-8{number:02d}"}]
    plan["delivery_blocks"].append(block)


def test_one_non_functional_key_in_two_blocks_without_requirements_is_refused(engine):  # noqa: F811
    plan = _good_real_plan()
    _add_block(plan, 1, "delivery.discovery")
    _add_block(plan, 2, "delivery.discovery")
    _rejects(plan, "both own delivery.discovery at *", engine)


def test_a_functional_key_on_a_task_without_requirement_ids_is_refused(engine):  # noqa: F811
    plan = _good_real_plan()
    _add_block(plan, 1, "functional.build")
    _rejects(plan, "both own functional.build at R-001", engine)


@pytest.mark.parametrize("field,value,text", [
    ("evidence", "x" * 301, "note must be at most 300 characters"),
    ("evidence", "about 40 hours of work", "note must not carry money, percentages or hours"),
    ("evidence", "roughly 50% of it", "note must not carry money, percentages or hours"),
    ("block_title", "Costs $5,000", "title must not carry money, percentages or hours"),
    ("block_title", "x" * 121, "title must be at most 120 characters"),
])
def test_engine_text_rules_the_prompt_states_are_enforced_by_the_dry_run(engine, field, value, text):  # noqa: F811
    plan = _good_real_plan()
    if field == "evidence":
        plan["tasks"][0]["evidence_basis"]["note"] = value
    else:
        plan["delivery_blocks"][0]["title"] = value
    _rejects(plan, text, engine)


# --- the prompt: derived from the code, and read on the message that is actually sent ---------------------------------

def sent_system(gateway, engine, kind, reply, cap=100, methodology="story_points"):  # noqa: F811
    proposal, snapshot = seed(engine)
    with Session(engine) as session:
        row = session.get(Proposal, proposal.id)
        row.max_block_hours = cap
        row.bidding_methodology = methodology
        session.add(row)
        session.commit()
    gateway["respond"] = lambda _system, _user: json.dumps(reply)
    with Session(engine) as session:
        write_jobs.run_write(session, proposal.id, "planning_documents", request(snapshot, [kind]))
    return gateway["sent"][0][0]["content"]


def test_the_catalog_keys_in_the_jira_prompt_are_the_catalogs_keys(gateway, engine):  # noqa: F811
    system = sent_system(gateway, engine, "jira_plan", jira_plan())
    listed = re.search(r"coverage_key is exactly one of \[(.*?)\]", system)
    assert listed is not None
    assert [key.strip() for key in listed.group(1).split(",")] == list(load_catalog().keys)


def test_the_jira_prompt_states_the_ownership_and_text_rules(gateway, engine):  # noqa: F811
    system = sent_system(gateway, engine, "jira_plan", jira_plan())
    for sentence in (
        "functional.* keys are for tasks that implement a functional requirement",
        "every requirement in functional_requirements is referenced through requirement_ids by tasks in exactly one "
        "delivery block",
        "never by none, never by tasks in two blocks",
        "a task with no requirement_ids never carries a functional.* key",
        "each nfr.*, delivery.* or ai_oversight.* key is used in one delivery block only",
        "an evidence note is at most 300 characters",
        "delivery block titles are at most 120 characters",
        "carry no money, percentages or hours",
        "No task and no delivery block may exceed 100 hours",
    ):
        assert sentence in system, sentence


def test_the_roles_and_numbers_are_stated_and_the_cap_only_when_one_is_set(gateway, engine):  # noqa: F811
    from app.services.planning_documents.schemas import ENGINE_ROLES
    system = sent_system(gateway, engine, "jira_plan", jira_plan(), cap=None)
    assert all(role in system for role in ENGINE_ROLES) and "numbers too" in system
    assert "primary_role is exactly one of" in system and "may exceed" not in system


def test_other_kinds_get_none_of_the_jira_rules(gateway, engine):  # noqa: F811
    from test_planning_document_schemas import valid_contents
    system = sent_system(gateway, engine, "brd", valid_contents()["brd"])
    assert "Plan rules" not in system and "coverage_key" not in system and "may exceed" not in system


def test_the_database_rules_are_in_the_message_sent_for_that_kind_only(gateway, engine):  # noqa: F811
    from test_planning_document_schemas import valid_contents
    system = sent_system(gateway, engine, "database", valid_contents()["database"])
    assert "exactly one primary key" in system and "Plan rules" not in system


# --- block totals and block dependencies are derived: repaired, not sent back ------------------------------------------

def test_wrong_block_totals_are_replaced_by_the_task_sums_without_a_second_call(gateway, engine, owner_rate_off):  # noqa: F811
    plan = jira_plan()
    for block in plan["delivery_blocks"]:
        block["story_points"], block["hours"] = "1", "1"
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(plan)])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    from decimal import Decimal
    tasks = {task["id"]: task for task in stored["tasks"]}
    for block in stored["delivery_blocks"]:
        members = [tasks[task_id] for task_id in block["task_ids"]]
        assert Decimal(block["story_points"]) == sum(Decimal(t["story_points"]) for t in members)
        assert Decimal(block["hours"]) == sum(Decimal(t["story_points"]) * Decimal(t["hours_per_story_point"])
                                              for t in members)
    assert [b["hours"] for b in stored["delivery_blocks"]] == ["60", "60", "40"]


@pytest.mark.parametrize("mutate", [
    lambda plan: plan["delivery_blocks"][1].update(dependencies=["BLOCK-Z"]),  # a block that does not exist
    lambda plan: (plan["delivery_blocks"][0].update(dependencies=["BLOCK-B"]),  # a stated cycle
                  plan["delivery_blocks"][1].update(dependencies=["BLOCK-A"])),
    lambda plan: plan["delivery_blocks"][2].update(dependencies=["BLOCK-C"]),  # a block depending on itself
], ids=["unknown block", "cycle", "itself"])
def test_block_dependencies_that_fail_the_schema_are_replaced_by_the_derived_ones(gateway, engine, mutate):  # noqa: F811
    plan = jira_plan()
    mutate(plan)
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(plan)])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    assert {b["id"]: b["dependencies"] for b in stored["delivery_blocks"]} == {
        "BLOCK-A": [], "BLOCK-B": ["BLOCK-A"], "BLOCK-C": ["BLOCK-B"]}


# --- the check is the unattended chain's: the manual route stores the reply as an editable draft --------------------------

def test_manual_generation_on_a_bottom_up_proposal_stores_the_real_reply_in_one_send_without_engine_rules(gateway, engine):  # noqa: F811
    reply = real_plan("real_unknown_coverage_keys")
    reply["tasks"][0]["primary_role"] = "AWS Data Engineer"
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(reply)], methodology="bottom_up", check=False)
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    assert stored["tasks"][0]["primary_role"] == "AWS Data Engineer"  # roles are mapped for story points only
    assert stored["tasks"][0]["coverage_key"] == real_plan("real_unknown_coverage_keys")["tasks"][0]["coverage_key"]
    system = gateway["sent"][0][0]["content"]
    assert "Plan rules" in system and "story_points and hours_per_story_point are always numbers" in system
    for engine_rule in ("coverage_key is exactly one of", "primary_role is exactly one of", "Ownership:",
                        "delivery block titles are at most 120", "may exceed"):
        assert engine_rule not in system, engine_rule


def test_manual_generation_on_a_story_point_proposal_states_the_rules_but_runs_no_dry_run(gateway, engine, monkeypatch):  # noqa: F811
    def never(*_args, **_kwargs):
        raise AssertionError("the manual route must not run the engine dry run")

    monkeypatch.setattr(engine_check, "dry_run", never)
    reply = real_plan("real_unknown_coverage_keys")
    reply["tasks"][0]["primary_role"] = "AWS Data Engineer"
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(reply)], check=False)
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1 and stored["tasks"]
    system = gateway["sent"][0][0]["content"]
    assert "coverage_key is exactly one of" in system and "Ownership:" in system
    assert stored["tasks"][0]["primary_role"] == "engineer_qa"  # the prompt asked for the four roles, so the title is mapped


def test_the_chain_still_corrects_with_the_dry_run(gateway, engine):  # noqa: F811
    corrected = real_plan("real_unknown_coverage_keys")
    _fix_unknown_keys(corrected)
    run, _, _ = generate_plan(gateway, engine, [json.dumps(real_plan("real_unknown_coverage_keys")),
                                                json.dumps(corrected)])
    assert run.status == "completed" and len(gateway["sent"]) == 2
