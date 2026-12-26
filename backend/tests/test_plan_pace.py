"""One story of hours, weeks, pace and price: the pace a client reads is the one the plan holds."""
import json
import re
from types import SimpleNamespace

import pytest

from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate
from app.services import document_service, engagement
from app.services import proposal_writer_service as pws
from app.services.adversarial.packet import with_stated_pace

TERMS = PaymentTerms(type="deposit_monthly", advance_percent=20)


def plan(hours=(12, 18), ends=(1, 3), rate=100, pace=15, **over):
    """The recheck's job: 30 hours over three weeks the client gave, at a weekly pace of 15."""
    ms = [PricingMilestoneEstimate(milestone=f"M{i}", scope="Work.", hours=h, estimate=h * rate,
                                   start_week=ends[i - 1] if i else 0, end_week=ends[i]) for i, h in enumerate(hours)]
    model = PricingCostModel(billing_rate=rate, recommended_weekly_hours=pace, milestones=ms, **over)
    return pws._normalize_pricing_model(model, rate, pace=pace, default_pace=15)


def glance(model):
    schedule = engagement.from_pricing_model(model, None if model.prices_hidden else TERMS)
    return schedule, engagement._summary(schedule)


def test_a_plan_longer_than_it_needs_names_its_own_pace_everywhere():
    model = plan()
    schedule, line = glance(model)
    assert line == "2 milestones, about 30 hours over 3 weeks at roughly 10 hours a week, for $3,000."
    assert ("Pace", "10 hrs/week") in engagement.glance_tiles(schedule)
    assert engagement._rate_and_pace(schedule) == "Blended billing rate of $100/hr, at a recommended 10 hrs/week."
    rows = pws._summary_rows(model, "t_and_m")
    assert "| Recommended weekly burn | 10 hrs/week ($1,000/week) |" in rows and "| Estimated timeline | 3 weeks |" in rows
    assert "| Pace | 10 hrs/week |" in pws._summary_rows(model, "fixed_price")
    assert (model.total_hours, model.total_budget) == (30, 3000)


def test_the_stored_pace_stays_the_limit():
    model = plan()
    assert (model.recommended_weekly_hours, model.weekly_burn) == (15, 1500)


@pytest.mark.parametrize("hours,ends,rate,pace", [((40,), (3,), 100, 15), ((380,), (26,), 175, 15), ((240,), (12,), 150, 20),
                                                  ((10,), (1,), 100, 15), ((30,), (2.5,), 100, 15)])
def test_pace_times_weeks_is_the_total(hours, ends, rate, pace):
    model = plan(hours, ends, rate, pace)
    schedule, line = glance(model)
    weeks, stated = re.search(r"over (\d+) weeks? at roughly ([\d.]+) hours", line).groups()
    assert int(weeks) * float(stated) == pytest.approx(model.total_hours, abs=0.01 * int(weeks))
    assert int(weeks) == model.timeline_weeks
    assert int(weeks) * schedule.weekly_burn == pytest.approx(model.total_budget, abs=0.01 * int(weeks))


def test_hidden_prices_state_the_pace_and_no_money():
    model = plan(rate=0)
    schedule, line = glance(model)
    assert line == "2 milestones, about 30 hours over 3 weeks at roughly 10 hours a week."
    assert "| Pace | 10 hrs/week |" in pws._summary_rows(model, "t_and_m") and "$" not in "".join(pws._summary_rows(model, "t_and_m"))
    assert json.loads(pws._hours_only_json(model))["recommended_weekly_hours"] == 10


def test_a_monthly_fee_keeps_the_pace_it_buys():
    # $5,000 a month for 3 months at $150: 7.69 hours a week for 13 weeks, which rounding calls 14.
    model = PricingCostModel(billing_rate=150, recommended_weekly_hours=7.69, weekly_burn=1153.5, timeline_weeks=14, total_hours=100,
                             total_budget=15000, monthly_fee=5000, term_months=3,
                             milestones=[PricingMilestoneEstimate(milestone="M", scope="Work.", hours=100, estimate=15000)])
    assert "| Pace | 7.69 hrs/week |" in pws._summary_rows(model, "subscription")
    # Work planned over far more weeks than the fee's pace needs is told at the pace of those weeks.
    assert engagement.plan_pace(model.model_copy(update={"timeline_weeks": 25})) == 4


def test_an_old_draft_prints_the_plan_pace_and_keeps_every_other_line():
    model = plan()
    old = ("| Item | Amount |\n| --- | --- |\n| Recommended weekly burn | 15 hrs/week ($1,500/week) |\n| Estimated timeline | 3 weeks |"
           "\n\nPayment terms: up to 15 hours a week.")
    draft = SimpleNamespace(pricing=old, pricing_model=model)
    assert engagement.with_plan_pace(old, model) == old.replace("15 hrs/week ($1,500/week)", "10 hrs/week ($1,000/week)")
    assert engagement.with_plan_pace("| Pace | 15 hrs/week |", model) == "| Pace | 10 hrs/week |"
    edited = "| Pace | up to 15 hrs/week |"
    assert engagement.with_plan_pace(edited, model) == edited and engagement.with_plan_pace(old, None) == old
    assert draft.pricing == old


def test_an_older_fixed_price_with_ai_loses_its_rate_line_in_the_file():
    model = plan().model_copy(update={"pricing_method": "fixed_price"})
    old = "| Item | Amount |\n| --- | --- |\n| Blended billing rate | $100/hr |\n| Total | $3,000 |"
    assert engagement.with_plan_pace(old, model) == old, "30 hours at $100 are the price: the rate stays"
    faster = model.model_copy(update={"total_budget": 1800.0})
    without = old.replace("| Blended billing rate | $100/hr |\n", "")
    assert engagement.with_plan_pace(old, faster) == without
    assert engagement.with_plan_pace(old.replace("Blended billing", "Hourly"), faster) == without
    typed = old.replace("$100/hr", "$100/hr, for changes")  # somebody's own words stay
    assert engagement.with_plan_pace(typed, faster) == typed
    by_hour = faster.model_copy(update={"pricing_method": "t_and_m"})
    assert engagement.with_plan_pace(old, by_hour) == old


def test_writer_and_reviewers_read_the_plan_pace():
    model = plan()
    for data in (json.loads(pws._stated_json(model)), with_stated_pace(model.model_dump(mode="json"))):
        assert (data["recommended_weekly_hours"], data["weekly_burn"], data["total_hours"], data["total_budget"]) == (10, 1000, 30, 3000)
    note = json.loads(pws._stated_json(model))["pace_note"]
    assert note == ("This plan holds 10 hours a week. The opening delivery pace of 15 only sets how many weeks are needed; "
                    "never state it as this plan's pace.")
    assert "pace_note" not in pws._stated_json(plan((240,), (12,), 150, 20))
    assert PricingCostModel.model_validate_json(pws._stated_json(model)).total_hours == 30  # the writer may copy it back
    assert with_stated_pace({"milestones": "broken"}) == {"milestones": "broken"}


def test_the_exported_pricing_section_uses_the_plan_pace(monkeypatch):
    monkeypatch.setattr(document_service, "draft_hides_prices", lambda _d: False)
    monkeypatch.setattr(document_service, "validity_sentence", lambda _p: None)
    monkeypatch.setattr("app.services.quote.quote_markdown", lambda _p, _d: None)
    monkeypatch.setattr("app.services.support_pricing.support_terms", lambda _p, _d: None)
    draft = SimpleNamespace(pricing="| Pace | 15 hrs/week |", pricing_model=plan())
    assert document_service._pricing_text(None, draft) == "| Pace | 10 hrs/week |"


def test_a_contracts_fees_name_the_plan_pace():
    from app.services.msa_fields import msa_field_values
    from tests.test_msa_fields import client, draft, proposal

    stored = draft(pricing_model=plan(), pricing="| Total estimated budget | $3,000 |\n| Recommended weekly burn | 15 hrs/week ($1,500/week) |")
    fees = msa_field_values(proposal(), client(), stored)["sow_fees_rates_and_payment_terms"]
    assert fees.startswith("| Total estimated budget | $3,000 |\n| Recommended weekly burn | 10 hrs/week ($1,000/week) |")


def budgeted(monthly, reason="The records import is protected scope.", **more):
    return plan(client_monthly_budget=monthly, budget_gap_reason=reason, pricing_method="t_and_m", **more)


def test_the_monthly_budget_is_compared_with_the_pace_the_plan_names():
    long = budgeted(5000, hours=(60,), ends=(10,))
    assert "| Recommended weekly burn | 6 hrs/week ($600/week) |" in pws._summary_rows(long, "t_and_m")
    assert pws.budget_statement(long, "t_and_m") == "" and not pws.budget_over(long, "t_and_m")
    assert pws.budget_statement(long, "t_and_m", within=True) == (
        "This monthly burn ($2,600) is within your stated monthly budget of $5,000.")
    over = budgeted(2000, hours=(60,), ends=(10,))
    assert pws.budget_statement(over, "t_and_m") == (
        "This monthly burn ($2,600) is above your stated monthly budget of $2,000. The records import is protected scope.")


def test_a_month_never_costs_more_than_the_whole_plan():
    assert pws.monthly_figure(plan(), "t_and_m") == 3000  # not 4,334 for three weeks of $1,000
    assert not pws.budget_over(budgeted(3500), "t_and_m")


def test_no_reason_is_asked_for_a_gap_that_does_not_exist():
    model = plan((60,), (10,))
    data = {**model.model_dump(mode="json"), "budget_gap_reason": ""}
    checks = pws.PricingChecks(target_budget=None, target_monthly_budget=5000, pace=15, start_date=None, blackouts=(), method="t_and_m",
                               billing_rate=100)
    assert not [one for one in pws._unpriced_figures(data, checks=checks) if pws.BUDGET_GAP_PROBLEM in one]
    checks = pws.PricingChecks(target_budget=None, target_monthly_budget=2000, pace=15, start_date=None, blackouts=(), method="t_and_m",
                               billing_rate=100)
    assert not [one for one in pws._unpriced_figures(data, checks=checks) if pws.BUDGET_GAP_PROBLEM in one]  # 17-54: nor for one that does


def test_an_old_draft_prints_the_budget_sentence_of_the_plan_pace():
    model = budgeted(5000, hours=(60,), ends=(10,))
    old = "This monthly burn ($6,500) is above your stated monthly budget of $5,000."
    new = "This monthly burn ($2,600) is within your stated monthly budget of $5,000."
    assert engagement.with_plan_pace(f"Thank you.\n\n{old} {model.budget_gap_reason}\n\nDana", model) == f"Thank you.\n\n{new}\n\nDana"
    still = model.model_copy(update={"client_monthly_budget": 2000})
    assert engagement.with_plan_pace(f"{old.replace('5,000', '2,000')} {model.budget_gap_reason}", still) == (
        f"This monthly burn ($2,600) is above your stated monthly budget of $2,000. {model.budget_gap_reason}")
    edited = "This monthly burn ($6,500) is a bit above your budget."
    assert engagement.with_plan_pace(edited, model) == edited


def test_a_rewrite_leaves_one_budget_sentence():
    from tests.test_budget_statement import draft

    model = budgeted(2000, hours=(60,), ends=(10,))
    stored = draft(model, "Thank you, Pat. This monthly burn ($6,500) is above your stated monthly budget of $2,000.")
    summary = pws.ensure_budget_statement(stored).executive_summary
    assert summary.count("stated monthly budget") == 1 and "($2,600)" in summary


def test_the_letter_of_an_old_draft_and_its_pricing_name_one_figure():
    from tests.test_budget_statement import draft

    model = budgeted(5000, hours=(60,), ends=(10,))
    stored = draft(model, "Thank you, Pat. This monthly burn ($6,500) is above your stated monthly budget of $5,000.")
    assert "This monthly burn ($2,600) is within your stated monthly budget of $5,000." in document_service._letter(stored)
    assert "$6,500" not in document_service._letter(stored)
