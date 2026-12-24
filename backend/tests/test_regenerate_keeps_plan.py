"""Regenerate Pricing keeps the plan of the draft (17-23 Q4): the same milestones, words, hours and weeks, priced again.

Every model step that would write another plan is a stub, so a plan it wrote shows at once: `other` counts its calls."""
import json
from datetime import date

import pytest

from app.models import Client
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalDraftUpdate, ProposalSectionRegenerateRequest
from app.services import proposal_writer_service as pws
from tests.test_fixed_price_pricing import reply_json
from tests.test_plan_pace import plan as another_plan
from tests.test_prices_hidden_writer import METHODS, assert_hidden, workspace, write, writer  # noqa: F401

FIRST, LAST = "Server Migration and Backup", "Handover"


def reply(rate=175, hours=(12, 8), ends=(1, 2), **over) -> str:
    """The walk's plan: 20 hours over 2 weeks, 10 hours a week, for $3,500."""
    work = [dict(milestone=name, scope=f"{name} for one site.", hours=h, estimate=h * rate, notes="One site.",
                 tasks=[dict(task="Do it", hours=h, notes="Checked twice.")], start_week=ends[i - 1] if i else 0, end_week=ends[i])
            for i, (name, h) in enumerate(zip((FIRST, LAST), hours))]
    total = sum(hours)
    return reply_json(work, **{"billing_rate": rate, "recommended_weekly_hours": 15, "weekly_burn": 15 * rate, "timeline_weeks": ends[-1],
                               "total_hours": total, "total_budget": total * rate, "monthly_fee": total * rate / 2, "term_months": 2, **over})


@pytest.fixture
def desk(writer, workspace, monkeypatch):  # noqa: F811
    session, proposal, _, replies = writer
    workspace(175)
    replies.append(reply())
    calls = []

    def other(*args, **kwargs):
        calls.append(args)
        return another_plan((7, 7, 7), (1, 2, 3), 100)

    monkeypatch.setattr(pws, "_run_pricing_modeler", other)
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda *a, **k: pytest.fail("the reply of this test needs no correction"))
    return session, proposal, replies, calls


# A monthly fee buys 20 hours over two months, 2.31 a week, so its plan runs nine weeks.
ENDS = {"t_and_m": (1, 2), "fixed_price": (1, 2), "subscription": (4, 9)}


def again(session, proposal, instruction=None) -> tuple[ProposalDraft, dict]:
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing", instruction=instruction))
    return ProposalDraft.model_validate_json(run.output_json), json.loads(run.input_json)


def work(model: PricingCostModel) -> tuple:
    return (model.timeline_weeks, model.total_hours, model.recommended_weekly_hours, model.deferred_items,
            [m.model_dump(exclude={"estimate"}) for m in model.milestones])


def edit_input(session, proposal, **fields) -> None:
    run = pws._latest_writer_run(session, proposal.id)
    run.input_json = json.dumps({**json.loads(run.input_json), **fields})
    session.add(run)
    session.commit()


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("level", ["workspace", "client", "proposal"])
def test_only_the_rate_changes(desk, workspace, method, level):  # noqa: F811
    session, proposal, replies, calls = desk
    replies.append(reply(ends=ENDS[method]))
    before = write(session, proposal, pricing_method=method)
    if level == "workspace":
        workspace(130)
    elif level == "client":
        session.get(Client, proposal.client_id).billing_rate = 130
    else:
        proposal.billing_rate_override = 130
    session.commit()
    after, told = again(session, proposal)
    model = after.pricing_model
    assert calls == [] and told["new_plan_because"] is None
    assert work(model) == work(before.pricing_model)
    # by hand: 12 x 130 = 1,560, 8 x 130 = 1,040, together 2,600; over two months 1,300 each; over two weeks 1,300 each
    assert (model.billing_rate, [m.estimate for m in model.milestones], model.total_budget) == (130, [1560, 1040], 2600)
    assert "$2,600" in after.pricing and "$3,500" not in after.pricing and "175" not in after.pricing
    if method == "subscription":
        assert model.monthly_fee == 1300 and model.payment_terms.monthly_amount == 1300 and "$1,300/month for 2 months" in after.pricing
    if method == "t_and_m":
        assert "10 hrs/week ($1,300/week)" in after.pricing and "| Estimated timeline | 2 weeks |" in after.pricing
    same = {"pricing", "pricing_model"}
    assert after.model_dump(exclude=same) == before.model_dump(exclude=same)


@pytest.mark.parametrize("method", METHODS)
def test_prices_hidden_and_shown_again_are_the_same_plan_and_totals(desk, workspace, method):  # noqa: F811
    session, proposal, replies, calls = desk
    replies.append(reply(ends=ENDS[method], budget_gap_reason="The move cannot be cut.", deferred_items=["A second site, about $900."]))
    before = write(session, proposal, pricing_method=method, target_budget=3000)
    assert "$500 (17%) above your stated budget of $3,000. The move cannot be cut." in before.pricing
    workspace(0)
    hidden, _ = again(session, proposal)
    assert_hidden(hidden, 20)
    hidden, _ = again(session, proposal)  # twice, so the last priced draft is not the one before
    assert "$" not in hidden.model_dump_json()
    workspace(175)
    after, told = again(session, proposal)
    assert calls == [] and told["new_plan_because"] is None
    assert after.pricing_model == before.pricing_model and after.pricing == before.pricing


@pytest.mark.parametrize("method", METHODS)
def test_a_draft_written_without_prices_keeps_its_hours_when_they_show(desk, workspace, method):  # noqa: F811
    session, proposal, replies, calls = desk
    replies.append(reply(ends=ENDS[method]))
    workspace(0)
    before = write(session, proposal, pricing_method=method)
    assert_hidden(before, 20)
    workspace(130)
    after, told = again(session, proposal)
    assert calls == [] and told["new_plan_because"] is None and work(after.pricing_model) == work(before.pricing_model)
    assert after.pricing_model.total_budget == 2600 and not after.pricing_model.prices_hidden
    assert after.pricing_model.monthly_fee == (1300 if method == "subscription" else None)


def test_words_that_name_the_old_price_do_not_stay(desk, workspace):  # noqa: F811
    session, proposal, replies, calls = desk
    data = json.loads(reply())
    data["milestones"][0]["notes"] = "One site. Billed at $175 an hour."
    replies.append(json.dumps(data))
    write(session, proposal)
    workspace(130)
    after, _ = again(session, proposal)
    assert calls == [] and after.pricing_model.milestones[0].notes == "One site."


def test_parts_of_an_hour_add_up(desk, workspace):  # noqa: F811
    session, proposal, replies, _ = desk
    replies.append(reply(hours=(6.67, 13.35)))
    write(session, proposal)
    workspace(97.5)
    model = again(session, proposal)[0].pricing_model
    # by hand: 6.67 x 97.50 = 650.325, 13.35 x 97.50 = 1,301.625
    assert [m.estimate for m in model.milestones] == [pytest.approx(650.325, abs=.0051), pytest.approx(1301.625, abs=.0051)]
    assert model.total_budget == round(sum(m.estimate for m in model.milestones), 2) and model.total_hours == 20.02


def test_the_owners_words_still_name_the_rate(desk, workspace):  # noqa: F811
    session, proposal, replies, calls = desk
    replies.append(reply(90))
    write(session, proposal, adversarial_constraints="Charge this client $90 an hour.")
    for rate in (200, 0, 200):
        workspace(rate)
        after, _ = again(session, proposal)
        assert after.pricing_model.total_budget == (1800 if rate else 0)
        pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives=f"Edited at {rate}."))
    assert calls == []


def test_what_was_asked_with_the_write_holds_after_an_edit(desk, workspace):  # noqa: F811
    session, proposal, _, calls = desk
    before = write(session, proposal, pricing_method="fixed_price", payment_terms={"type": "net", "advance_percent": 40, "net_days": 10})
    for rate in (0, 175, 0, 175):
        pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives=f"Edited before {rate}."))
        workspace(rate)
        after, _ = again(session, proposal)
    assert calls == [] and after.pricing_model == before.pricing_model and after.pricing == before.pricing


def test_a_rate_named_in_an_instruction_holds_too(desk, workspace, monkeypatch):  # noqa: F811
    session, proposal, _, _ = desk
    write(session, proposal)
    monkeypatch.setattr(pws, "_run_pricing_modeler", lambda *a, **k: another_plan((7, 7, 7), (1, 2, 3), 90))
    first, _ = again(session, proposal, "Use $90 an hour.")
    second, told = again(session, proposal)
    assert first.pricing_model.total_budget == second.pricing_model.total_budget == 1890 and told["new_plan_because"] is None


def test_terms_follow_the_proposal(desk):
    session, proposal, _, calls = desk
    before = write(session, proposal)
    proposal.payment_terms_json = json.dumps({"type": "net", "advance_percent": 40, "net_days": 10})
    session.commit()
    after, _ = again(session, proposal)
    assert calls == [] and work(after.pricing_model) == work(before.pricing_model)
    assert after.pricing_model.payment_terms.type == "net" and after.pricing_model.payment_terms.advance_percent == 40
    assert after.pricing_model.total_budget == 3500


@pytest.mark.parametrize("ends,months,fee", [((1, 2), 1, 3500), ((3, 9), 3, 1166.67), ((13, 26), 6, 583.33)])
def test_the_way_of_charging_follows_the_proposal(desk, ends, months, fee):
    session, proposal, replies, calls = desk
    replies.append(reply(ends=ends))
    before = write(session, proposal)
    for method in ("fixed_price", "subscription", "t_and_m"):
        proposal.pricing_method = method
        session.commit()
        after, told = again(session, proposal)
        model = after.pricing_model
        assert calls == [] and told["new_plan_because"] is None and work(model) == work(before.pricing_model)
        assert (model.pricing_method, model.total_budget) == (method, 3500)
        assert (model.monthly_fee, model.term_months) == ((fee, months) if method == "subscription" else (None, None))
        assert ("| Fixed price | $3,500 |" in after.pricing) == (method == "fixed_price")
    assert after.pricing == before.pricing


def test_a_term_that_was_agreed_makes_the_months(desk):
    session, proposal, _, calls = desk
    write(session, proposal, engagement_term={"initial_months": 5, "then": "month_to_month"})
    proposal.pricing_method = "subscription"
    session.commit()
    model = again(session, proposal)[0].pricing_model
    assert calls == [] and (model.monthly_fee, model.term_months) == (700, 5)


def test_a_budget_that_still_fits_keeps_the_plan(desk, workspace):  # noqa: F811
    session, proposal, _, calls = desk
    before = write(session, proposal, target_budget=4000)
    workspace(200)  # 20 x 200 = 4,000
    after, told = again(session, proposal)
    assert calls == [] and told["new_plan_because"] is None and work(after.pricing_model) == work(before.pricing_model)
    assert after.pricing_model.total_budget == 4000 and "above your stated budget" not in after.pricing


@pytest.mark.parametrize("asked", [dict(target_budget=4000), dict(target_monthly_budget=4000)])
def test_a_budget_that_no_longer_fits_makes_a_new_plan_and_says_so(desk, workspace, asked):  # noqa: F811
    session, proposal, _, calls = desk
    write(session, proposal, **asked)
    workspace(201)  # 4,020
    after, told = again(session, proposal)
    assert len(calls) == 1 and told["new_plan_because"] == "over_budget"
    assert [m.milestone for m in after.pricing_model.milestones] == ["M0", "M1", "M2"] and after.pricing_model.total_budget == 21 * 201


def test_a_price_that_was_above_the_budget_already_keeps_the_plan(desk, workspace):  # noqa: F811
    session, proposal, replies, calls = desk
    replies.append(reply(budget_gap_reason="The move cannot be cut."))
    before = write(session, proposal, target_budget=3000)
    workspace(180)  # 3,600: 600 above, 20%
    after, _ = again(session, proposal)
    assert calls == [] and work(after.pricing_model) == work(before.pricing_model)
    said = "This price is $600 (20%) above your stated budget of $3,000. The move cannot be cut."
    assert said in after.pricing and said in after.executive_summary


@pytest.mark.parametrize("changed,why", [(dict(target_budget=9000), "budget_changed"), (dict(target_monthly_budget=9000), "budget_changed"),
                                         (dict(weekly_hours=8), "pace_changed")])
def test_a_budget_or_a_pace_that_was_changed_since_makes_a_new_plan(desk, changed, why):
    session, proposal, _, calls = desk
    write(session, proposal, target_budget=4000, weekly_hours=15)
    assert again(session, proposal)[1]["new_plan_because"] is None
    edit_input(session, proposal, **changed)
    assert again(session, proposal)[1]["new_plan_because"] == why and len(calls) == 1
    assert again(session, proposal)[1]["new_plan_because"] in (None, "over_budget")


def test_an_instruction_makes_a_new_plan(desk):
    session, proposal, _, calls = desk
    write(session, proposal)
    after, told = again(session, proposal, "Split the move into three steps.")
    assert len(calls) == 1 and told["new_plan_because"] == "instruction" and len(after.pricing_model.milestones) == 3
    assert again(session, proposal)[1]["new_plan_because"] is None and len(calls) == 1  # the new plan is the draft's now


@pytest.mark.parametrize("lost", ["no model", "no milestones", "no hours", "an engine offer's price"])
def test_a_draft_without_a_plan_of_hours_gets_a_new_one(desk, lost):
    session, proposal, _, calls = desk
    write(session, proposal)
    run = pws._latest_writer_run(session, proposal.id)
    data = json.loads(run.output_json)
    if lost == "no model":
        data["pricing_model"] = None
    elif lost == "no milestones":
        data["pricing_model"]["milestones"] = []
    elif lost == "no hours":
        data["pricing_model"]["milestones"] = [m | {"hours": 0, "tasks": []} for m in data["pricing_model"]["milestones"]]
    else:
        data["engine_run_id"] = "11111111-1111-1111-1111-111111111111"
    run.output_json = json.dumps(data)
    session.add(run)
    session.commit()
    after, told = again(session, proposal)
    assert len(calls) == 1 and told["new_plan_because"] == "no_plan" and after.pricing_model.total_budget == 21 * 175


def test_a_draft_older_than_the_stored_budget_keeps_its_plan(desk):
    session, proposal, _, calls = desk
    write(session, proposal, target_budget=4000)
    run = pws._latest_writer_run(session, proposal.id)
    data = json.loads(run.output_json)
    for key in ("pricing_method", "client_budget"):
        del data["pricing_model"][key]
    run.output_json = json.dumps(data)
    session.add(run)
    session.commit()
    after, told = again(session, proposal)
    assert calls == [] and told["new_plan_because"] is None and after.pricing_model.client_budget == 4000


def test_a_marketplace_proposal_keeps_its_plan_and_its_weekly_limit(desk, workspace):  # noqa: F811
    session, proposal, _, calls = desk
    proposal.upwork_safe = True
    session.commit()
    before = write(session, proposal)
    workspace(130)
    after, _ = again(session, proposal)
    assert calls == [] and work(after.pricing_model) == work(before.pricing_model)
    assert after.pricing_model.payment_terms == before.pricing_model.payment_terms
    assert after.pricing_model.payment_terms.type == "upwork_hourly" and after.pricing_model.payment_terms.weekly_hours_limit == 15


def test_pricing_changed_by_hand_is_replaced(desk):
    session, proposal, _, calls = desk
    before = write(session, proposal)
    pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(pricing="My own words.", overview_objectives="My overview."))
    after, _ = again(session, proposal)
    assert calls == [] and after.pricing == before.pricing and after.overview_objectives == "My overview."


def on(monkeypatch, day: date) -> None:
    monkeypatch.setattr(pws, "date", type("Day", (date,), {"today": classmethod(lambda cls: day)}))


def test_the_calendar_is_worked_out_again(desk, monkeypatch):
    session, proposal, _, calls = desk
    on(monkeypatch, date(2027, 1, 4))
    before = write(session, proposal, target_date="2027-03-31")
    assert before.pricing_model.start_date_assumed
    on(monkeypatch, date(2027, 2, 1))
    after, _ = again(session, proposal)
    assert calls == [] and work(after.pricing_model) == work(before.pricing_model)
    assert after.pricing_model.start_date == pws.assumed_start(date(2027, 2, 1)) > before.pricing_model.start_date
    assert (after.pricing_model.total_budget, after.pricing_model.start_date_assumed) == (3500, True)


def test_a_start_the_owner_gave_stays_when_it_has_passed(desk, monkeypatch):
    session, proposal, _, calls = desk
    on(monkeypatch, date(2027, 1, 4))
    before = write(session, proposal, start_date="2027-01-11", target_date="2027-03-31")
    on(monkeypatch, date(2027, 2, 1))
    after, _ = again(session, proposal)
    assert calls == [] and after.pricing_model == before.pricing_model and after.pricing == before.pricing
