"""Regenerate Pricing keeps the plan of the draft (17-23 Q4): the same milestones, words, hours and weeks, priced again.

Every model step that would write another plan is a stub, so a plan it wrote shows at once: `other` counts its calls."""
import json
from datetime import date

import pytest

from app.models import Client
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalDraftUpdate, ProposalSectionRegenerateRequest
from app.services import proposal_writer_service as pws, write_jobs
from app.services.engine_pricing import ConflictError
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


# What the review of the first version found (17-27): terms, way of charging, older plans, monthly words, freezes.

TERMS = {"type": "net", "advance_percent": 40, "net_days": 10}


def set_on(session, proposal, **fields) -> None:
    for key, value in fields.items():
        setattr(proposal, key, value)
    session.commit()


def own_terms(session, proposal, terms: dict | None) -> None:
    set_on(session, proposal, payment_terms_json=json.dumps(terms) if terms else None)


def asked_terms(draft: ProposalDraft) -> tuple:
    terms = draft.pricing_model.payment_terms
    return terms.type, terms.advance_percent, terms.net_days


def presses(session, proposal) -> list[ProposalDraft]:
    """The press after the write, the one after that, and one after an edit."""
    drafts = [again(session, proposal)[0], again(session, proposal)[0]]
    pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited."))
    return [*drafts, again(session, proposal)[0]]


@pytest.mark.parametrize("sent", [True, False])
def test_terms_changed_after_the_write_are_followed(desk, sent):
    session, proposal, _, calls = desk
    own_terms(session, proposal, None if sent else TERMS)
    before = write(session, proposal, **({"payment_terms": TERMS} if sent else {}))
    assert asked_terms(before) == ("net", 40, 10) and [asked_terms(d) for d in presses(session, proposal)] == [("net", 40, 10)] * 3
    own_terms(session, proposal, {"type": "net", "advance_percent": 10, "net_days": 45})
    assert [asked_terms(d) for d in presses(session, proposal)] == [("net", 10, 45)] * 3
    assert calls == []


@pytest.mark.parametrize("sent", [True, False])
def test_terms_taken_off_after_the_write_are_the_usual_ones_again(desk, sent):
    session, proposal, _, calls = desk
    usual = asked_terms(write(session, proposal))
    own_terms(session, proposal, None if sent else TERMS)
    desk[2].append(reply())
    assert asked_terms(write(session, proposal, **({"payment_terms": TERMS} if sent else {}))) == ("net", 40, 10) != usual
    own_terms(session, proposal, None)
    assert [asked_terms(d) for d in presses(session, proposal)] == [usual] * 3 and calls == []


@pytest.mark.parametrize("terms", [None, TERMS])
def test_a_marketplace_setting_switched_off_or_on_after_the_write_is_followed(desk, terms):
    session, proposal, replies, calls = desk
    own_terms(session, proposal, terms)
    ordinary = write(session, proposal).pricing_model.payment_terms
    set_on(session, proposal, upwork_safe=True)
    replies.append(reply())
    market = write(session, proposal).pricing_model.payment_terms
    assert market.type == "upwork_hourly"
    set_on(session, proposal, upwork_safe=False)
    assert [d.pricing_model.payment_terms for d in presses(session, proposal)] == [ordinary] * 3
    set_on(session, proposal, upwork_safe=True)
    assert [d.pricing_model.payment_terms for d in presses(session, proposal)] == [market] * 3 and calls == []


@pytest.mark.parametrize("sent", [True, False])
def test_monthly_terms_that_no_longer_fit_are_refused_until_they_are_corrected(desk, workspace, sent):  # noqa: F811
    session, proposal, replies, calls = desk
    replies.append(reply(ends=ENDS["subscription"]))
    monthly = {"type": "monthly_fee", "advance_percent": 0, "monthly_amount": 1750, "term_months": 2}
    own_terms(session, proposal, None if sent else monthly)
    write(session, proposal, pricing_method="subscription", **({"payment_terms": monthly} if sent else {}))
    workspace(130)
    with pytest.raises(ValueError):
        again(session, proposal)
    session.rollback()
    own_terms(session, proposal, monthly | {"monthly_amount": 1300})
    after, told = again(session, proposal)
    assert (after.pricing_model.monthly_fee, after.pricing_model.payment_terms.monthly_amount) == (1300, 1300)
    assert calls == [] and told["new_plan_because"] is None


def methods(drafts) -> list[str]:
    return [d.pricing_model.pricing_method for d in drafts]


@pytest.mark.parametrize("own", ["auto", "t_and_m"])
def test_the_way_of_charging_sent_with_the_write_holds_until_the_proposals_own_one_changes(desk, own):
    session, proposal, _, calls = desk
    set_on(session, proposal, pricing_method=own)
    write(session, proposal, pricing_method="fixed_price")
    assert methods(presses(session, proposal)) == ["fixed_price"] * 3
    set_on(session, proposal, pricing_method="subscription")
    assert methods(presses(session, proposal)) == ["subscription"] * 3
    set_on(session, proposal, pricing_method=own)  # chosen after it, so it is newer than the write too
    assert methods(presses(session, proposal)) == ["t_and_m"] * 3 and calls == []


def test_the_way_of_charging_taken_off_after_the_write_is_followed(desk):
    session, proposal, _, calls = desk
    set_on(session, proposal, pricing_method="subscription")
    write(session, proposal, pricing_method="fixed_price")
    set_on(session, proposal, pricing_method="auto")
    assert methods(presses(session, proposal)) == ["t_and_m"] * 3 and calls == []


def test_a_way_of_charging_chosen_while_the_write_waits_is_newer_than_the_write(desk):
    session, proposal, _, calls = desk
    sent = {"notes": "Move one site.", "pricing_method": "fixed_price"}
    payload = json.loads(write_jobs.enqueue(session, proposal.id, "write_proposal", sent).payload_json)
    set_on(session, proposal, pricing_method="subscription")
    write_jobs.run_write(session, proposal.id, "write_proposal", payload, background=True)
    assert methods(presses(session, proposal)) == ["subscription"] * 3 and calls == []


def planner(monkeypatch, *milestones, **over) -> None:
    """The model answers an instruction with the draft's plan, changed in the way of `over` and `milestones`."""
    plan = json.loads(reply(**over))
    for at, changes in enumerate(milestones):
        plan["milestones"][at] |= changes
    monkeypatch.setattr(pws, "_run_pricing_modeler", lambda *a, **k: PricingCostModel.model_validate(plan))


@pytest.mark.parametrize("changed", [
    dict(milestone="Move by night"), dict(scope="Two sites."), dict(notes="Evenings only."), dict(tasks=[dict(task="Plan it", hours=12)]),
    dict(tasks=[dict(task="Do it", hours=12, notes="Checked once.")]), dict(blackout_safe=True), "deferred"])
def test_prices_that_show_again_never_bring_an_older_plan_back(desk, workspace, monkeypatch, changed):  # noqa: F811
    session, proposal, _, _ = desk
    write(session, proposal)
    workspace(0)
    again(session, proposal)
    planner(monkeypatch, *([changed] if changed != "deferred" else []), **(dict(deferred_items=["A second site."]) if changed == "deferred" else {}))
    newer, told = again(session, proposal, "Change it.")
    assert told["new_plan_because"] == "instruction" and newer.pricing_model.total_hours == 20
    workspace(175)
    after, told = again(session, proposal)
    assert work(after.pricing_model) == work(newer.pricing_model) and after.pricing_model.total_budget == 3500
    assert told["new_plan_because"] is None


def monthly_plan(replies) -> None:
    """A subscription whose words name its fee in every text of the plan."""
    plan = json.loads(reply(ends=ENDS["subscription"], deferred_items=["A third month at $1,750"],
                            constraint_rationale="The monthly fee of $1,750 for 2 months covers 20 hours."))
    plan["milestones"][0] |= dict(notes="Covered by the monthly fee of $1,750.", scope="The flat monthly fee of $1,750 covers backups, patching and restores.",
                                  tasks=[dict(task="Patch servers (monthly fee)", hours=12, notes="Two servers. Runs for two months at $1,750 a month.")])
    plan["milestones"][1] |= dict(scope="Handover, billed as part of the flat monthly fee.", notes="One site, for a monthly fee of $1,750.")
    replies.append(json.dumps(plan))


def words(model: PricingCostModel) -> list:
    return [model.constraint_rationale, model.deferred_items,
            [(m.milestone, m.scope, m.notes, [(t.task, t.notes) for t in m.tasks]) for m in model.milestones]]


# No sentence is left in halves, and what the fee paid for is still said.
WITHOUT_THE_FEE = ["The price covers 20 hours.", ["A third month"],
                   [(FIRST, "The price covers backups, patching and restores.", "", [("Patch servers", "Two servers. Runs for two months.")]),
                    (LAST, "Handover.", "One site.", [("Do it", "Checked twice.")])]]


@pytest.mark.parametrize("method", ["t_and_m", "fixed_price"])
@pytest.mark.parametrize("way", ["same rate", "new rate", "hidden first", "changed while hidden"])
def test_a_plan_no_longer_charged_by_the_month_names_no_monthly_fee(desk, workspace, method, way):  # noqa: F811
    session, proposal, replies, calls = desk
    monthly_plan(replies)
    set_on(session, proposal, pricing_method="subscription")
    assert "monthly fee" in write(session, proposal).pricing
    if "hid" in way:
        workspace(0)
        again(session, proposal)
    if way != "hidden first":
        set_on(session, proposal, pricing_method=method)
    if way == "changed while hidden":
        assert "monthly fee" not in json.dumps(words(again(session, proposal)[0].pricing_model))
    set_on(session, proposal, pricing_method=method)
    workspace(130 if way == "new rate" else 175)
    after, told = again(session, proposal)
    assert calls == [] and told["new_plan_because"] is None and after.pricing_model.total_budget == (2600 if way == "new rate" else 3500)
    assert words(after.pricing_model) == WITHOUT_THE_FEE
    assert "monthly fee" not in after.pricing.lower() and "1,750" not in after.pricing


@pytest.mark.parametrize("rate", [0, 130])
def test_a_plan_still_charged_by_the_month_keeps_whole_sentences(desk, workspace, rate):  # noqa: F811
    session, proposal, replies, calls = desk
    monthly_plan(replies)
    write(session, proposal, pricing_method="subscription")
    workspace(rate)
    after, _ = again(session, proposal)
    first, last = after.pricing_model.milestones
    assert calls == [] and first.notes == "Covered by the monthly fee." and last.notes == "One site, for a monthly fee."
    assert first.scope == "The flat monthly fee covers backups, patching and restores."
    assert "1,750" not in after.pricing_model.model_dump_json() + after.pricing
    if not rate:
        assert_hidden(after, 20)
        assert "$" not in after.pricing_model.model_dump_json()


def test_a_way_of_charging_sent_with_an_older_write_gives_way_to_the_proposals_own_one(desk):
    session, proposal, _, _ = desk
    set_on(session, proposal, pricing_method="subscription")
    write(session, proposal, pricing_method="fixed_price")
    run = pws._latest_writer_run(session, proposal.id)
    run.input_json = json.dumps({k: v for k, v in json.loads(run.input_json).items() if k != "pricing_method_at_write"})
    session.commit()
    assert methods(presses(session, proposal)) == ["subscription"] * 3


FREEZE = [{"start": "2027-02-01", "end": "2027-02-12", "label": "Freeze"}]


@pytest.mark.parametrize("asked", ["with the write", "in the notes"])
@pytest.mark.parametrize("rate", [175, 0])
def test_a_plan_that_newly_runs_into_a_freeze_is_made_again(desk, workspace, monkeypatch, asked, rate):  # noqa: F811
    session, proposal, replies, calls = desk
    if asked == "in the notes":
        replies.append(reply(client_dates=dict(start_date=None, target_date=None, target_milestone=None, blackouts=FREEZE)))
    on(monkeypatch, date(2027, 1, 4))
    write(session, proposal, **({"blackouts": FREEZE} if asked == "with the write" else {}))
    on(monkeypatch, date(2027, 1, 5))
    assert again(session, proposal)[1]["new_plan_because"] is None and calls == []
    workspace(rate)
    on(monkeypatch, date(2027, 1, 14))  # the start moves to Jan 25, so Handover would run from Feb 1 to 8
    after, told = again(session, proposal)
    assert len(calls) == 1 and told["new_plan_because"] == "freeze_period" and len(after.pricing_model.milestones) == 3


@pytest.mark.parametrize("why", ["changes nothing there", "was in it already", "the owner gave the start"])
def test_a_plan_that_does_not_newly_run_into_a_freeze_is_kept(desk, monkeypatch, why):
    session, proposal, replies, calls = desk
    on(monkeypatch, date(2027, 1, 4))
    asked = dict(blackouts=FREEZE)
    if why == "changes nothing there":
        plan = json.loads(reply())
        plan["milestones"][1]["blackout_safe"] = True
        replies.append(json.dumps(plan))
    elif why == "the owner gave the start":
        asked["start_date"] = "2027-01-11"
    before = write(session, proposal, **asked)
    if why == "was in it already":
        run = pws._latest_writer_run(session, proposal.id)
        data = json.loads(run.output_json)
        data["pricing_model"]["start_date"] = "2027-01-25"
        run.output_json = json.dumps(data)
        session.commit()
    on(monkeypatch, date(2027, 1, 14))
    after, told = again(session, proposal)
    assert calls == [] and told["new_plan_because"] is None and work(after.pricing_model) == work(before.pricing_model)


@pytest.mark.parametrize("hide", [False, True])
def test_monthly_to_hourly_and_back_is_the_same_fee(desk, workspace, hide):  # noqa: F811
    session, proposal, replies, calls = desk
    replies.append(reply(ends=ENDS["subscription"]))
    set_on(session, proposal, pricing_method="subscription")
    before = write(session, proposal)
    assert (before.pricing_model.monthly_fee, before.pricing_model.term_months) == (1750, 2)
    set_on(session, proposal, pricing_method="t_and_m")
    again(session, proposal)
    if hide:
        workspace(0)
        again(session, proposal)
        workspace(175)
    set_on(session, proposal, pricing_method="subscription")
    after, _ = again(session, proposal)
    assert calls == [] and after.pricing_model == before.pricing_model and after.pricing == before.pricing


def test_the_months_of_another_plan_are_not_taken(desk, monkeypatch):
    session, proposal, replies, _ = desk
    replies.append(reply(ends=ENDS["subscription"]))
    set_on(session, proposal, pricing_method="subscription")
    write(session, proposal)
    set_on(session, proposal, pricing_method="t_and_m")
    planner(monkeypatch, ends=(13, 26))
    again(session, proposal, "Take half a year.")
    set_on(session, proposal, pricing_method="subscription")
    model = again(session, proposal)[0].pricing_model
    assert (model.term_months, model.monthly_fee) == (6, 583.33)


@pytest.mark.parametrize("why", ["over_budget", "budget_changed", "pace_changed", "freeze_period"])
def test_a_good_plan_stays_when_the_model_is_away(desk, workspace, monkeypatch, why):  # noqa: F811
    session, proposal, _, _ = desk
    on(monkeypatch, date(2027, 1, 4))
    before = write(session, proposal, target_budget=4000, weekly_hours=15, blackouts=FREEZE)
    if why == "over_budget":
        workspace(201)
    elif why == "freeze_period":
        on(monkeypatch, date(2027, 1, 14))
    else:
        edit_input(session, proposal, **({"target_budget": 9000} if why == "budget_changed" else {"weekly_hours": 8}))
    tried = []

    def away(*args, **kwargs):
        tried.append(args)
        raise RuntimeError("away")

    monkeypatch.setattr(pws, "_run_pricing_modeler", away)
    after, told = again(session, proposal)
    assert len(tried) == 1 and told["new_plan_because"] is None and work(after.pricing_model) == work(before.pricing_model)
    if why == "over_budget":
        assert after.pricing_model.total_budget == 4020 and "$20 (1%) above your stated budget of $4,000" in after.pricing
    pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited."))
    planner(monkeypatch, dict(milestone="Move by night"), ends=(1, 2) if why != "freeze_period" else (.5, 1))
    after, told = again(session, proposal)  # the model is back: the new plan is still due
    assert told["new_plan_because"] == why and after.pricing_model.milestones[0].milestone == "Move by night"
    assert again(session, proposal)[1]["new_plan_because"] is None


@pytest.mark.parametrize("why", ["over_budget", "freeze_period"])
def test_a_new_plan_is_no_longer_due_when_the_reason_is_gone(desk, workspace, monkeypatch, why):  # noqa: F811
    session, proposal, _, _ = desk
    on(monkeypatch, date(2027, 1, 4))
    before = write(session, proposal, target_budget=4000, blackouts=FREEZE)
    workspace(201 if why == "over_budget" else 175)
    on(monkeypatch, date(2027, 1, 14 if why == "freeze_period" else 4))
    monkeypatch.setattr(pws, "_run_pricing_modeler", lambda *a, **k: 1 / 0)
    again(session, proposal)
    workspace(175)
    on(monkeypatch, date(2027, 2, 15) if why == "freeze_period" else date(2027, 1, 4))
    monkeypatch.setattr(pws, "_run_pricing_modeler", lambda *a, **k: pytest.fail("the plan fits again"))
    after, told = again(session, proposal)
    assert told["new_plan_because"] is None and work(after.pricing_model) == work(before.pricing_model)


@pytest.mark.parametrize("budget,rate,over", [(1999.50, 99.975, False), (1999.50, 100.05, True), (2000, 100, False)])
def test_cents_of_a_monthly_budget_are_not_over_it(desk, workspace, budget, rate, over):  # noqa: F811
    session, proposal, _, calls = desk
    workspace(50)
    write(session, proposal, target_monthly_budget=budget)
    workspace(rate)  # by hand: 20 x 99.975 = 1,999.50 and 20 x 100.05 = 2,001
    after, told = again(session, proposal)
    assert (told["new_plan_because"], len(calls)) == (("over_budget", 1) if over else (None, 0))
    assert over or "above your stated monthly budget" not in after.pricing


@pytest.mark.parametrize("damage", ["parent id", "parent plan", "parent text"])
def test_a_damaged_older_draft_does_not_stop_the_press(desk, workspace, damage):  # noqa: F811
    session, proposal, _, calls = desk
    write(session, proposal)
    first = pws._latest_writer_run(session, proposal.id)
    workspace(0)
    hidden, _ = again(session, proposal)
    if damage == "parent id":
        edit_input(session, proposal, regenerated_from_run_id="not an id")
    else:
        first.output_json = json.dumps({"pricing_model": {"milestones": "none"}}) if damage == "parent plan" else "{"
        session.commit()
    workspace(175)
    after, told = again(session, proposal)
    assert calls == [] and told["new_plan_because"] is None
    assert work(after.pricing_model) == work(hidden.pricing_model) and after.pricing_model.total_budget == 3500


def meanwhile(monkeypatch, act) -> None:
    """`act` happens once, after a press has read the draft and before it saves."""
    calendar, done = pws._terms_for_draft, []

    def first(*args, **kwargs):
        if not done:
            done.append(1)
            act()
        return calendar(*args, **kwargs)

    monkeypatch.setattr(pws, "_terms_for_draft", first)


def test_a_press_does_not_write_over_a_plan_it_did_not_read(desk, monkeypatch):
    session, proposal, _, _ = desk
    write(session, proposal)
    meanwhile(monkeypatch, lambda: again(session, proposal, "Split the move into three steps."))
    with pytest.raises(ConflictError, match="written again") as refused:  # the page knows the refusal by these words
        again(session, proposal)
    assert "offer" not in str(refused.value)
    session.rollback()
    assert len(pws.latest_proposal_draft(session, proposal.id).pricing_model.milestones) == 3


@pytest.mark.parametrize("other", ["the same press", "an edit"])
def test_a_press_that_loses_nobodys_plan_is_saved(desk, workspace, monkeypatch, other):  # noqa: F811
    session, proposal, _, _ = desk
    write(session, proposal)
    workspace(130)
    edit = ProposalDraftUpdate(overview_objectives="Mine.")
    meanwhile(monkeypatch, lambda: again(session, proposal) if other == "the same press" else pws.update_latest_proposal_draft(session, proposal.id, edit))
    after, _ = again(session, proposal)
    assert after.pricing_model.total_budget == 2600 and (after.overview_objectives == "Mine.") == (other == "an edit")
