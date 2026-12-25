"""The owner's hours-per-story-point rate (wave 4): generation states it and overwrites the model's, for story-point
proposals only; the model sizes relative effort through story points."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from sqlmodel import Session

from app.core.config import Settings, get_settings
from app.services.planning_documents.generate import _cap_in_story_points, _jira_rules
from app.services.planning_documents.repair import repair_content
from test_planning_document_generation import engine  # noqa: F401
from test_planning_engine_dry_run import generate_plan, real_plan, sent_system
from test_offering_planning_chain import (  # noqa: F401
    chain, engine_runs, gateway_replies, seed as seed_chain, target_date)
from tests.test_ledger_attribution import gateway  # noqa: F401
from tests.test_story_point_engine import jira_plan


def at_rate_one(plan: dict) -> dict:
    for task in plan["tasks"]:
        task["hours_per_story_point"] = "1"
    return plan


def stored_rates(stored: dict) -> list[str]:
    return [task["hours_per_story_point"] for task in stored["tasks"]]


# --- the setting ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [(None, Decimal(4)), ("", None), ("  ", None), ("0", None), ("0.0", None),
                                          ("5", Decimal(5)), ("4.5", Decimal("4.5"))])
def test_the_setting_defaults_to_four_and_empty_or_zero_turns_it_off(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("PLANNING_HOURS_PER_STORY_POINT", raising=False)
    else:
        monkeypatch.setenv("PLANNING_HOURS_PER_STORY_POINT", raw)
    assert Settings(_env_file=None).planning_hours_per_story_point == expected


# --- generation: the model's rate is overwritten, totals follow, in one send ---------------------------------------------

def test_a_reply_with_rate_one_on_every_task_is_stored_at_four_with_totals_rederived_in_one_send(gateway, engine):  # noqa: F811
    plan = at_rate_one(jira_plan())
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(plan)])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    assert stored_rates(stored) == ["4"] * len(stored["tasks"])
    points = {task["id"]: Decimal(task["story_points"]) for task in stored["tasks"]}
    for block in stored["delivery_blocks"]:
        assert Decimal(block["hours"]) == 4 * sum(points[task_id] for task_id in block["task_ids"])


def test_a_reply_with_mixed_rates_is_stored_at_four_the_same_way(gateway, engine):  # noqa: F811
    plan = jira_plan()  # rates 4, 4, 6 and 8
    assert len({task["hours_per_story_point"] for task in plan["tasks"]}) > 1
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(plan)])
    assert run.status == "completed", run.error_message
    assert len(gateway["sent"]) == 1
    assert stored_rates(stored) == ["4"] * len(stored["tasks"])
    assert [block["hours"] for block in stored["delivery_blocks"]] == ["60", "40", "20"]  # 15, 10 and 5 points x 4


def test_with_the_rule_off_the_models_rate_and_todays_prompt_are_kept(gateway, engine, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "planning_hours_per_story_point", None)
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(at_rate_one(jira_plan()))])
    assert run.status == "completed", run.error_message
    assert stored_rates(stored) == ["1"] * len(stored["tasks"])
    system = gateway["sent"][0][0]["content"]
    assert "story_points and hours_per_story_point are always numbers, never not_provided (estimate them" in system
    assert "owner's delivery rate" not in system and "story points at" not in system


def test_a_bottom_up_proposal_keeps_the_models_rate(gateway, engine):  # noqa: F811
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(at_rate_one(jira_plan()))],
                                   methodology="bottom_up", check=False)
    assert run.status == "completed", run.error_message
    assert stored_rates(stored) == ["1"] * len(stored["tasks"])
    system = gateway["sent"][0][0]["content"]
    assert "owner's delivery rate" not in system and "story_points and hours_per_story_point are always" in system


def test_the_manual_route_overwrites_the_rate_too(gateway, engine):  # noqa: F811
    run, stored, _ = generate_plan(gateway, engine, [json.dumps(at_rate_one(jira_plan()))], check=False)
    assert run.status == "completed", run.error_message
    assert stored_rates(stored) == ["4"] * len(stored["tasks"])


# --- the prompt -------------------------------------------------------------------------------------------------------

def test_the_sent_prompt_for_a_story_point_proposal_carries_the_rate_and_the_cap_in_story_points(gateway, engine):  # noqa: F811
    system = sent_system(gateway, engine, "jira_plan", jira_plan())
    assert "Every task's hours_per_story_point is exactly 4: it is the owner's delivery rate, not an estimate to make" in system
    assert "Express effort only through story_points" in system and "state no other rate in the methodology text" in system
    assert "story_points are always numbers, never not_provided" in system
    assert "estimate hours_per_story_point" not in system and "story_points and hours_per_story_point are always" not in system
    assert "may exceed 100 hours, which is 25 story points at 4 hours per point." in system


def test_the_prompt_states_the_configured_value_not_a_constant(gateway, engine, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "planning_hours_per_story_point", Decimal("5.0"))
    system = sent_system(gateway, engine, "jira_plan", jira_plan())
    assert "exactly 5:" in system and "100 hours, which is 20 story points at 5 hours per point" in system


def test_an_inexact_cap_in_story_points_is_rounded_down(gateway, engine, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "planning_hours_per_story_point", Decimal(3))
    system = sent_system(gateway, engine, "jira_plan", jira_plan())
    assert "may exceed 100 hours, which is at most 33 story points at 3 hours per point. A block's hours" in system
    assert "exactly 3:" in system and _cap_in_story_points(100, None) == "" and _cap_in_story_points(100, Decimal(120)) == ""
    assert _cap_in_story_points(100, Decimal(3)) == ", which is at most 33 story points at 3 hours per point"
    assert _cap_in_story_points(100, Decimal(8)) == ", which is 12.5 story points at 8 hours per point"


def test_the_rules_say_nothing_of_the_rate_without_the_engine_rules():
    assert "owner's delivery rate" not in _jira_rules(100, False, Decimal(4))


# --- repair is total ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "text", 3, [], {}, {"tasks": "none"}, {"tasks": ["not a task", None]}])
def test_repair_with_the_rate_never_raises_and_leaves_a_reply_without_a_task_list_alone(value):
    fixed = repair_content("jira_plan", value, hours_per_story_point=Decimal(4))
    assert fixed == value or fixed == {"tasks": ["not a task", None]}


def test_repair_sets_the_rate_before_totals_and_only_when_given():
    plan = at_rate_one(jira_plan())
    assert {t["hours_per_story_point"] for t in repair_content("jira_plan", plan, hours_per_story_point=Decimal("4.0"))["tasks"]} == {"4"}
    assert {t["hours_per_story_point"] for t in repair_content("jira_plan", plan)["tasks"]} == {"1"}
    assert {t["hours_per_story_point"] for t in plan["tasks"]} == {"1"}  # the input is not mutated


# --- a hand edit may set any rate --------------------------------------------------------------------------------------

def test_a_stored_plan_edited_by_hand_keeps_its_rate(gateway, engine):  # noqa: F811
    from sqlmodel import select

    from app.models import PlanningDocument
    from app.services.planning_documents.service import edit_document
    run, stored, proposal = generate_plan(gateway, engine, [json.dumps(jira_plan())])
    assert stored_rates(stored) == ["4"] * len(stored["tasks"])
    with Session(engine) as session:
        document = session.exec(select(PlanningDocument).where(
            PlanningDocument.proposal_id == proposal.id, PlanningDocument.kind == "jira_plan")).one()
        version = edit_document(session, proposal.id, document.id, repair_content("jira_plan", at_rate_one(stored)),
                                channel="owner")
        assert stored_rates(version.content) == ["1"] * len(stored["tasks"])


# --- the chain prices at the configured rate ----------------------------------------------------------------------------

def test_a_plan_written_at_one_hour_per_point_prices_at_the_configured_rate_through_the_chain(engine, gateway, target_date):  # noqa: F811
    proposal = seed_chain(engine)
    gateway_replies(gateway, jira=[at_rate_one(jira_plan())])
    result = chain(engine, proposal)
    assert result.status == "priced", result
    assert gateway["kinds"].count("jira_plan") == 1
    [run] = engine_runs(engine, proposal.id)
    with Session(engine) as session:
        from app.models import PlanningDocument, PlanningDocumentVersion
        from sqlmodel import select
        stored = session.exec(select(PlanningDocumentVersion).join(
            PlanningDocument, PlanningDocument.id == PlanningDocumentVersion.document_id).where(
            PlanningDocument.proposal_id == proposal.id, PlanningDocument.kind == "jira_plan")).one().content
    assert stored_rates(stored) == ["4"] * len(stored["tasks"])
    lines = [line for package in run.inputs["packages"] for line in package["lines"]]
    points = {task["id"]: Decimal(task["story_points"]) for task in stored["tasks"]}
    assert lines and all(Decimal(str(line["hours_per_unit"])) == 4 for line in lines)
    assert sum(Decimal(str(line["quantity"])) * Decimal(str(line["hours_per_unit"])) for line in lines) == 4 * sum(points.values())


# --- review items on the rate (2026-11-12) ---------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["-4", "-0.5", "101", "1e30", "four", "NaN"])
def test_a_rate_that_cannot_be_a_delivery_rate_stops_the_settings_from_loading(monkeypatch, raw):
    from pydantic import ValidationError

    monkeypatch.setenv("PLANNING_HOURS_PER_STORY_POINT", raw)
    with pytest.raises(ValidationError, match="planning_hours_per_story_point"):
        Settings(_env_file=None)


@pytest.mark.parametrize("cap,rate,tail", [
    (100, "4", ", which is 25 story points at 4 hours per point"),
    (100, "8", ", which is 12.5 story points at 8 hours per point"),
    (100, "2.5", ", which is 40 story points at 2.5 hours per point"),
    (100, "6", ", which is at most 16 story points at 6 hours per point"),
    (100, "7", ", which is at most 14 story points at 7 hours per point"),
    (80, "9", ", which is at most 8 story points at 9 hours per point"),
    (40, "6", ", which is at most 6 story points at 6 hours per point"),
    (100, "120", ""),
])
def test_the_cap_is_stated_in_story_points_exact_or_rounded_down(cap, rate, tail):
    assert _cap_in_story_points(cap, Decimal(rate)) == tail


def test_an_over_cap_correction_shows_the_arithmetic_at_the_owners_rate(gateway, engine):  # noqa: F811
    """The model wrote 30 points at 1 hour; the rate is the owner's 4, so the correction must say where 120 came from."""
    plan = at_rate_one(real_plan("real_unknown_coverage_keys"))
    for task in plan["tasks"]:
        task["coverage_key"] = "functional.build"
    plan["tasks"][0]["story_points"] = "30"
    fixed = json.loads(json.dumps(plan))
    fixed["tasks"][0]["story_points"] = "5"
    run, _, _ = generate_plan(gateway, engine, [json.dumps(plan), json.dumps(fixed)])
    assert run.status == "completed", run.error_message
    correction = gateway["sent"][1][-1]["content"]
    task_id = plan["tasks"][0]["id"]
    assert f"task {task_id} has 120 hours, exceeding the 100-hour cap (30 story points x 4 hours per point)" in correction


def test_the_prompt_forbids_another_rate_in_evidence_notes_too(gateway, engine):  # noqa: F811
    system = sent_system(gateway, engine, "jira_plan", jira_plan())
    assert "state no other rate in the methodology text or in any evidence note" in system
