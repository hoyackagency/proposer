"""What the correction request says when the engine dry run refuses a Jira plan (fix wave 3, RR5 to RR11).

The engine stops at its first failure, so the correction is built from everything that can be read off the plan itself,
in the order the model should fix it, then the engine's own words. The real plans are model replies saved as fixtures."""

from __future__ import annotations

import json
import re
from copy import deepcopy

import pytest
from sqlmodel import Session

from app.core.config import get_settings
from app.estimation.methods.catalog_loader import load_catalog
from app.models import Proposal
from app.services import offering_planning_chain
from app.services.planning_documents import engine_check, service as planning_service
from app.services.planning_documents.repair import repair_content
from app.services.planning_documents.schemas import validate_content
from test_planning_document_generation import engine, request, seed  # noqa: F401
from test_planning_engine_dry_run import (  # noqa: F401
    _fix_over_cap_block, _fix_unknown_keys, _fix_unowned_requirement, generate_plan, owner_rate_off, real_plan,
    sent_system)
from tests.test_ledger_attribution import gateway  # noqa: F401
from tests.test_mixed_pipeline import db  # noqa: F401
from tests.test_story_point_engine import jira_plan, persist_jira_version

KEYS_HEADER = f"coverage_key must be exactly one of: {', '.join(load_catalog().keys)}"


def tasks_line(plan: dict, task: dict) -> str:
    blocks = {task_id: block["id"] for block in plan["delivery_blocks"] for task_id in block["task_ids"]}
    return (f"task {task['id']} in block {blocks[task['id']]} has coverage_key {task['coverage_key']!r}, "
            "which is not in the catalog")


def correction_for(gateway, engine, plan, then):  # noqa: F811
    """Send ``plan`` as the first reply and ``then`` (a list of replies) after it: (the corrections sent, the run)."""
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(plan), *[json.dumps(item) for item in then]])
    return [sent[-1]["content"] for sent in gateway["sent"][1:]], run, stored


# --- RR5: one correction names everything computable from the plan -------------------------------------------------------

def _named_only_over_cap(plan):
    """What the first correction names and nothing more: valid keys, the two double-owned requirements (R-005, R-007)
    and the 155-hour block split in two."""
    for task in plan["tasks"]:
        task["coverage_key"] = "functional.build"
    plan["tasks"][1]["requirement_ids"] = ["R-002"]  # APP-2 no longer names R-005 (R-005 stays with DB-2)
    plan["tasks"][7]["requirement_ids"] = []  # APP-8 no longer names R-007 (R-007 stays with DB-2)
    plan["tasks"][7]["coverage_key"] = "delivery.handoff"
    big = next(block for block in plan["delivery_blocks"] if block["id"] == "DB-2")
    rest = deepcopy(big)
    big.update(task_ids=["APP-3", "APP-4"], story_points="18", hours="90")
    rest.update(id="DB-2B", title="Submission and usability", task_ids=["APP-5", "APP-7"], story_points="13",
                hours="65", dependencies=[],
                acceptance_criteria=[{"id": "AC-901", "statement": "Submission is accepted.", "verification": "Demo"}])
    plan["delivery_blocks"].insert(plan["delivery_blocks"].index(big) + 1, rest)
    plan["delivery_blocks"][0]["hours"] = "65"


def _named_only_unowned(plan):
    _fix_unowned_requirement(plan)


def _named_only_unknown(plan):
    _fix_unknown_keys(plan)


UNOWNED_LINES = [f"requirement R-00{n} must have exactly one functional owner; found []" for n in range(1, 10)]
OVER_CAP_LINES = [
    "requirement R-005 must have exactly one functional owner; found ['DB-1', 'DB-2']",
    "requirement R-007 must have exactly one functional owner; found ['DB-2', 'DB-4']",
    "block DB-2 has 155 hours, exceeding the 100-hour cap",
]

PROBLEMS = [
    # fixture, what the first correction must name, in order
    ("real_unknown_coverage_keys", "unknown_keys", []),
    ("real_unowned_requirement", "unknown_keys", UNOWNED_LINES),
    ("real_block_over_cap", "unknown_keys", OVER_CAP_LINES),
]


@pytest.mark.parametrize("name,keys,more", PROBLEMS, ids=[item[0] for item in PROBLEMS])
def test_the_first_correction_names_every_problem_of_the_real_plan_in_the_order_to_fix_them(gateway, engine, name, keys, more, monkeypatch):  # noqa: F811
    if name == "real_block_over_cap":  # the 155 hours are the model's rate of 5; the owner's rate would make 124
        monkeypatch.setattr(get_settings(), "planning_hours_per_story_point", None)
    plan = real_plan(name)
    expected = [KEYS_HEADER, *[tasks_line(plan, task) for task in plan["tasks"]], *more]
    generate_plan(gateway, engine, [json.dumps(plan), json.dumps(plan), json.dumps(plan)])  # three refusals
    correction = " ".join(gateway["sent"][1][-1]["content"].split())
    positions = [correction.index(" ".join(line.split())) for line in expected]
    assert positions == sorted(positions), "named out of order"
    assert correction.count("which is not in the catalog") == len(plan["tasks"])  # no task missing, none twice
    assert all(key in correction for key in load_catalog().keys)  # the valid keys survive the 4,000-character cap
    assert correction.index(KEYS_HEADER) < correction.index("task ")  # valid keys first


def test_the_engines_own_reason_comes_after_what_the_plan_itself_names(gateway, engine, owner_rate_off):  # noqa: F811
    generate_plan(gateway, engine, [json.dumps(real_plan("real_block_over_cap"))] * 3)
    correction = " ".join(gateway["sent"][1][-1]["content"].split())
    assert correction.index("block DB-2 has 155 hours") < correction.index("provide an explicit coherent decomposition")


@pytest.mark.parametrize("name,named_only", [
    ("real_unknown_coverage_keys", _named_only_unknown),
    ("real_unowned_requirement", _named_only_unowned),
], ids=["unknown keys", "unowned requirements"])
def test_a_second_reply_that_fixes_only_what_was_named_completes(gateway, engine, name, named_only):  # noqa: F811
    corrected = real_plan(name)
    named_only(corrected)
    corrections, run, stored = correction_for(gateway, engine, real_plan(name), [corrected])
    assert run.status == "completed", run.error_message
    assert len(corrections) == 1 and stored["tasks"]


def test_fixing_only_what_was_named_in_the_over_cap_plan_creates_a_new_fault_that_the_second_correction_names(gateway, engine):  # noqa: F811
    """Splitting the 155-hour block is what the correction asks for, and it separates tasks that share a requirement: the
    split itself makes R-003, R-004 and R-007 owned by two blocks. The second correction names them; the third reply fixes
    them and completes (two corrections are what make that recoverable)."""
    named_only = real_plan("real_block_over_cap")
    _named_only_over_cap(named_only)
    final = real_plan("real_block_over_cap")
    _fix_over_cap_block(final)
    corrections, run, _ = correction_for(gateway, engine, real_plan("real_block_over_cap"), [named_only, final])
    assert run.status == "completed", run.error_message
    assert len(corrections) == 2
    second = " ".join(corrections[1].split())
    for requirement in ("R-003", "R-004", "R-007"):
        assert f"requirement {requirement} must have exactly one functional owner; found ['DB-2', 'DB-2B']" in second
    assert "exceeding the 100-hour cap" not in second  # the cap is met; only the new fault is named


# --- RR7: the dry run requires what the chain requires next ----------------------------------------------------------

def tiny_plan() -> dict:
    plan = jira_plan()
    for task in plan["tasks"]:
        task["story_points"], task["hours_per_story_point"] = "0.001", "0.001"
    return repair_content("jira_plan", plan)


def test_a_plan_the_engine_prices_to_no_selectable_row_is_refused(engine):  # noqa: F811
    proposal, _ = seed(engine)
    with Session(engine) as session, pytest.raises(ValueError, match="prices no selectable row"):
        engine_check.dry_run(session, session.get(Proposal, proposal.id), validate_content("jira_plan", tiny_plan()))


def test_the_dry_run_uses_the_chains_own_selection_function(engine, monkeypatch):  # noqa: F811
    proposal, _ = seed(engine)
    seen = []

    def nothing(client, has_target, approved):
        seen.append((bool(client.get("menu")), has_target, approved))
        return None, None

    monkeypatch.setattr(offering_planning_chain, "select_offer_row", nothing)
    with Session(engine) as session, pytest.raises(ValueError, match="prices no selectable row"):
        engine_check.dry_run(session, session.get(Proposal, proposal.id), validate_content("jira_plan", jira_plan()))
    assert seen == [(True, False, False)]


def test_the_tiny_plan_is_corrected_inside_generation(gateway, engine):  # noqa: F811
    corrections, run, stored = correction_for(gateway, engine, tiny_plan(), [jira_plan()])
    assert run.status == "completed", run.error_message
    assert "the plan prices no selectable row: its tasks total" in corrections[0]
    assert "story_points x hours_per_story_point must add up" in corrections[0]


# --- RR8: messages about things the model did not write --------------------------------------------------------------

def derived(plan: dict) -> dict:
    plan.pop("delivery_blocks")
    return plan


def refusal(engine, plan, cap=100):  # noqa: F811
    proposal, _ = seed(engine)
    with Session(engine) as session:
        row = session.get(Proposal, proposal.id)
        row.max_block_hours = cap
        with pytest.raises(ValueError) as caught:
            engine_check.dry_run(session, row, validate_content("jira_plan", plan))
    return " ".join(str(caught.value).split())


def test_a_derived_block_over_the_cap_is_named_with_its_epic(engine):  # noqa: F811
    plan = derived(jira_plan())
    plan["tasks"][0].update(story_points="10", hours_per_story_point="7")  # JIRA-1 and JIRA-2 are in EPIC-A: 70 + 50 hours
    plan["tasks"][1].update(story_points="10", hours_per_story_point="5")
    message = refusal(engine, plan)
    assert "block BLOCK-001 (made from epic EPIC-A) has 120 hours, exceeding the 100-hour cap" in message
    assert re.search(r"BLOCK-001 \(made from epic EPIC-A\) has 120 hours, exceeding the 100-hour cap; provide", message)
    assert "BLOCK-001 has" not in message  # the engine's own text is annotated too


def test_a_role_tie_in_a_derived_block_names_the_epic(engine):  # noqa: F811
    plan = derived(jira_plan())
    for task in plan["tasks"][:2]:  # one senior and one engineer_qa task with 60 hours each
        task["story_points"], task["hours_per_story_point"] = "10", "6"
    assert "BLOCK-001 (made from epic EPIC-A) primary-role hours are tied at 60" in refusal(engine, plan)


def test_an_authored_block_is_not_given_an_epic(engine):  # noqa: F811
    plan = jira_plan()
    for task in plan["tasks"][:2]:
        task["story_points"], task["hours_per_story_point"] = "10", "6"
    plan = repair_content("jira_plan", plan)
    message = refusal(engine, plan)
    assert "block BLOCK-A has 120 hours" in message and "made from epic" not in message


@pytest.mark.parametrize("mutate,expected", [
    (lambda plan: plan["tasks"][2]["evidence_basis"].update(note="x" * 301),
     "task JIRA-3: evidence note: note must be at most 300 characters"),
    (lambda plan: plan["tasks"][1]["evidence_basis"].update(note="about 40 hours"),
     "task JIRA-2: evidence note: note must not carry money, percentages or hours"),
    (lambda plan: plan["delivery_blocks"][1].update(title="Costs $5,000"),
     "block BLOCK-B: title must not carry money, percentages or hours"),
    (lambda plan: plan["delivery_blocks"][2].update(title="x" * 121), "block BLOCK-C: title must be at most 120 characters"),
])
def test_a_note_or_title_rule_names_the_task_or_block_it_failed_on(engine, mutate, expected):  # noqa: F811
    plan = jira_plan()
    mutate(plan)
    assert expected in refusal(engine, plan)


def test_a_derived_block_title_that_is_an_epic_title_names_the_epic(engine):  # noqa: F811
    plan = derived(jira_plan())
    plan["epics"][1]["title"] = "x" * 121
    assert "block BLOCK-002 (made from epic EPIC-B): title must be at most 120 characters" in refusal(engine, plan)


def test_the_plans_own_field_name_is_used_where_the_engine_says_requirements(engine):  # noqa: F811
    plan = jira_plan()
    plan["functional_requirements"] = []
    for owner in [*plan["tasks"], *plan["epics"]]:
        owner["requirement_ids"] = []
    for task in plan["tasks"]:
        task["coverage_key"] = "delivery.discovery"
    plan = repair_content("jira_plan", plan)
    message = refusal(engine, plan)
    assert "functional_requirements: List should have at least 1 item" in message
    assert "requirements: List" not in message.replace("functional_requirements: List", "")


# --- RR9: rules the prompt states, each verified against the dry run ---------------------------------------------------

def test_the_prompt_states_the_requirement_epic_title_and_epic_hours_rules(gateway, engine):  # noqa: F811
    system = sent_system(gateway, engine, "jira_plan", jira_plan())
    for sentence in (
        "functional_requirements has at least one requirement",
        "without delivery_blocks, so are epic titles, which become the block titles",
        "an epic's tasks together follow the cap",
    ):
        assert sentence in system, sentence


# --- RR10: only a ValueError is a correction ---------------------------------------------------------------------------

def test_an_infrastructure_error_in_the_dry_run_is_not_a_correction(gateway, engine, monkeypatch):  # noqa: F811
    from app.services import hermes_client

    def boom(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr("app.services.engine_runs.pipeline.run_engines", boom)
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(jira_plan()), json.dumps(jira_plan())])
    assert len(gateway["sent"]) == 1  # nothing was sent back to the model
    assert run.status == "failed" and stored is None
    assert run.error_message.startswith("RuntimeError: database is locked")
    assert "HermesInvalidReply" not in run.error_message and "invalid JSON" not in run.error_message
    output = json.loads(run.output_json)
    assert output["failed_kind"] == "jira_plan" and output["failures"]["jira_plan"].startswith("RuntimeError")
    assert not issubclass(RuntimeError, hermes_client.HermesInvalidReply)


def test_a_value_error_from_the_dry_run_is_still_a_correction(gateway, engine):  # noqa: F811
    corrections, run, _ = correction_for(gateway, engine, real_plan("real_unowned_requirement"),
                                         [_fixed("real_unowned_requirement", _fix_unowned_requirement)])
    assert run.status == "completed" and len(corrections) == 1


def _fixed(name, fix):
    plan = real_plan(name)
    fix(plan)
    return plan


# --- RR11: free-text coverage keys still store by hand -----------------------------------------------------------------

def test_a_hand_edit_with_free_text_coverage_keys_stores_reviews_downloads_and_the_engine_reports_needs_review(db):  # noqa: F811
    session, proposal = db
    proposal.bidding_methodology = "story_points"
    proposal.max_block_hours = 100
    session.add(proposal)
    session.commit()
    plan = real_plan("real_unknown_coverage_keys")
    assert any(task["coverage_key"] not in load_catalog().keys for task in plan["tasks"])
    version = persist_jira_version(proposal, plan, status="draft")  # stored as written: no engine check on this route
    assert version.content["tasks"][0]["coverage_key"] == plan["tasks"][0]["coverage_key"]

    reviewed = planning_service.review_document(session, proposal.id, version.document_id)
    assert reviewed.status == "reviewed"
    register = planning_service._derive_register(session, reviewed)
    download = planning_service.download(session, proposal.id, register.document_id, "csv")
    assert plan["tasks"][0]["id"] in download.content and plan["tasks"][0]["coverage_key"] in download.content

    run = planning_service.create_run_from_jira(session, proposal.id, reviewed.document_id, reviewed.id)
    assert run.status == "needs_review"
    assert "is not in the catalog" in (run.reason or "")
