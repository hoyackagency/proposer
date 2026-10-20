from datetime import date

import pytest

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
    assert s.invoices[-1].label.startswith("Month")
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
