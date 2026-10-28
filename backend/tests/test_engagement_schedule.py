from datetime import date

import pytest

from app.schemas.proposal_writer import DateRange
from app.services.charts import data as chart_data
from app.services.engagement import Band, blackout_week_bounds, planned_weeks_valid

from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate
from app.services.engagement import WEEKS_PER_MONTH, from_offer_view, from_pricing_model, is_trivial_for_charts
from tests.engine_run_fixtures import offer_view

KINDS = ["deposit_monthly", "net", "substantial_completion", "upwork_escrow"]


def milestone(name, hours=80, estimate=12000):
    return PricingMilestoneEstimate(milestone=name, scope=name, hours=hours, estimate=estimate)


def model(**over):
    base = dict(billing_rate=150, recommended_weekly_hours=20, weekly_burn=3000, timeline_weeks=12, total_hours=240,
                total_budget=36000, milestones=[milestone("M1"), milestone("M2"), milestone("M3")])
    return PricingCostModel(**{**base, **over})


def terms(kind, advance=20):
    return PaymentTerms(type=kind, advance_percent=advance)


def test_phases_end_at_timeline_weeks():
    s = from_pricing_model(model(), None)
    assert s.phases[-1].end == 12 and s.phases[0].begin == 0 and s.basis == "model"


def test_phases_back_to_back():
    s = from_pricing_model(model(), None)
    assert all(a.end == b.begin for a, b in zip(s.phases, s.phases[1:]))


@pytest.mark.parametrize("kind", KINDS)
def test_invoices_sum_to_total(kind):
    s = from_pricing_model(model(), terms(kind))
    assert s.invoices[-1].cumulative == 36000
    assert sum(i.amount for i in s.invoices) == pytest.approx(36000, abs=0.005)


@pytest.mark.parametrize("kind", KINDS)
def test_cumulative_monotone(kind):
    s = from_pricing_model(model(), terms(kind))
    cumulative = [i.cumulative for i in s.invoices]
    assert cumulative == sorted(cumulative) and all(i.amount >= 0 for i in s.invoices)


def test_deposit_monthly_six_weeks():
    s = from_pricing_model(model(timeline_weeks=6), terms("deposit_monthly"))
    assert [i.label for i in s.invoices] == ["Deposit", "Month 1", "Final"]
    assert s.invoices[-1].week == 6 and s.invoices[1].week == pytest.approx(WEEKS_PER_MONTH)
    assert s.invoices[0].amount == 7200


def test_upwork_escrow_has_no_deposit_row():
    s = from_pricing_model(model(), terms("upwork_escrow"))
    assert "Deposit" not in [i.label for i in s.invoices] and len(s.invoices) == 2 * len(s.phases)
    assert s.invoices[0].label == "M1 advance" and s.invoices[0].week == 0 and s.invoices[0].amount == 2400


def test_net_milestone_invoices_at_phase_ends():
    s = from_pricing_model(model(), terms("net"))
    assert s.invoices[0].label == "Deposit"
    for invoice, phase in zip(s.invoices[1:], s.phases):
        assert invoice.week == phase.end and invoice.label == f"{phase.id} acceptance"
        assert invoice.amount == pytest.approx(12000 - 7200 / 3, abs=0.005)


def test_substantial_completion_two_rows():
    s = from_pricing_model(model(), terms("substantial_completion"))
    assert [(i.label, i.week) for i in s.invoices] == [("Deposit", 0), ("Substantial completion", 12)]


def test_zero_advance_has_no_deposit():
    for kind in ("deposit_monthly", "net", "substantial_completion", "upwork_escrow"):
        s = from_pricing_model(model(), terms(kind, 0))
        assert "Deposit" not in [i.label for i in s.invoices]
        assert s.invoices[-1].cumulative == 36000


def test_no_terms_means_no_invoices():
    assert from_pricing_model(model(), None).invoices == []


def test_invoices_end_at_total_budget_when_milestones_disagree():
    ms = [milestone("M1", estimate=12000), milestone("M2", estimate=12000), milestone("M3", estimate=11999.50)]
    for kind in KINDS:
        assert from_pricing_model(model(milestones=ms), terms(kind)).invoices[-1].cumulative == 36000


@pytest.mark.parametrize("bad", [dict(total_hours=0), dict(total_budget=0), dict(milestones=[])])
def test_degenerate_returns_none(bad):
    assert from_pricing_model(model(**bad), None) is None


def test_trivial_for_charts():
    assert is_trivial_for_charts(from_pricing_model(model(milestones=[milestone("M1")]), None))
    assert is_trivial_for_charts(from_pricing_model(model(timeline_weeks=1), None))
    assert not is_trivial_for_charts(from_pricing_model(model(), None))


@pytest.mark.parametrize("count", [1, 2, 40])
@pytest.mark.parametrize("weeks", [0, 1, 2, 52])
@pytest.mark.parametrize("hours", [0, 0.5, 1000])
@pytest.mark.parametrize("kind", [None, *KINDS])
def test_never_raises_on_valid_models(count, weeks, hours, kind):
    ms = [milestone(f"M{i}", hours=hours, estimate=hours * 150) for i in range(count)]
    m = model(milestones=ms, timeline_weeks=weeks, total_hours=hours * count, total_budget=hours * count * 150)
    s = from_pricing_model(m, terms(kind) if kind else None)
    if s is not None and s.invoices:
        assert s.invoices[-1].cumulative == pytest.approx(s.total_price, abs=0.005)


def test_from_offer_view_advance_at_each_milestone_start():
    view = offer_view()
    view = view.model_copy(update={
        "milestones": [{"id": "M1", "hours": "100"}, {"id": "M2", "hours": "50"}],
        "milestone_dates": [{"id": "M1", "end_date": "2027-01-13"}, {"id": "M2", "end_date": "2027-02-10"}],
        "row": {**view.row, "fee": "15000.00", "end_date": "2027-02-10", "milestone_amounts": {"M1": "10000", "M2": "5000"},
                "invoices": [{"milestone": "M1", "advance": "2000", "balance": "8000"},
                             {"milestone": "M2", "advance": "1000", "balance": "4000"}]},
    })
    s = from_offer_view(view, None)
    by_label = {i.label: i for i in s.invoices}
    assert by_label["M1 advance"].date == date.fromisoformat(view.start_date)
    assert by_label["M2 advance"].date == date(2027, 1, 13)
    assert by_label["M1 balance"].date == date(2027, 1, 13) and by_label["M2 balance"].date == date(2027, 2, 10)
    assert s.invoices[-1].cumulative == 15000
    assert [p.end_date for p in s.phases] == [date(2027, 1, 13), date(2027, 2, 10)]
    assert s.phases[1].begin_date == date(2027, 1, 13) and s.phases[0].price == 10000


def test_from_offer_view_totals():
    view = offer_view().model_copy(update={"target_date": "2027-06-01"})
    s = from_offer_view(view, terms("upwork_escrow"))
    assert s.total_price == float(view.row["fee"]) and s.total_hours == float(view.hours["P70"])
    assert s.basis == "engine" and s.target_date == date(2027, 6, 1)
    assert s.invoices[-1].cumulative == s.total_price and len(s.phases) == 3
    assert s.start_date == date.fromisoformat(view.start_date) and s.terms.type == "upwork_escrow"


def _assert_clean(s):
    assert all(i.amount > 0 for i in s.invoices)
    cumulative = [i.cumulative for i in s.invoices]
    assert all(a < b for a, b in zip(cumulative, cumulative[1:]))
    assert cumulative[-1] == s.total_price


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("advance", [0, 20, 50, 100])
@pytest.mark.parametrize("weeks", [4, 6, 13, 26, 52])
@pytest.mark.parametrize("burn,total", [(1875.37, 5625.0), (3000.0, 15999.20), (777.77, 36000.0), (123.45, 999.99)])
def test_invoices_always_positive_and_exact(kind, advance, weeks, burn, total):
    ms = [milestone(f"M{i}", hours=40 + i, estimate=round(total / 3 * (0.9 + 0.1 * i), 2)) for i in range(3)]
    s = from_pricing_model(model(milestones=ms, timeline_weeks=weeks, weekly_burn=burn, total_budget=total), terms(kind, advance))
    _assert_clean(s)


def test_monthly_budget_exhausted_before_final_has_no_negative_final():
    s = from_pricing_model(model(total_budget=5625, weekly_burn=1875.37 / 4.345 * 4.345, timeline_weeks=26), terms("deposit_monthly"))
    _assert_clean(s)
    assert (s.invoices[-1].label, s.invoices[-1].week) == ("Final", 26)
    s = from_pricing_model(model(total_budget=15999.20, weekly_burn=3000, timeline_weeks=52), terms("deposit_monthly"))
    _assert_clean(s)


@pytest.mark.parametrize("kind", ["net", "upwork_escrow"])
@pytest.mark.parametrize("advance", [0, 20, 100])
@pytest.mark.parametrize("factor", [1.1, 0.9])
def test_milestone_prices_off_total_are_allocated(kind, advance, factor):
    ms = [milestone(f"M{i}", estimate=round(12000 * factor, 2)) for i in range(3)]
    s = from_pricing_model(model(milestones=ms), terms(kind, advance))
    _assert_clean(s)
    assert [p.price for p in s.phases] == [round(12000 * factor, 2)] * 3


def test_engine_milestone_without_invoice_entry_is_degenerate():
    view = offer_view()
    view = view.model_copy(update={"row": {**view.row, "invoices": view.row["invoices"][:-1]}})
    assert from_offer_view(view, None) is None


def test_engine_offer_view_is_clean():
    _assert_clean(from_offer_view(offer_view(), None))


# Alder Peak (bid 20): the text's weeks 1-1, 2-6, 5-14, 3-15 and 10-16; week n runs from n - 1 to n weeks after kickoff.
ALDER_WEEKS = [(0, 1), (1, 6), (4, 14), (2, 15), (9, 16)]
ALDER_HOURS = (20, 60, 120, 80, 60)
START = date(2027, 1, 4)  # a Monday
BLACKOUT = DateRange(start=date(2027, 2, 5), end=date(2027, 2, 19))  # 23's Feb 5-19 blackout


def alder(weeks=tuple(ALDER_WEEKS), **over):
    ms = [PricingMilestoneEstimate(milestone=f"M{i + 1}", scope="s", hours=h, estimate=h * 150,
                                   **({} if w is None else {"start_week": w[0], "end_week": w[1]}))
          for i, (h, w) in enumerate(zip(ALDER_HOURS, weeks))]
    return model(**{"milestones": ms, "total_hours": 340, "total_budget": 51000, "timeline_weeks": 17, **over})


def test_planned_weeks_draw_alders_overlaps():
    assert planned_weeks_valid(alder())
    s = from_pricing_model(alder(), None)
    assert s.phase_basis == "planned"
    assert [(p.begin, p.end) for p in s.phases] == ALDER_WEEKS
    assert s.timeline_weeks == 16  # max(end_week), not the model's 17


@pytest.mark.parametrize("bad", [None, "start_only", (6, 6), (7, 5), (-1, 3), (float("nan"), 3)])
def test_partial_planned_weeks_fall_back_to_derived(bad):
    """Review Focus 2: one milestone missing a week, start >= end, a negative or non-finite week: end to end, and the chart and
    the invoice table still build."""
    weeks = list(ALDER_WEEKS)
    weeks[2] = None if bad in (None, "start_only") else bad
    broken = alder(weeks=weeks)
    if bad == "start_only":
        ms = list(broken.milestones)
        ms[2] = ms[2].model_copy(update={"start_week": 4})
        broken = broken.model_copy(update={"milestones": ms})
    assert not planned_weeks_valid(broken)
    s = from_pricing_model(broken, terms("net"))
    assert s.phase_basis == "derived" and s.timeline_weeks == 17
    assert s.phases[0].begin == 0 and all(a.end == b.begin for a, b in zip(s.phases, s.phases[1:]))
    assert chart_data.phases_spec(s)["bars"][-1]["end"] == 17  # the chart still builds
    assert s.invoices[-1].cumulative == 51000 and [i.week for i in s.invoices] == sorted(i.week for i in s.invoices)


@pytest.mark.parametrize("kind", KINDS)
def test_planned_invoices_stay_week_sorted(kind):
    s = from_pricing_model(alder(), terms(kind))
    assert [i.week for i in s.invoices] == sorted(i.week for i in s.invoices)
    assert all(a.cumulative < b.cumulative for a, b in zip(s.invoices, s.invoices[1:]))
    assert s.invoices[-1].cumulative == 51000


def test_overlapping_escrow_rows_are_sorted_by_week():
    s = from_pricing_model(alder(), terms("upwork_escrow"))
    assert [i.label for i in s.invoices] == ["M1 advance", "M1 balance", "M2 advance", "M4 advance", "M3 advance", "M2 balance",
                                             "M5 advance", "M3 balance", "M4 balance", "M5 balance"]


def test_blackout_becomes_a_band_at_working_week_offsets():
    s = from_pricing_model(alder(start_date=START, blackouts=[BLACKOUT]), None)
    assert s.bands == (Band(4.8, 7.0, "Blackout"),)  # 24 working days before Feb 5, 35 through Feb 19
    derived = from_pricing_model(alder(weeks=[None] * 5, start_date=START, blackouts=[BLACKOUT]), None)
    assert derived.phase_basis == "derived" and derived.bands == (Band(4.8, 7.0, "Blackout"),)


def test_blackouts_without_start_date_draw_no_band():
    """Review Focus 2: no start date, a window wholly after the plan or before the start, or one with no working day: no band.
    A window running past the plan's end is clipped to it."""
    assert from_pricing_model(alder(blackouts=[BLACKOUT]), None).bands == ()
    after = DateRange(start=date(2027, 5, 15), end=date(2027, 9, 15), label="Freeze")  # 22's freeze, after a 16-week plan
    before = DateRange(start=date(2026, 12, 1), end=date(2026, 12, 20))
    weekend = DateRange(start=date(2027, 1, 9), end=date(2027, 1, 10))  # a Saturday and Sunday: no working day
    assert from_pricing_model(alder(start_date=START, blackouts=[after, before, weekend]), None).bands == ()
    tail = DateRange(start=date(2027, 4, 12), end=date(2027, 5, 28), label="Freeze")  # runs past the plan's end: clipped
    assert from_pricing_model(alder(start_date=START, blackouts=[tail]), None).bands == (Band(14.0, 16.0, "Freeze"),)


@pytest.mark.parametrize("day, expected", [(START, (0.0, 0.2)), (date(2027, 2, 5), (4.8, 5.0))])
def test_inclusive_single_day_blackout_keeps_the_first_working_day(day, expected):
    window = DateRange(start=day, end=day)
    assert blackout_week_bounds(START, window) == expected
    weeks = [expected, *ALDER_WEEKS[1:]]
    schedule = from_pricing_model(alder(weeks=weeks, start_date=START, blackouts=[window]), None)
    assert schedule.bands == (Band(*expected, "Blackout"),)
    # Task 14's half-open milestone overlap check catches work on the first day.
    begin, end = blackout_week_bounds(START, window)
    overlaps = lambda a, b: a < end and b > begin
    assert overlaps(schedule.phases[0].begin, schedule.phases[0].end)
    assert not overlaps(begin - 0.2, begin)
    assert not overlaps(end, end + 0.2)


def test_t_and_m_drawdown_ends_at_timeline_weeks_with_24s_numbers():
    ms = [milestone("Platform", hours=390, estimate=68250), milestone("Operations", hours=390, estimate=68250)]
    s = from_pricing_model(model(milestones=ms, total_hours=780, total_budget=136500, weekly_burn=5250, timeline_weeks=26,
                                 recommended_weekly_hours=30), terms("deposit_monthly"))
    assert [(i.label, round(i.week, 3), i.amount) for i in s.invoices] == [
        ("Deposit", 0.0, 27300.0), ("Month 1", 4.345, 18249.0), ("Month 2", 8.69, 18249.0), ("Month 3", 13.035, 18249.0),
        ("Month 4", 17.38, 18249.0), ("Month 5", 21.725, 18249.0), ("Final", 26.0, 17955.0)]
    _assert_clean(s)


def test_monthly_ceiling_caps_every_month():
    ms = [milestone("Platform", hours=390, estimate=68250), milestone("Operations", hours=390, estimate=68250)]
    ceiling = PaymentTerms(type="deposit_monthly", advance_percent=0, monthly_ceiling=22800)
    s = from_pricing_model(model(milestones=ms, total_hours=780, total_budget=136500, weekly_burn=5250, timeline_weeks=26), ceiling)
    assert [i.amount for i in s.invoices] == [22800.0] * 5 + [22500.0]  # $22,811.25 a month uncapped; the excess moves to the last
    assert all(i.amount <= 22800 for i in s.invoices)
    _assert_clean(s)


def test_monthly_fee_gives_equal_rows_and_no_deposit():
    ms = [milestone("Platform", hours=390, estimate=68250), milestone("Operations", hours=390, estimate=68250)]
    fee = PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=22750, term_months=6)
    s = from_pricing_model(model(milestones=ms, total_hours=780, total_budget=136500, timeline_weeks=26), fee)
    assert [i.label for i in s.invoices] == [f"Month {n}" for n in range(1, 7)]
    assert [i.amount for i in s.invoices] == [22750.0] * 6
    assert [round(i.week, 3) for i in s.invoices] == [0.0, 4.345, 8.69, 13.035, 17.38, 21.725]
    _assert_clean(s)


def test_net_one_acceptance_invoice_per_milestone_after_the_deposit():
    s = from_pricing_model(model(), terms("net"))
    assert [(i.label, i.amount) for i in s.invoices] == [("Deposit", 7200.0), ("M1 acceptance", 9600.0),
                                                         ("M2 acceptance", 9600.0), ("M3 acceptance", 9600.0)]


def test_infeasible_explicit_monthly_ceiling_fails_actionably():
    with pytest.raises(ValueError, match=r"Monthly invoice ceiling.*cannot.*Raise.*ceiling.*reduce"):
        from_pricing_model(model(), PaymentTerms(type="deposit_monthly", advance_percent=0, monthly_ceiling=1000))


@pytest.mark.parametrize("amount,months,fields", [
    (5000, 6, {"monthly_fee": 6000, "term_months": 6}),
    (9000, 4, {"monthly_fee": 6000, "term_months": 6}),  # same total, different fee/term contract
    (6000, 5, {"monthly_fee": 6000, "term_months": 6}),
    (5000, 6, {}),  # an older model still has an authoritative total
])
def test_monthly_schedule_rejects_conflicting_terms_without_changing_money(amount, months, fields):
    priced = model(**fields)
    requested = PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=amount, term_months=months)
    before = (priced.model_dump(), requested.model_dump())
    with pytest.raises(ValueError, match="Monthly payment terms conflict.*Update"):
        from_pricing_model(priced, requested)
    assert (priced.model_dump(), requested.model_dump()) == before


def test_monthly_schedule_allows_cent_allocation_rounding():
    priced = model(billing_rate=175, total_hours=800, total_budget=140000, monthly_fee=23333.33, term_months=6,
                   milestones=[milestone("Platform", hours=400, estimate=70000), milestone("Operations", hours=400, estimate=70000)])
    requested = PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=23333.33, term_months=6)
    schedule = from_pricing_model(priced, requested)
    assert len(schedule.invoices) == 6 and schedule.invoices[0].week == 0
    assert {invoice.amount for invoice in schedule.invoices} == {23333.33, 23333.34}
    assert schedule.invoices[-1].cumulative == 140000
    assert sum(round(invoice.amount * 100) for invoice in schedule.invoices) == 14000000


def test_monthly_schedule_rejects_more_than_fee_rounding():
    requested = PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=6000.01, term_months=6)
    with pytest.raises(ValueError, match="Monthly payment terms conflict.*Update"):
        from_pricing_model(model(), requested)


def test_monthly_schedule_allows_either_adjacent_cent_at_a_rounding_tie():
    priced = model(total_budget=36000.03, monthly_fee=6000.01, term_months=6)
    requested = PaymentTerms(type="monthly_fee", advance_percent=0, monthly_amount=6000, term_months=6)
    schedule = from_pricing_model(priced, requested)
    assert {invoice.amount for invoice in schedule.invoices} == {6000, 6000.01}
    assert schedule.invoices[-1].cumulative == 36000.03
    assert sum(round(invoice.amount * 100) for invoice in schedule.invoices) == 3600003
