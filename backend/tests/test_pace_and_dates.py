import json
import math
from datetime import date

import pytest

import app.services.proposal_writer_service as pws
from app.schemas.proposal_writer import (ClientDates, DateRange, FasterOption, PricingCostModel, ProposalWriterRequest)
from app.services import llm_tasks
from app.services.commercial import hourly_terms_sentence
from tests.settings_fixtures import HOYACK_SETTINGS

HOURLY_SENTENCE = hourly_terms_sentence(HOYACK_SETTINGS.commercial)

JAN5, APR1 = date(2026, 1, 5), date(2026, 4, 1)  # a Monday; a Wednesday
FREEZE = DateRange(start=date(2026, 2, 16), end=date(2026, 2, 27), label="Freeze")  # half-open working weeks 6.0 to 8.0 from Jan 5 (inclusive dates)


def m380(weeks=None, safe=(), **over) -> PricingCostModel:
    """22's numbers: 380 h at $175. weeks: [(start, end)] per milestone, or None for none."""
    names = (("Discovery", 60), ("Booking engine", 120), ("Direct booking launch", 100), ("Optimisation", 100))
    ms = [dict(milestone=n, scope=n, hours=h, estimate=h * 175, **({"start_week": weeks[i][0], "end_week": weeks[i][1]} if weeks else {}),
               blackout_safe=i in safe) for i, (n, h) in enumerate(names)]
    base = dict(billing_rate=175, recommended_weekly_hours=15, weekly_burn=2625, timeline_weeks=26, total_hours=380, total_budget=66500, milestones=ms)
    return PricingCostModel(**{**base, **over})


def checks(**over):
    base = dict(target_budget=None, target_monthly_budget=None, pace=15.0, start_date=JAN5, blackouts=(FREEZE,), method="t_and_m")
    return pws.PricingChecks(**{**base, **over})


GOOD_WEEKS = [(0, 4), (8, 16), (16, 22.7), (20, 27)]       # avoids 6.0-8.0, ends at 27 >= ceil(380 / 15) = 26


def test_a_model_chosen_40_hours_is_reset_to_15():
    out = pws._normalize_pricing_model(m380(recommended_weekly_hours=40), 175, pace=pws.opening_pace(ProposalWriterRequest(), m380(), HOYACK_SETTINGS.commercial), default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    assert (out.recommended_weekly_hours, out.weekly_burn, out.timeline_weeks) == (15, 2625, 26)


def test_pace_none_keeps_the_models_pace_for_gov():
    assert pws._normalize_pricing_model(m380(recommended_weekly_hours=40), 175, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours).recommended_weekly_hours == 40


def test_subscription_pace_is_what_the_monthly_fee_buys():
    sub = m380(monthly_fee=22750, term_months=6, total_budget=136500)
    assert pws.opening_pace(ProposalWriterRequest(), sub, HOYACK_SETTINGS.commercial) == 30.0  # 22,750 x 12 / 52 / 175


def test_owner_constraint_and_request_pace():
    assert pws.opening_pace(ProposalWriterRequest(adversarial_constraints="Work 20 hours per week."), m380(), HOYACK_SETTINGS.commercial) == 20.0
    assert pws.opening_pace(ProposalWriterRequest(adversarial_constraints="12.5 hrs/week"), m380(), HOYACK_SETTINGS.commercial) == 12.5
    assert pws.opening_pace(ProposalWriterRequest(weekly_hours=25, adversarial_constraints="20 h a week"), m380(), HOYACK_SETTINGS.commercial) == 25.0


def test_default_pace_comes_from_the_commercial_settings(db_session):
    from tests.settings_fixtures import with_commercial

    assert pws.opening_pace(ProposalWriterRequest(), m380(), with_commercial(db_session, weekly_pace_hours=12)) == 12.0
    assert pws.opening_pace(None, None, HOYACK_SETTINGS.commercial) == 15.0  # today's weekly pace


def test_valid_planned_weeks_set_the_timeline_and_survive_normalising():
    out = pws._normalize_pricing_model(m380(weeks=[(0, 4), (4, 12), (10, 19), (12, 26.5)], safe=(0,)), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    assert out.timeline_weeks == 27 and [(m.start_week, m.end_week) for m in out.milestones][3] == (12, 26.5)
    assert out.milestones[0].blackout_safe is True
    partial = m380(weeks=[(0, 4), (4, 12), (10, 19), (12, 26.5)])
    partial.milestones[1].end_week = None
    assert pws._normalize_pricing_model(partial, 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours).timeline_weeks == 26  # ceil(380 / 15): derived


def test_assumed_start_is_a_week_on_then_monday():
    assert pws.assumed_start(date(2026, 10, 27)) == date(2026, 11, 9)   # Tue -> Tue Nov 3 -> Mon Nov 9
    assert pws.assumed_start(date(2026, 10, 26)) == date(2026, 11, 2)   # a Monday stays a Monday


def test_explicit_pace_is_only_what_the_owner_set():
    assert pws.explicit_pace(ProposalWriterRequest()) is None and pws.explicit_pace(None) is None
    assert pws.explicit_pace(ProposalWriterRequest(adversarial_constraints="Work 20 hours per week.")) == 20.0
    assert pws.explicit_pace(ProposalWriterRequest(weekly_hours=25, adversarial_constraints="20 h a week")) == 25.0


def reply(model: PricingCostModel) -> str:
    return model.model_dump_json()


def run_validated(first: str, second: str, check, monkeypatch):
    corrections = []
    monkeypatch.setattr(pws.llm_tasks, "follow_up", lambda *a, **k: corrections.append(a[-1]) or second)
    task = llm_tasks.TaskSpec("pricing", llm_tasks.Persona("R", "G", "B"), "Price it.", "JSON.")
    model, _text = pws._validated_pricing("proposal-pricing", task, {"pricing": first}, timeout=5, checks=check)
    return model, corrections


def test_a_blackout_overlap_triggers_exactly_one_correction(monkeypatch):
    clash = m380(weeks=[(0, 4), (4, 12), (12, 20), (18, 27)])  # Booking engine runs through the Feb 16-27 freeze
    model, corrections = run_validated(reply(clash), reply(m380(weeks=GOOD_WEEKS)), checks(), monkeypatch)
    assert len(corrections) == 1 and "milestone 2 (Booking engine)" in corrections[0] and "inside the Freeze" in corrections[0]
    assert [m.end_week for m in model.milestones] == [4, 16, 22.7, 27]


def test_a_blackout_safe_milestone_may_run_in_the_freeze(monkeypatch):
    clash = m380(weeks=[(0, 4), (4, 12), (12, 20), (18, 27)], safe=(1,))
    _model, corrections = run_validated(reply(clash), "unused", checks(), monkeypatch)
    assert corrections == []


def test_a_plan_shorter_than_its_hours_triggers_exactly_one_correction(monkeypatch):
    short = m380(weeks=[(0, 4), (8, 12), (12, 16), (16, 20)])
    _model, corrections = run_validated(reply(short), reply(m380(weeks=GOOD_WEEKS)), checks(blackouts=()), monkeypatch)
    assert len(corrections) == 1 and "380 hours at 15 hrs/week take at least 26 weeks" in corrections[0]


def test_start_not_before_end_is_a_problem_but_missing_weeks_are_not():
    bad = json.loads(reply(m380(weeks=[(0, 4), (6, 6), (12, 20), (18, 27)])))
    assert any("milestone 2 weeks must satisfy 0 <= start_week < end_week" in p for p in pws._unpriced_figures(bad, checks(blackouts=())))
    assert pws._unpriced_figures(json.loads(reply(m380())), checks()) == []  # no weeks: the derived schedule is used


def test_client_dates_from_the_reply_fill_the_checks_but_request_fields_win():
    dated = json.loads(reply(m380(weeks=[(0, 4), (4, 12), (12, 20), (18, 27)])))
    dated["client_dates"] = {"start_date": "2026-01-05", "target_date": None, "target_milestone": None,
                             "blackouts": [{"start": "2026-02-16", "end": "2026-02-27", "label": "Freeze"}]}
    assert any("inside the Freeze" in p for p in pws._unpriced_figures(dated, checks(start_date=None, blackouts=())))
    later = DateRange(start=date(2026, 9, 1), end=date(2026, 9, 4), label="Blackout")
    assert not any("inside" in p for p in pws._unpriced_figures(dated, checks(blackouts=(later,))))  # the request's blackouts win


def test_a_second_bad_plan_falls_back_to_derived_weeks(monkeypatch):
    """Spec §4.4 item 2 / §8 risk 9: one follow-up at most, then the derived schedule; the write never fails on weeks."""
    from app.services.engagement import from_pricing_model
    clash = m380(weeks=[(0, 4), (4, 12), (12, 20), (18, 27)])  # both replies run Booking engine through the Freeze
    model, corrections = run_validated(reply(clash), reply(clash), checks(), monkeypatch)
    assert len(corrections) == 1 and pws.PLANNED_WEEKS_PROBLEM in corrections[0]
    assert all((m.start_week, m.end_week, m.blackout_safe) == (None, None, False) for m in model.milestones)
    assert model.total_budget == 66500 and from_pricing_model(model, None).phase_basis == "derived"
    assert all(p.startswith(pws.SOFT_PRICING_PROBLEMS) for p in pws._unpriced_figures(json.loads(reply(clash)), checks()))


def test_a_subscription_is_checked_at_the_pace_its_fee_buys():
    """24's shape: 780 h, $22,750/month at $175 buys 30 h/week, so weeks ending at 26 are no pace problem (15 h/week would
    demand 52)."""
    from types import SimpleNamespace
    sub_prop = SimpleNamespace(pricing_method="subscription", campaign_ids_json="[]", payment_terms=None, upwork_safe=False, notes=None)
    request = ProposalWriterRequest(pricing_method="subscription")
    sub_checks = pws._pricing_checks(request, sub_prop, pace=pws._check_pace(request, sub_prop, HOYACK_SETTINGS.commercial))
    assert sub_checks.pace is None and sub_checks.method == "subscription"
    ms = [dict(milestone=n, scope=n, hours=390, estimate=68250, start_week=s, end_week=e) for n, (s, e) in
          (("Platform", (0, 13)), ("Operations", (13, 26)))]
    sub = PricingCostModel(billing_rate=175, recommended_weekly_hours=30, weekly_burn=5250, timeline_weeks=26, total_hours=780,
                           total_budget=136500, milestones=ms, monthly_fee=22750, term_months=6)
    assert not any("take at least" in p for p in pws._unpriced_figures(json.loads(reply(sub)), sub_checks))
    line = pws._pace_line(request, sub_prop, HOYACK_SETTINGS.commercial)
    assert "15 hours/week" not in line and "monthly fee" in line
    assert pws._pace_line(ProposalWriterRequest(), None, HOYACK_SETTINGS.commercial) == "Opening delivery pace: 15 hours/week (fixed by the app)."


def test_22s_late_milestone_prints_the_faster_option():
    model = pws._normalize_pricing_model(m380(), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    option = pws.faster_option(model, start=JAN5, target_date=APR1, target_milestone="3", pace=15, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert option == FasterOption(weekly_hours=23, weeks=17, end_date=date(2026, 4, 1), meets=APR1)
    dated = pws._apply_calendar(model, ProposalWriterRequest(start_date=JAN5, target_date=APR1, target_milestone="3"), today=date(2026, 10, 27), max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert "| Faster option | 23 hrs/week ($4,025/week), 17 weeks, meets Wed Apr 1 |" in pws._render_pricing_model_markdown(dated, HOURLY_SENTENCE)
    assert dated.recommended_weekly_hours == 15 and dated.total_budget == 66500  # the price and the opening pace never change


def test_the_faster_plan_meets_the_date_with_the_waits_kept():
    model = pws._normalize_pricing_model(m380(weeks=[(0, 4), (6, 14), (12, 21), (18, 27)]), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    option = pws.faster_option(model, start=JAN5, target_date=APR1, target_milestone="Direct booking", pace=15, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    hours_due = 280
    wait = max(0.0, 21 - hours_due / 15)
    from app.services.engine_runs.calendar import end_date
    from decimal import Decimal
    assert option.weekly_hours <= HOYACK_SETTINGS.commercial.max_pace_hours
    assert end_date(JAN5, Decimal(str(hours_due / option.weekly_hours + wait))) <= APR1 and option.end_date <= APR1


def test_a_met_date_prints_no_faster_option():
    model = pws._normalize_pricing_model(m380(), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    assert pws.faster_option(model, start=JAN5, target_date=date(2026, 6, 30), target_milestone="3", pace=15, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours) is None
    dated = pws._apply_calendar(model, ProposalWriterRequest(start_date=JAN5, target_date=date(2026, 6, 30), target_milestone="3"), today=date(2026, 10, 27), max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert dated.faster_option is None and "Faster option" not in pws._render_pricing_model_markdown(dated, HOURLY_SENTENCE)


def test_target_before_start_needs_reduced_phase():
    model = pws._normalize_pricing_model(m380(), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    option = pws.faster_option(model, start=JAN5, target_date=date(2026, 1, 1), target_milestone=None, pace=15, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert option == FasterOption(weekly_hours=None, weeks=None, end_date=None, meets=date(2026, 1, 1))
    dated = model.model_copy(update={"faster_option": option})
    assert "| Faster option | Your Thu Jan 1 date needs a reduced first phase |" in pws._render_pricing_model_markdown(dated, HOURLY_SENTENCE)


def test_a_due_milestone_above_40_hours_a_week_needs_reduced_phase():
    model = pws._normalize_pricing_model(m380(), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    option = pws.faster_option(model, start=JAN5, target_date=date(2026, 2, 2), target_milestone="3", pace=15, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)  # 280 h in 4.2 weeks
    assert option.weekly_hours is None and option.meets == date(2026, 2, 2)


def test_unmatched_target_milestone_uses_last():
    model = pws._normalize_pricing_model(m380(), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    june1 = date(2026, 6, 1)
    unmatched = pws.faster_option(model, start=JAN5, target_date=june1, target_milestone="Data warehouse", pace=15, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert unmatched == pws.faster_option(model, start=JAN5, target_date=june1, target_milestone=None, pace=15, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert (unmatched.weekly_hours, unmatched.weeks, unmatched.end_date) == (19, 20, date(2026, 5, 22))


def test_assumed_start_prints_to_be_confirmed_and_request_dates_beat_the_replys():
    model = pws._normalize_pricing_model(m380(client_dates=ClientDates(target_date=date(2027, 6, 30))), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours)
    dated = pws._apply_calendar(model, ProposalWriterRequest(), today=date(2026, 10, 27), max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert (dated.start_date, dated.start_date_assumed) == (date(2026, 11, 9), True)
    assert "| Assumed start | Mon Nov 9 (to be confirmed) |" in pws._render_pricing_model_markdown(dated, HOURLY_SENTENCE)
    given = pws._apply_calendar(model, ProposalWriterRequest(start_date=JAN5, blackouts=[FREEZE]), today=date(2026, 10, 27), max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert (given.start_date, given.start_date_assumed, given.blackouts) == (JAN5, False, [FREEZE])
    assert "Assumed start" not in pws._render_pricing_model_markdown(given, HOURLY_SENTENCE)
    assert pws._apply_calendar(m380(), None, today=date(2026, 10, 27), max_pace=HOYACK_SETTINGS.commercial.max_pace_hours).start_date is None  # no target, no blackouts: no start


def test_blackouts_without_a_target_store_the_assumed_start_and_draw_a_band():
    """Bid 12's R5 shape: blackouts, no start, no target. The stored start is the one the checks used, so the Gantt draws the
    band and Pricing prints the start."""
    from app.services.engagement import from_pricing_model
    today = date(2026, 10, 27)
    xmas = DateRange(start=date(2026, 12, 21), end=date(2027, 1, 1), label="Freeze")
    dated = pws._apply_calendar(pws._normalize_pricing_model(m380(), 175, pace=15, default_pace=HOYACK_SETTINGS.commercial.weekly_pace_hours), ProposalWriterRequest(blackouts=[xmas]), today=today, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert (dated.start_date, dated.start_date_assumed) == (pws.assumed_start(today), True)
    assert "| Assumed start | Mon Nov 9 (to be confirmed) |" in pws._render_pricing_model_markdown(dated, HOURLY_SENTENCE)
    assert len(from_pricing_model(dated, None).bands) == 1
    assert pws._pricing_checks(ProposalWriterRequest(blackouts=[xmas]), None).start_date is None  # F3: no assumed override of extracted dates


@pytest.mark.parametrize('window', [FREEZE, DateRange(start=FREEZE.start, end=FREEZE.start, label='Freeze')])
def test_blackout_first_working_day_matches_chart_bounds(window):
    from app.services.engagement import blackout_week_bounds, from_pricing_model
    lo, hi = blackout_week_bounds(JAN5, window)
    model = m380(weeks=[(lo, lo + .2), (8, 16), (16, 23), (23, 31)])
    problems = pws._unpriced_figures(json.loads(reply(model)), checks(blackouts=(window,)))
    assert any('milestone 1 (Discovery)' in p and 'inside the Freeze' in p for p in problems)
    dated = model.model_copy(update={'start_date': JAN5, 'blackouts': [window]})
    band, = from_pricing_model(dated, None).bands
    assert (band.start_week, band.end_week) == (lo, hi)


@pytest.mark.parametrize('over', [{'target_date': APR1}, {'blackouts': [FREEZE]}])
def test_extracted_start_beats_assumed_start_with_request_target_or_blackout(over):
    request = ProposalWriterRequest(**over)
    model = m380(weeks=[(0, 4), (4, 12), (12, 20), (18, 27)], client_dates=ClientDates(start_date=JAN5, blackouts=[FREEZE]))
    check = pws._pricing_checks(request, None, pace=15, today=date(2026, 10, 27))
    assert check.start_date is None
    assert any('inside the Freeze' in p for p in pws._unpriced_figures(json.loads(reply(model)), check))
    dated = pws._apply_calendar(model, request, today=date(2026, 10, 27), max_pace=HOYACK_SETTINGS.commercial.max_pace_hours)
    assert (dated.start_date, dated.start_date_assumed) == (JAN5, False)


def test_assumed_checks_keep_the_captured_reference_day(monkeypatch):
    reference = date(2026, 10, 27)
    window = DateRange(start=date(2026, 11, 9), end=date(2026, 11, 9))
    request = ProposalWriterRequest(blackouts=[window])
    check = pws._pricing_checks(request, None, pace=15, today=reference)
    class LaterDate(date):
        @classmethod
        def today(cls):
            raise AssertionError('the reference day was already captured')
    monkeypatch.setattr(pws, 'date', LaterDate)
    model = m380(weeks=[(0, .2), (1, 9), (9, 18), (18, 26)])
    assert any('inside the Blackout' in p for p in pws._unpriced_figures(json.loads(reply(model)), check))
    assert pws._apply_calendar(model, request, today=reference, max_pace=HOYACK_SETTINGS.commercial.max_pace_hours).start_date == date(2026, 11, 9)


def test_first_soft_bad_plan_loses_weeks_when_retry_is_hard_invalid(monkeypatch):
    clash = m380(weeks=[(0, 4), (4, 12), (12, 20), (18, 27)])
    model, corrections = run_validated(reply(clash), '{}', checks(), monkeypatch)
    assert len(corrections) == 1
    assert all(m.start_week is None and m.end_week is None and not m.blackout_safe for m in model.milestones)


def test_finalization_normalizes_subscription_money_before_pace(db_session):
    from tests.test_payment_terms import finalize, seed, model_sub
    skewed = model_sub(milestones=[dict(milestone='Platform', scope='p', hours=400, estimate=1), dict(milestone='Ops', scope='o', hours=400, estimate=1)])
    draft = finalize(db_session, seed(db_session), skewed, method='subscription')
    model = draft.pricing_model
    assert model.monthly_fee == 23333.33 and model.total_budget == 140000
    assert model.recommended_weekly_hours == round(model.monthly_fee * 12 / 52 / model.billing_rate, 2)
    assert model.weekly_burn == round(model.recommended_weekly_hours * model.billing_rate, 2)
    explicit = finalize(db_session, seed(db_session), skewed, method='subscription', weekly_hours=20)
    assert explicit.pricing_model.recommended_weekly_hours == 20 and explicit.pricing_model.weekly_burn == 3500


@pytest.mark.parametrize('weekly_hours', [None, 20])
def test_regeneration_keeps_final_fee_pace_calendar_and_terms_coherent(db_session, monkeypatch, weekly_hours):
    from types import SimpleNamespace
    from uuid import uuid4
    from tests.test_exhibits_writer import FAKE_LLM, seed, writer_draft
    from tests.test_payment_terms import model_sub
    from app.services.engagement import from_pricing_model

    proposal = seed(db_session)
    proposal.pricing_method, proposal.billing_rate_override = 'subscription', 175
    db_session.add(proposal)
    db_session.commit()
    skewed = model_sub(milestones=[dict(milestone=n, scope=n, hours=400, estimate=1) for n in ('Platform', 'Ops')],
                       client_dates=ClientDates(start_date=JAN5))
    seen = []
    class WriteDate(date):
        @classmethod
        def today(cls):
            seen.append('reference')
            assert seen == ['reference']
            return date(2026, 10, 27)
    monkeypatch.setattr(pws, 'date', WriteDate)
    def pricing(*args, today, **kwargs):
        assert today == date(2026, 10, 27)
        return skewed
    monkeypatch.setattr(pws, '_run_pricing_modeler', pricing)
    monkeypatch.setattr(pws, '_resolve_llm_config', lambda *a, **kw: FAKE_LLM)
    run = pws._regenerate_pricing_section(db_session, proposal.id, writer_draft(), SimpleNamespace(id=uuid4(), input_json="{}"),
                                         ProposalWriterRequest(target_date=APR1, target_milestone='1', weekly_hours=weekly_hours), "Plan it again.")
    model = PricingCostModel.model_validate(json.loads(run.output_json)['pricing_model'])
    assert model.monthly_fee == 23333.33 and model.total_budget == 140000
    assert model.recommended_weekly_hours == (weekly_hours or 30.77)
    assert model.weekly_burn == round(model.recommended_weekly_hours * model.billing_rate, 2)
    assert (model.start_date, model.start_date_assumed) == (JAN5, False)
    assert (model.faster_option.weekly_hours, model.faster_option.weeks) == (32, 25)
    assert model.payment_terms.monthly_amount == model.monthly_fee
    schedule = from_pricing_model(model, model.payment_terms)
    assert sum(row.amount for row in schedule.invoices) == 140000


@pytest.mark.parametrize('fee,rate', [(-1, 175), (22750, -175), (0, 175), (22750, 0)])
def test_subscription_pace_requires_a_positive_fee_and_rate(fee, rate):
    assert pws.opening_pace(ProposalWriterRequest(), m380(monthly_fee=fee, billing_rate=rate), HOYACK_SETTINGS.commercial) == 15


def test_skewed_subscription_weeks_are_checked_at_final_fee_pace(monkeypatch, db_session):
    from tests.test_payment_terms import finalize, seed
    from app.services.engagement import from_pricing_model

    skewed = m380(weeks=[(0, 4), (4, 10), (10, 15), (15, 20)],
                  monthly_fee=22750, term_months=6, total_budget=136500)
    check = checks(method='subscription', pace=None, blackouts=())
    _model, _text, problems = pws._priced_cost_model(reply(skewed), check)
    assert any('380 hours at 14.62 hrs/week take at least 26 weeks' in p for p in problems)
    model, corrections = run_validated(reply(skewed), reply(skewed), check, monkeypatch)
    assert len(corrections) == 1
    assert all(m.start_week is None and m.end_week is None for m in model.milestones)
    draft = finalize(db_session, seed(db_session), model, method='subscription',
                     start_date=JAN5, target_date=date(2026, 6, 1))
    final = draft.pricing_model
    assert (final.total_budget, final.monthly_fee, final.recommended_weekly_hours, final.timeline_weeks) == (66500, 11083.33, 14.62, 26)
    assert final.timeline_weeks >= math.ceil(final.total_hours / final.recommended_weekly_hours)
    assert from_pricing_model(final, final.payment_terms).phase_basis == 'derived'
    assert final.faster_option.weekly_hours == 19 and final.faster_option.end_date <= date(2026, 6, 1)


def test_direct_finalization_drops_spans_invalidated_by_normalized_subscription_fee(db_session):
    from tests.test_payment_terms import finalize, seed
    skewed = m380(weeks=[(0, 4), (4, 10), (10, 15), (15, 20)],
                  monthly_fee=22750, term_months=6, total_budget=136500)
    final = finalize(db_session, seed(db_session), skewed, method='subscription').pricing_model
    assert final.timeline_weeks == 26
    assert all(m.start_week is None and m.end_week is None for m in final.milestones)
