"""A fixed-price write always asks for a price, and its totals come from the milestone hours; no live model calls."""
import json

import pytest

import app.services.proposal_writer_service as pws
from app.models import Client
from app.schemas.proposal_writer import PricingCostModel, ProposalWriterRequest
from app.services import llm_tasks


def milestones(*hours, tasks=None):
    return [dict(milestone=f"M{i}", scope=f"Scope {i}", hours=h, estimate=0, tasks=(tasks or [])) for i, h in enumerate(hours, 1)]


def reply_json(ms, **over) -> str:
    base = dict(billing_rate=150, recommended_weekly_hours=20, weekly_burn=None, timeline_weeks=2,
                total_hours=0, total_budget=0, milestones=ms, deferred_items=[], constraint_rationale="Assumes one environment.",
                budget_gap_reason="", monthly_fee=None, term_months=None)
    return json.dumps({**base, **over})


def good_reply(rate=150):
    return reply_json(milestones(24, 16), billing_rate=rate, total_hours=40, total_budget=40 * rate, weekly_burn=20 * rate)


def checks(method="fixed_price", rate=150.0):
    return pws.PricingChecks(None, None, None, None, (), method, None, rate)


def run_validated(first, second, check, monkeypatch):
    corrections = []
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda *a, **k: corrections.append(a[-1]) or second)
    task = llm_tasks.TaskSpec("pricing", llm_tasks.Persona("R", "G", "B"), "Price it.", "JSON.")
    model, _text = pws._validated_pricing("proposal-pricing", task, {"pricing": first}, timeout=5, checks=check)
    return model, corrections


def test_zero_totals_with_real_milestone_hours_are_repaired_without_a_correction(monkeypatch):
    first = reply_json(milestones(24, 16), weekly_burn=None, total_hours=0, total_budget=0)
    model, corrections = run_validated(first, good_reply(), checks(), monkeypatch)
    assert corrections == []
    assert model.total_hours == 40 and model.total_budget == 6000.0
    assert [m.estimate for m in model.milestones] == [24 * 150, 16 * 150]
    assert model.billing_rate == 150 and model.weekly_burn == 20 * 150


def test_all_zero_reply_is_corrected_once_and_accepted_from_the_correction(monkeypatch):
    first = reply_json(milestones(0, 0), total_hours=0, total_budget=0)
    model, corrections = run_validated(first, good_reply(), checks(), monkeypatch)
    assert len(corrections) == 1 and "total_hours is 0, not above 0" in corrections[0]
    assert model.total_hours == 40 and model.total_budget == 6000.0


def test_the_approved_rate_beats_the_models_own_rate(monkeypatch):
    model, corrections = run_validated(good_reply(rate=125), good_reply(), checks(rate=150.0), monkeypatch)
    assert corrections == []
    assert model.billing_rate == 150
    assert [m.estimate for m in model.milestones] == [3600.0, 2400.0] and model.total_budget == 6000.0


def test_milestone_hours_come_from_the_task_sum_when_the_milestone_carries_none(monkeypatch):
    tasks = [dict(task="Build", hours=10.5, notes=""), dict(task="Test", hours=5.25, notes="")]
    first = reply_json(milestones(0, tasks=tasks), total_hours=0, total_budget=0, weekly_burn=None)
    model, corrections = run_validated(first, good_reply(), checks(), monkeypatch)
    assert corrections == []
    assert model.milestones[0].hours == 15.75 and model.total_hours == 15.75
    assert model.total_budget == round(15.75 * 150, 2) and model.milestones[0].estimate == round(15.75 * 150, 2)


def test_missing_estimate_and_null_totals_are_filled_from_the_hours(monkeypatch):
    data = json.loads(reply_json(milestones(24, 16), total_hours=None, total_budget=None, weekly_burn=None))
    for m in data["milestones"]:
        m.pop("estimate")
    data.pop("total_hours")
    model, corrections = run_validated(json.dumps(data), good_reply(), checks(), monkeypatch)
    assert corrections == []
    assert model.total_hours == 40 and model.total_budget == 6000.0


def test_without_an_override_the_models_own_rate_prices_the_repair(monkeypatch):
    model, corrections = run_validated(reply_json(milestones(10, 10), billing_rate=140), good_reply(), checks(rate=None), monkeypatch)
    assert corrections == [] and model.billing_rate == 140 and model.total_budget == 2800.0


def test_the_repair_is_fixed_price_only(monkeypatch):
    first = reply_json(milestones(24, 16), weekly_burn=None, total_hours=0, total_budget=0)
    _model, corrections = run_validated(first, good_reply(), checks(method="t_and_m", rate=None), monkeypatch)
    assert len(corrections) == 1 and "total_hours is 0, not above 0" in corrections[0]


def test_pricing_checks_carry_the_override_only_for_fixed_price():
    request = ProposalWriterRequest(pricing_method="fixed_price", billing_rate_override=150)
    assert pws._pricing_checks(request, None).billing_rate == 150
    assert pws._pricing_checks(request.model_copy(update={"pricing_method": "t_and_m"}), None).billing_rate is None
    assert pws._pricing_checks(ProposalWriterRequest(pricing_method="fixed_price"), None).billing_rate is None


# Prompt rules

RULES = (pws.FIXED_PRICE_SCOPE_RULE, pws.FIXED_PRICE_WRITER_RULE)


def priced_model():
    return PricingCostModel(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=2, total_hours=40,
                            total_budget=6000, milestones=milestones(24, 16))


def captured_tasks(db_session, monkeypatch, request):
    from tests.test_exhibits_writer import seed, FAKE_LLM, FIXED_SETTINGS, writer_draft

    prop = seed(db_session)
    client = db_session.get(Client, prop.client_id)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda *a: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda *a: None)
    tasks = {}

    def run(profile, specs, *, prior=None, **kw):
        for spec in specs:
            tasks[spec.name] = spec.description
        if specs[0].name == "writer":
            return {"writer": writer_draft().model_dump_json()}
        return {"estimate": "Facts.", "pricing": priced_model().model_dump_json()}

    monkeypatch.setattr(pws.llm_tasks, "run_sequence", run)
    return prop, client, tasks


@pytest.mark.parametrize("method", ["fixed_price", "t_and_m", "value_pricing"])
def test_the_writer_prompts_carry_the_fixed_price_rules_only_for_fixed_price(db_session, monkeypatch, method):
    request = ProposalWriterRequest(pricing_method=method)
    prop, client, tasks = captured_tasks(db_session, monkeypatch, request)
    pws._run_writer_tasks(prop, client, [], None, request, session=db_session)
    assert set(tasks) == {"estimate", "pricing", "writer"}
    if method == "fixed_price":
        assert pws.FIXED_PRICE_SCOPE_RULE in tasks["estimate"] and pws.FIXED_PRICE_SCOPE_RULE in tasks["pricing"]
        assert pws.FIXED_PRICE_WRITER_RULE in tasks["writer"]
        assert pws.FIXED_PRICE_WRITER_RULE not in tasks["estimate"] + tasks["pricing"]
        assert pws.FIXED_PRICE_SCOPE_RULE not in tasks["writer"]
    else:
        assert not any(rule in text for rule in RULES for text in tasks.values())


@pytest.mark.parametrize("method", ["fixed_price", "t_and_m"])
def test_the_pricing_regeneration_prompt_carries_the_scope_rule_only_for_fixed_price(db_session, monkeypatch, method):
    from tests.test_exhibits_writer import writer_draft

    request = ProposalWriterRequest(pricing_method=method)
    prop, client, tasks = captured_tasks(db_session, monkeypatch, request)
    pws._run_pricing_modeler(prop, client, [], None, writer_draft(), request, session=db_session)
    assert (pws.FIXED_PRICE_SCOPE_RULE in tasks["pricing"]) is (method == "fixed_price")
    assert pws.FIXED_PRICE_WRITER_RULE not in tasks["pricing"]


# The pricing_zero_scope terminal error

ZERO = reply_json(milestones(0, 0), total_hours=0, total_budget=0)
EMPTY = reply_json([], total_hours=None, total_budget=None, weekly_burn=None)


def test_both_pricing_replies_without_priced_work_raise_the_terminal_error(monkeypatch):
    with pytest.raises(pws.PricingZeroScopeError) as caught:
        run_validated(ZERO, ZERO, checks(), monkeypatch)
    message = str(caught.value)
    assert message.startswith("pricing_zero_scope: ") and "did not return a usable pricing model" in message
    assert isinstance(caught.value, pws.WriterOutputError) and caught.value.code == "pricing_zero_scope"


def test_nulls_and_empty_milestones_count_as_zero_scope(monkeypatch):
    with pytest.raises(pws.PricingZeroScopeError):
        run_validated(ZERO, EMPTY, checks(), monkeypatch)


def test_a_correction_that_is_not_json_stays_a_plain_writer_error(monkeypatch):
    with pytest.raises(pws.WriterOutputError) as caught:
        run_validated(ZERO, "I cannot price this.", checks(), monkeypatch)
    assert not isinstance(caught.value, pws.PricingZeroScopeError)
    assert str(caught.value).startswith("The pricing step did not return a usable pricing model")


def test_other_methods_never_raise_the_terminal_error(monkeypatch):
    with pytest.raises(pws.WriterOutputError) as caught:
        run_validated(ZERO, ZERO, checks(method="t_and_m", rate=None), monkeypatch)
    assert not isinstance(caught.value, pws.PricingZeroScopeError)
    assert str(caught.value).startswith("The pricing step did not return a usable pricing model after one correction: ")


def test_pricing_checks_exclude_a_planning_request_from_the_fixed_price_path():
    kind = sorted(pws.PLANNING_ENGAGEMENT_KINDS)[0]
    request = ProposalWriterRequest(pricing_method="fixed_price", billing_rate_override=150, engagement_kind=kind)
    assert pws._is_planning_request(request) and pws._pricing_checks(request, None).billing_rate is None


# The writer's echo of the pricing model

NULL_ECHO = dict(billing_rate=150.0, recommended_weekly_hours=15.0, weekly_burn=None, timeline_weeks=None, total_hours=None,
                 total_budget=None, milestones=[])


def writer_run(db_session, monkeypatch, method, writer_replies, *, force_llm=None):
    """Run _run_writer_tasks with the pricing step accepted; writer_replies are the draft JSONs, first then corrections."""
    from tests.test_exhibits_writer import writer_draft

    request = ProposalWriterRequest(pricing_method=method)
    prop, client, _tasks = captured_tasks(db_session, monkeypatch, request)
    replies, follow_ups = list(writer_replies), []

    def run(profile, specs, *, prior=None, **kw):
        if specs[0].name == "writer":
            return {"writer": replies.pop(0)}
        return {"estimate": "Facts.", "pricing": priced_model().model_dump_json()}

    def follow_up(profile, task, outputs, raw, message, timeout=None):
        follow_ups.append(message)
        return replies.pop(0)

    monkeypatch.setattr(pws.llm_tasks, "run_sequence", run)
    monkeypatch.setattr(pws.llm_tasks, "follow_up", follow_up)
    draft = pws._run_writer_tasks(prop, client, [], None, request, session=db_session)
    return draft, follow_ups


def draft_json(echo="keep"):
    from tests.test_exhibits_writer import writer_draft

    data = json.loads(writer_draft().model_dump_json())
    if echo is None:
        data.pop("pricing_model")
    elif echo != "keep":
        data["pricing_model"] = echo
    return json.dumps(data)


def test_a_null_echo_never_fails_the_draft_and_the_checked_model_wins(db_session, monkeypatch):
    draft, follow_ups = writer_run(db_session, monkeypatch, "t_and_m", [draft_json(NULL_ECHO)])
    assert follow_ups == []
    assert draft.pricing_model.total_hours == 40 and draft.pricing_model.total_budget == 6000


def test_a_declined_fixed_price_echo_is_corrected_once(db_session, monkeypatch):
    draft, follow_ups = writer_run(db_session, monkeypatch, "fixed_price", [draft_json(NULL_ECHO), draft_json()])
    assert follow_ups == [pws.WRITER_PRICE_CORRECTION]
    assert draft.pricing_model.total_hours == 40 and draft.pricing_model.total_budget == 6000


def test_a_writer_that_declines_twice_raises_the_terminal_error(db_session, monkeypatch):
    with pytest.raises(pws.PricingZeroScopeError) as caught:
        writer_run(db_session, monkeypatch, "fixed_price", [draft_json(NULL_ECHO), draft_json(NULL_ECHO)])
    assert str(caught.value).startswith("pricing_zero_scope: The writer step")


def test_a_correction_that_is_not_json_raises_the_terminal_error(db_session, monkeypatch):
    with pytest.raises(pws.PricingZeroScopeError):
        writer_run(db_session, monkeypatch, "fixed_price", [draft_json(NULL_ECHO), "I cannot price this."])


def test_a_missing_or_non_object_echo_is_not_a_refusal(db_session, monkeypatch):
    for echo in (None, "n/a"):
        draft, follow_ups = writer_run(db_session, monkeypatch, "fixed_price", [draft_json(echo)])
        assert follow_ups == [] and draft.pricing_model.total_budget == 6000


def test_an_echo_with_priced_milestones_is_accepted_without_a_follow_up(db_session, monkeypatch):
    draft, follow_ups = writer_run(db_session, monkeypatch, "fixed_price", [draft_json()])
    assert follow_ups == [] and draft.pricing_model.total_hours == 40


# Run level and API

def zero_scope_run(session, monkeypatch, force_llm):
    from tests.test_exhibits_writer import seed, FAKE_LLM, FIXED_SETTINGS

    request = ProposalWriterRequest(pricing_method="fixed_price", force_llm=force_llm)
    monkeypatch.setattr(pws, "_active_agent_settings", lambda *a: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda *a: None)
    monkeypatch.setattr(pws.llm_tasks, "run_sequence", lambda profile, specs, **kw: {"estimate": "Facts.", "pricing": ZERO})
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda *a, **k: ZERO)
    with pytest.raises(pws.PricingZeroScopeError):
        pws.run_proposal_writer(session, seed(session).id, request)
    from sqlmodel import select
    from app.models import AgentRun

    return session.exec(select(AgentRun)).all()


@pytest.mark.parametrize("force_llm", [True, False])
def test_a_refused_price_fails_the_run_and_saves_no_fallback_draft(db_session, monkeypatch, force_llm):
    rows = zero_scope_run(db_session, monkeypatch, force_llm)
    assert len(rows) == 1 and rows[0].status == "failed"
    assert rows[0].error_message.startswith("pricing_zero_scope:")
    assert "PricingZeroScopeError" not in rows[0].error_message


def test_the_sync_write_route_answers_502_with_the_code(db_session, monkeypatch):
    from fastapi.testclient import TestClient

    import app.api.routes.agents as agent_routes
    from app.core.db import get_session
    from app.main import app
    from tests.test_exhibits_writer import seed

    def refuse(*args, **kwargs):
        raise pws.PricingZeroScopeError("pricing_zero_scope: The pricing step did not return a usable pricing model after one correction.")

    monkeypatch.setattr(agent_routes, "run_proposal_writer", refuse)
    app.dependency_overrides[get_session] = lambda: db_session
    try:
        proposal_id = seed(db_session).id
        for path, body in (("write-from-input", {"input_text": "notes"}), ("write-proposal", {})):
            response = TestClient(app).post(f"/api/v1/proposals/{proposal_id}/agents/{path}", json=body)
            assert response.status_code == 502, (path, response.text)
            assert "Proposal writer failed: pricing_zero_scope:" in response.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_session, None)


def test_a_background_job_error_carries_the_code():
    from app.services import write_jobs

    assert write_jobs.describe_error(pws.PricingZeroScopeError("pricing_zero_scope: x")).startswith("Proposal writer failed: pricing_zero_scope:")


# Final-review fix wave

POSITIVE_TOTALS_NO_HOURS = reply_json(milestones(0, 0), total_hours=40, total_budget=6000, weekly_burn=3000)


def test_f1_milestones_without_hours_are_refused_even_with_positive_totals(monkeypatch):
    model, corrections = run_validated(POSITIVE_TOTALS_NO_HOURS, good_reply(), checks(), monkeypatch)
    assert len(corrections) == 1 and "no milestone or task carries hours above 0" in corrections[0]
    assert model.total_hours == 40 and model.total_budget == 6000.0


def test_f1_the_same_reply_twice_is_the_terminal_error(monkeypatch):
    with pytest.raises(pws.PricingZeroScopeError):
        run_validated(POSITIVE_TOTALS_NO_HOURS, POSITIVE_TOTALS_NO_HOURS, checks(), monkeypatch)


def test_f1_t_and_m_is_unchanged(monkeypatch):
    model, corrections = run_validated(POSITIVE_TOTALS_NO_HOURS, good_reply(), checks(method="t_and_m", rate=None), monkeypatch)
    assert "no milestone or task carries hours above 0" not in " ".join(corrections)


@pytest.mark.parametrize("echo,declined", [
    ({}, False),
    ({"total_hours": 40, "total_budget": 6000}, False),
    ({"total_hours": 0, "total_budget": 0, "milestones": [{"hours": 0}]}, True),
    ({"total_hours": None, "total_budget": None, "milestones": []}, True),
    ({"total_hours": 40, "total_budget": None}, True),
])
def test_f2_declined_means_missing_hours_and_a_blank_or_zero_total(echo, declined):
    assert pws._writer_declined_price({"pricing_model": echo}) is declined


def test_f2_an_abbreviated_echo_is_accepted_without_a_follow_up(db_session, monkeypatch):
    draft, follow_ups = writer_run(db_session, monkeypatch, "fixed_price", [draft_json({})])
    assert follow_ups == [] and draft.pricing_model.total_budget == 6000


def test_f3_the_writer_correction_runs_under_the_writer_caller(db_session, monkeypatch):
    from app.services import llm_ledger

    callers = []

    request = ProposalWriterRequest(pricing_method="fixed_price")
    prop, client, _t = captured_tasks(db_session, monkeypatch, request)
    replies = [draft_json(NULL_ECHO), draft_json()]
    monkeypatch.setattr(pws.llm_tasks, "run_sequence",
                        lambda profile, specs, **kw: {"writer": replies.pop(0)} if specs[0].name == "writer"
                        else {"estimate": "Facts.", "pricing": priced_model().model_dump_json()})
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda *a, **k: callers.append(llm_ledger.current().caller) or replies.pop(0))
    pws._run_writer_tasks(prop, client, [], None, request, session=db_session)
    assert callers == ["writer.draft"]


def test_f4_the_proposals_override_is_the_approved_rate(db_session):
    from tests.test_exhibits_writer import seed

    prop = seed(db_session)
    prop.billing_rate_override = 175
    request = ProposalWriterRequest(pricing_method="fixed_price")
    assert pws._pricing_checks(request, prop).billing_rate == 175
    assert pws._pricing_checks(request.model_copy(update={"billing_rate_override": 160}), prop).billing_rate == 160
    assert pws._pricing_checks(request.model_copy(update={"pricing_method": "t_and_m"}), prop).billing_rate is None
    prop.billing_rate_override = None
    assert pws._pricing_checks(request, prop).billing_rate is None


def test_f4_a_reply_priced_at_125_is_accepted_at_the_proposals_175(db_session, monkeypatch):
    from tests.test_exhibits_writer import seed

    prop = seed(db_session)
    prop.billing_rate_override = 175
    check = pws._pricing_checks(ProposalWriterRequest(pricing_method="fixed_price"), prop)
    model, corrections = run_validated(good_reply(rate=125), good_reply(), check, monkeypatch)
    assert corrections == [] and model.billing_rate == 175 and model.total_budget == 7000.0


def test_f5_prompt_wording():
    assert "that neither the client nor the selected campaign calls for." in pws.FIXED_PRICE_SCOPE_RULE
    assert "did not ask for" not in pws.FIXED_PRICE_SCOPE_RULE
    for rule in RULES:
        assert "in the discovery record that drafting, pricing or bidding is paused" in rule and "in the source that" not in rule
