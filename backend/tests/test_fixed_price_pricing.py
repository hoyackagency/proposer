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
