"""Margin, markup and rounding rules (specification 5; AC-05, AC-17, AC-22)."""
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.offer_templates.shared import RuleError
from app.offer_templates.shared.margins import as_percent, blended_margin, margin_of, price_from_margin, price_from_markup
from app.offer_templates.shared.rounding import RoundingPolicy, divide, round_money
from tests.offer_template_fixtures import refuses

WHOLE = RoundingPolicy(mode="whole")


def test_margin_and_markup_prices() -> None:  # AC-05
    assert price_from_margin(D("1000"), D("0.5")) == D("2000") and str(price_from_margin(D("1000"), D("0.5"))) == "2000"
    assert price_from_markup(D("1000"), D("0.5")) == D("1500")
    assert price_from_margin(D("3555"), D("0.5")) == D("7110")           # specification 6.3
    assert as_percent(margin_of(D("7110"), D("4880"))) == D("31.36")      # 60 labor hours at the same price
    assert price_from_margin(D("0"), D("0.5")) == D("0")


def test_blended_margin_comes_from_totals_never_an_average() -> None:  # AC-05
    lines = [(D("2000"), D("1000")), (D("100"), D("90"))]
    assert [margin_of(revenue, cost) for revenue, cost in lines] == [D("0.5"), D("0.1")]
    assert blended_margin(lines) == margin_of(D("2100"), D("1090"))
    assert as_percent(blended_margin(lines)) == D("48.10") != as_percent(D("0.3"))
    assert blended_margin([(D("100"), None), (D("50"), D("10"))]) is None   # a missing cost is never invented
    assert blended_margin([]) is None


def test_zero_revenue_margin_is_undefined_and_a_loss_is_negative() -> None:
    assert margin_of(D("0"), D("25")) is None
    assert margin_of(D("100"), D("125")) == D("-0.25")


def test_invalid_margins_and_amounts_are_refused() -> None:  # AC-17
    for bad in (D("1"), D("1.5"), D("-0.01")):
        with refuses("margin_out_of_range"):
            price_from_margin(D("1000"), bad)
    with refuses("markup_negative"):
        price_from_markup(D("1000"), D("-0.1"))
    with refuses("negative_amount"):
        price_from_margin(D("-1"), D("0.5"))
    with refuses("negative_amount"):
        margin_of(D("-1"), D("0"))
    with refuses("division_by_zero"):
        divide(D(1), D(0))
    with pytest.raises(RuleError) as caught:  # the text may reach a customer through an Issue
        price_from_margin(D("1234.56"), D("1.5"))
    assert "1234.56" not in str(caught.value) and "1.5" not in str(caught.value)


def test_margin_inverts_price_over_a_range() -> None:
    for cost in range(1, 2000, 37):
        assert price_from_margin(D(cost), D(0)) == D(cost)
        assert price_from_markup(D(cost), D(1)) == price_from_margin(D(cost), D("0.5"))
        for percent in range(0, 100, 3):
            margin = D(percent) / 100
            assert abs(margin_of(price_from_margin(D(cost), margin), D(cost)) - margin) <= D("1E-24")


def test_rounding_is_half_up_at_the_displayed_line_only() -> None:  # AC-22
    assert str(round_money(D("7110"))) == "7110.00" and round_money(D("14.285")) == D("14.29")
    assert str(round_money(D("14.5"), WHOLE)) == "15" and round_money(D("2.5"), WHOLE) == D("3")
    assert round_money(D("-14.5"), WHOLE) == D("-15")
    assert str(round_money(D("-0.4"), WHOLE)) == "0" and str(round_money(D("-0.004"))) == "0.00"   # no negative zero
    unit = price_from_margin(D("10"), D("0.3"))
    assert unit == D("14.28571428571428571428571429")            # the intermediate keeps 28 digits
    assert round_money(3 * unit) == D("42.86") and 3 * round_money(unit) == D("42.87")
    assert divide(D("1050"), D("60")) == D("17.5") and str(divide(D("1000"), D("0.5"))) == "2000"
    with pytest.raises(ValidationError):
        RoundingPolicy().mode = "whole"


def test_a_number_too_large_or_not_finite_is_a_rule_error_never_an_arithmetic_error() -> None:
    for call in (lambda: round_money(D("1E+26")), lambda: round_money(D("1E+30"), WHOLE), lambda: round_money(D("Infinity")),
                 lambda: round_money(D("NaN"), WHOLE), lambda: divide(D("1E+40"), D(1)), lambda: divide(D("NaN"), D(1)),
                 lambda: divide(D(1), D("Infinity")), lambda: as_percent(D("1E+30")),
                 lambda: divide(D("1E+999999"), D("0.1")), lambda: as_percent(D("1E+999999"))):  # decimal.Overflow inside
        with refuses("number_out_of_range"):
            call()
    assert round_money(D("1E+25")) == D("1E+25")


def test_margin_functions_refuse_non_finite_and_huge_numbers() -> None:
    nan, inf, huge = D("NaN"), D("Infinity"), D("1E+999999")
    for call in (lambda: price_from_margin(nan, D("0.5")), lambda: price_from_margin(D(10), nan),
                 lambda: price_from_margin(inf, D("0.5")), lambda: price_from_markup(nan, D(1)),
                 lambda: price_from_markup(D(10), inf), lambda: price_from_markup(D(10), nan),
                 lambda: price_from_markup(huge, huge), lambda: margin_of(nan, D(1)), lambda: margin_of(D(1), inf),
                 lambda: blended_margin([(nan, D(1))]), lambda: blended_margin([(D("9E+999999"), D(1)), (D("9E+999999"), D(1))]),
                 lambda: as_percent(nan)):
        with refuses("number_out_of_range"):
            call()


def test_blended_margin_refuses_a_negative_line_even_when_the_totals_are_positive() -> None:
    with refuses("negative_amount"):
        blended_margin([(D("-100"), D("10")), (D("300"), D("10"))])
    with refuses("negative_amount"):
        blended_margin([(D("100"), D("-10")), (D("300"), D("10"))])
    assert str(price_from_markup(D("1000"), D("1"))) == "2000"
