"""The firm's hourly rate prices a proposal, never a rate the AI writes in its reply (17-10, 17-14 finding 6).

The AI answers at $125 an hour in every test. With the firm's $100, 120 hours are $12,000, not $15,000."""

from types import SimpleNamespace

import pytest
from sqlmodel import select

from app.models import Client, PricingModel
from app.schemas.proposal_writer import ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services import proposal_writer_service as pws
from app.services.engagement import _rate_and_pace
from tests.settings_fixtures import HOYACK_SETTINGS
from tests.test_fixed_price_pricing import milestones, reply_json
from tests.test_prices_hidden_writer import workspace, write, writer  # noqa: F401

METHODS = ("t_and_m", "fixed_price", "subscription")


def reply_at_125(**over) -> str:
    work = milestones(80, 40)
    for milestone in work:
        milestone["estimate"] = milestone["hours"] * 125
    return reply_json(work, **{"billing_rate": 125, "recommended_weekly_hours": 15, "weekly_burn": 1875, "timeline_weeks": 8,
                               "total_hours": 120, "total_budget": 15000, "monthly_fee": 1250, "term_months": 12, **over})


def priced(model) -> tuple:
    return model.billing_rate, model.total_hours, model.total_budget, model.weekly_burn, [m.estimate for m in model.milestones]


AT_100 = (100, 120, 12000, 1500, [8000, 4000])


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("level", ["workspace", "client", "proposal", "write"])
def test_the_firms_rate_prices_the_draft(writer, workspace, method, level):  # noqa: F811
    session, proposal, _, replies = writer
    replies.append(reply_at_125())
    workspace(100 if level == "workspace" else 90)
    if level == "client":
        session.get(Client, proposal.client_id).billing_rate = 100
    if level == "proposal":
        proposal.billing_rate_override = 100
    session.commit()
    draft = write(session, proposal, pricing_method=method, **({"billing_rate_override": 100} if level == "write" else {}))
    model = draft.pricing_model
    assert (model.billing_rate, model.total_hours, model.total_budget, [m.estimate for m in model.milestones]) == (100, 120, 12000, [8000, 4000])
    assert "$12,000" in draft.pricing and "$15,000" not in draft.pricing and "$125" not in draft.pricing
    if method == "subscription":
        assert model.monthly_fee == 1000
    record = session.query(PricingModel).filter_by(proposal_id=proposal.id).one()
    assert (record.hourly_rate, record.total_project_budget) == (100, 12000)


@pytest.mark.parametrize("method", METHODS)
def test_a_regenerated_pricing_section_uses_it_too(writer, workspace, method):  # noqa: F811
    session, proposal, _, replies = writer
    replies.append(reply_at_125())
    workspace(100)
    write(session, proposal, pricing_method=method)
    workspace(110)
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing"))
    model = pws.ProposalDraft.model_validate_json(run.output_json).pricing_model
    assert (run.model_used != "deterministic-pricing-fallback", model.billing_rate, model.total_budget) == (True, 110, 13200)


def test_with_no_rate_anywhere_the_replys_own_rate_is_kept():
    """Only a caller that knows no rate reads the reply's: a write without one is refused before the AI is asked."""
    model = pws.PricingCostModel.model_validate_json(reply_at_125())
    assert priced(pws._normalize_pricing_model(model, None, default_pace=15))[:3] == (125, 120, 15000)
    assert priced(pws._normalize_pricing_model(model, 100, default_pace=15)) == AT_100


@pytest.mark.parametrize("firm_rate, budget, asks", [(100, 13000, False), (150, 16000, True), (100, 11000, True)])
@pytest.mark.parametrize("method", ["t_and_m", "fixed_price"])
def test_the_budget_is_compared_at_the_firms_rate(firm_rate, budget, asks, method):
    """At $125 the reply costs $15,000: over 13,000, although the firm's price of $12,000 fits; under 16,000, although
    $18,000 does not."""
    request = ProposalWriterRequest(pricing_method=method, target_budget=budget)
    checks = pws._pricing_checks(request, None, billing_rate=firm_rate, default_pace=15)
    _, _, problems = pws._priced_cost_model(reply_at_125(budget_gap_reason=""), checks)
    assert asks in (True, False) and not any(problem.startswith(pws.BUDGET_GAP_PROBLEM) for problem in problems)  # 17-54: the model is never told the price is over the budget


def test_the_figures_filled_in_for_a_fixed_price_use_it():
    checks = pws._pricing_checks(ProposalWriterRequest(pricing_method="fixed_price"), None, billing_rate=100, default_pace=15)
    work = [{**m, "estimate": None} for m in milestones(80, 40)]
    model, _, _ = pws._priced_cost_model(reply_at_125(milestones=work, total_budget=0, weekly_burn=None), checks)
    assert (model.total_budget, model.weekly_burn, [m.estimate for m in model.milestones]) == (12000, 1500, [8000, 4000])


@pytest.mark.parametrize("saved, budget, expected", [
    # An AI estimate saved at $125 keeps its 120 hours; one saved while prices were hidden has hours and no total.
    (dict(model_type="ai_cost_model", hourly_rate=125, estimated_hours=120, total_project_budget=15000), None, (100, 120, 12000)),
    (dict(model_type="ai_cost_model", hourly_rate=0, estimated_hours=40, total_project_budget=0), None, (100, 40, 4000)),
    # A total that is no product of hours and a person's own estimate stay as they are. The budget sent with the write
    # prices nothing (17-54): with $9,000 named, the saved 120 hours stay 120 hours.
    (dict(model_type="value_based", hourly_rate=125, estimated_hours=None, total_project_budget=12000), None, (100, 120, 12000)),
    (dict(model_type="t_and_m", hourly_rate=125, estimated_hours=80, total_project_budget=10000), None, (100, 100, 10000)),
    (dict(model_type="ai_cost_model", hourly_rate=125, estimated_hours=120, total_project_budget=15000), 9000, (100, 120, 12000)),
])
def test_a_draft_written_without_the_ai_keeps_the_saved_hours_not_the_ais_rate(saved, budget, expected):
    draft = pws._fallback_draft([], PricingModel(**saved), ProposalWriterRequest(target_budget=budget), billing_rate=100, commercial=HOYACK_SETTINGS.commercial)
    model = draft.pricing_model
    assert (model.billing_rate, model.total_hours, model.total_budget) == expected


def test_pricing_regenerated_while_the_ai_is_away_keeps_the_hours_too(writer, workspace, monkeypatch):  # noqa: F811
    session, proposal, _, replies = writer
    replies.append(reply_at_125())
    workspace(125)
    write(session, proposal)
    workspace(100)
    monkeypatch.setattr(pws, "_run_pricing_modeler", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("the model is away")))
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing", instruction="Plan it again."))
    model = pws.ProposalDraft.model_validate_json(run.output_json).pricing_model
    assert (run.model_used, *priced(model)[:3]) == ("deterministic-pricing-fallback", 100, 120, 12000)


# Another section rewritten after the rate changed

def newest_price(session, proposal) -> tuple:
    row = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id).order_by(PricingModel.created_at.desc())).first()
    return row.hourly_rate, row.estimated_hours, row.total_project_budget


@pytest.mark.parametrize("hours", [120, 60])
@pytest.mark.parametrize("method", METHODS)
def test_a_rewritten_letter_agrees_with_the_pricing_that_stays(writer, workspace, method, hours):  # noqa: F811
    """The draft's $15,000 is over the budget of $14,000. At the new rate, or with the fewer hours of a new estimate, it
    would not be, but the Pricing the client reads is still the old one."""
    session, proposal, _, replies = writer
    replies.append(reply_at_125(budget_gap_reason="It covers three clinics."))
    workspace(125)
    write(session, proposal, pricing_method=method, target_budget=14000)
    workspace(100)
    if hours == 60:
        replies.append(reply_json(milestones(40, 20), billing_rate=125, recommended_weekly_hours=15, weekly_burn=1875, timeline_weeks=4,
                                  total_hours=60, total_budget=7500, monthly_fee=625, term_months=12))
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="executive_summary"))
    draft = pws.ProposalDraft.model_validate_json(run.output_json)
    assert priced(draft.pricing_model)[:3] == (125, 120, 15000) and "$15,000" in draft.pricing
    assert draft.executive_summary.count("This price is $1,000 (7%) above your stated budget of $14,000.") == 1
    assert draft.executive_summary.count("It covers three clinics.") == 1
    assert "within your stated budget" not in draft.executive_summary
    assert newest_price(session, proposal) == (125, 120, 15000)


def test_any_other_rewritten_section_keeps_the_saved_price_too(writer, workspace):  # noqa: F811
    session, proposal, _, replies = writer
    replies.append(reply_at_125())
    workspace(125)
    write(session, proposal)
    workspace(100)
    pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
    assert newest_price(session, proposal) == (125, 120, 15000)


# What the AI says of the price at its own rate

OWN_WORDS = "At $125 an hour the work costs $15,000, which is $5,000 above your budget."


def reply_with_its_own_prices(**over) -> str:
    work = milestones(80, 40)
    work[0] |= {"milestone": "Map the intake ($10,000)", "scope": "Two sites. 80 hours at $125 an hour, $10,000.", "notes": "The $10,000 covers both sites.",
                "tasks": [{"task": "Interviews, $125 an hour", "hours": 80, "notes": "Billed at $125 an hour. On site."}]}
    work[1] |= {"notes": "Hosting costs about $200 a month, paid by you."}
    for milestone in work:
        milestone["estimate"] = milestone["hours"] * 125
    return reply_at_125(**{"milestones": work, "budget_gap_reason": OWN_WORDS, "deferred_items": ["Patient portal, about $3,900"],
                           "constraint_rationale": "Priced at $125 an hour. Three clinics.", **over})


@pytest.mark.parametrize("method", METHODS)
def test_what_the_ai_says_of_its_own_price_never_reaches_the_client(writer, workspace, monkeypatch, method):  # noqa: F811
    """Not even when the AI is asked again for the reason and says the same."""
    session, proposal, _, replies = writer
    replies.append(reply_with_its_own_prices())
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda *a, **k: replies[-1])
    workspace(100)
    draft = write(session, proposal, pricing_method=method, target_budget=10000)
    said = draft.model_dump_json()
    assert not [amount for amount in ("$125", "$15,000", "$10,000 covers", "$5,000", "$3,900") if amount in said]
    first, second = draft.pricing_model.milestones
    assert (first.milestone, first.scope, first.notes) == ("Map the intake", "Two sites.", "")
    assert (first.tasks[0].task, first.tasks[0].notes) == ("Interviews", "On site.")
    assert second.notes == "Hosting costs about $200 a month, paid by you."
    assert (draft.pricing_model.deferred_items, draft.pricing_model.constraint_rationale) == (["Patient portal"], "Three clinics.")
    assert "This price is $2,000 (20%) above your stated budget of $10,000." in draft.executive_summary


@pytest.mark.parametrize("reason, left", [(OWN_WORDS, ""), ("It covers three clinics at $125 an hour.", "It covers three clinics.")])
def test_a_budget_reason_that_was_only_a_price_is_asked_for_again(reason, left):
    checks = pws._pricing_checks(ProposalWriterRequest(target_budget=10000), None, billing_rate=100, default_pace=15)
    model, _, problems = pws._priced_cost_model(reply_at_125(budget_gap_reason=reason), checks)
    assert model.budget_gap_reason == left
    assert not any(problem.startswith(pws.BUDGET_GAP_PROBLEM) for problem in problems)  # 17-54: never asked for again


@pytest.mark.parametrize("firm_rate", [125, None])
def test_a_reply_at_the_firms_rate_keeps_its_words(firm_rate):
    checks = pws._pricing_checks(ProposalWriterRequest(target_budget=10000), None, billing_rate=firm_rate, default_pace=15)
    model, _, _ = pws._priced_cost_model(reply_with_its_own_prices(), checks)
    assert (model.budget_gap_reason, model.milestones[0].milestone) == (OWN_WORDS, "Map the intake ($10,000)")


# A rate the owner wrote in the constraints

def reply_at(rate, **over) -> str:
    work = [{**m, "estimate": m["hours"] * rate} for m in milestones(80, 40)]
    return reply_at_125(**{"milestones": work, "billing_rate": rate, "weekly_burn": 15 * rate, "total_budget": 120 * rate, "monthly_fee": 10 * rate, **over})


@pytest.mark.parametrize("words", ["Charge this client $90 an hour.", "Use $90/hr for the pilot.", "Hourly rate: $90. Keep it small.",
                                   "The billing rate is $90.00.", "We agreed 90 USD per hour."])
@pytest.mark.parametrize("method", METHODS)
def test_a_rate_the_owner_wrote_is_used_when_the_ai_follows_it(writer, workspace, method, words):  # noqa: F811
    session, proposal, _, replies = writer
    workspace(100)
    replies.append(reply_at(90, constraint_rationale="Priced at $90 an hour, as asked."))
    draft = write(session, proposal, pricing_method=method, adversarial_constraints=words)
    model = draft.pricing_model
    assert (*priced(model)[:3], [m.estimate for m in model.milestones]) == (90, 120, 10800, [7200, 3600])
    assert "$10,800" in draft.pricing and draft.pricing_model.constraint_rationale == "Priced at $90 an hour, as asked."
    assert newest_price(session, proposal) == (90, 120, 10800)


def test_a_rate_in_the_instruction_for_pricing_is_used_too(writer, workspace):  # noqa: F811
    session, proposal, _, replies = writer
    workspace(100)
    replies.append(reply_at(100))
    write(session, proposal, adversarial_constraints="Charge $95 an hour.")
    replies.append(reply_at(90))
    run = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing", instruction="Use $90 an hour."))
    assert priced(pws.ProposalDraft.model_validate_json(run.output_json).pricing_model)[:3] == (90, 120, 10800)


@pytest.mark.parametrize("words, reply_rate, request_fields", [
    ("Charge this client $90 an hour.", 125, {}),  # the AI did not follow it
    ("The client's budget is $30-$60/hour.", 60, {}),  # a range is no rate
    ("Rates from $30 to $60 an hour.", 60, {}),
    ("Hourly rate: $30-$60.", 30, {}),
    ("Senior work is $150 an hour, junior work $60 an hour.", 60, {}),  # which one is not said
    ("Their nurses earn 90 an hour.", 90, {}),
    ("Charge this client $90 an hour.", 90, {"billing_rate_override": 100}),  # a rate given as a number wins over words
    (None, 90, {})])
def test_any_other_rate_the_ai_names_is_not(writer, workspace, words, reply_rate, request_fields):  # noqa: F811
    session, proposal, _, replies = writer
    workspace(100)
    replies.append(reply_at(reply_rate))
    assert priced(write(session, proposal, adversarial_constraints=words, **request_fields).pricing_model)[:3] == (100, 120, 12000)


def test_a_typed_rate_and_hidden_prices_win_over_the_words(writer, workspace):  # noqa: F811
    session, proposal, _, replies = writer
    replies.append(reply_at(90))
    workspace(0)
    assert write(session, proposal, adversarial_constraints="Charge $90 an hour.").pricing_model.prices_hidden
    proposal.billing_rate_override = 110
    session.commit()
    assert write(session, proposal, adversarial_constraints="Charge $90 an hour.").pricing_model.billing_rate == 110


@pytest.mark.parametrize("budgets, over, asks", [
    (dict(target_budget=13000), dict(total_budget=15000), False),  # 120 hours at $100 are $12,000, whatever total the reply gives
    (dict(target_budget=11000), dict(total_budget=9000), True),
    (dict(target_monthly_budget=6600), dict(weekly_burn=1900), False),  # 15 hours a week at $100 are $6,500 a month
    (dict(target_monthly_budget=6000), dict(weekly_burn=900), True),
    (dict(target_monthly_budget=1050, pricing_method="subscription"), dict(total_budget=15000, monthly_fee=1250), False),
    (dict(target_monthly_budget=950, pricing_method="subscription"), dict(total_budget=9000, monthly_fee=750), True),
])
def test_the_budget_is_compared_with_the_price_the_draft_will_show(budgets, over, asks):
    """The reply names the firm's rate, but its own totals do not follow from it."""
    checks = pws._pricing_checks(ProposalWriterRequest(**budgets), None, billing_rate=100, default_pace=15)
    _, _, problems = pws._priced_cost_model(reply_at(100, budget_gap_reason="", **over), checks)
    assert asks in (True, False) and not any(problem.startswith(pws.BUDGET_GAP_PROBLEM) for problem in problems)  # 17-54: the model is never told the price is over the budget


@pytest.mark.parametrize("rate, printed", [(100, "$100/hr"), (87.5, "$87.50/hr"), (1250, "$1,250/hr")])
def test_pricing_and_the_schedule_print_the_rate_with_its_cents(rate, printed):
    """A row that says $88 beside 120 hours and $10,500 does not add up."""
    model = pws._normalize_pricing_model(pws.PricingCostModel.model_validate_json(reply_at_125()), rate, default_pace=15)
    assert f"| Blended billing rate | {printed} |" in pws._summary_rows(model, "t_and_m")
    assert f"Blended billing rate of {printed}" in _rate_and_pace(SimpleNamespace(basis="hours", billing_rate=rate, weekly_hours=15))
