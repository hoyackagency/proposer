from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.schemas.estimation_method import EstimateItem, EstimationMethod
from app.services.estimates.calc import Missing, calculate


def _method(lines, **more):
    return EstimationMethod(key="m", name="Ours", lines=lines, **more)


def _points(**more):
    return _method([{"key": "point", "name": "Story point", "value": "4"}], **more)


def _item(key, line, quantity, kind=None):
    return EstimateItem(key=key, name=key.title(), line=line, quantity=quantity, kind=kind)


PLAN = [_item("design", "point", 5, "Design"), _item("build", "point", 15, "Build"), _item("test", "point", 10, "Testing")]


def test_points_times_four_hours():
    side = calculate(_points(), PLAN, D(100)).offer
    assert (side.hours, side.price, side.weeks) == (D("120.0"), D("12000.00"), D("4.0"))


def test_ai_divides_the_ticked_work_once():
    result = calculate(_points(ai={"times": 3, "kinds": ["Design", "Build"]}), PLAN, D(100))
    assert (result.without_ai.hours, result.with_ai.hours) == (D("120.0"), D("66.7"))
    assert (result.with_ai.price, result.with_ai.weeks) == (D("6670.00"), D("2.2"))
    assert result.with_ai.items["test"] == D("40.0") and sum(result.with_ai.items.values()) == D("66.7")


def test_ai_does_nothing_until_a_person_sets_it():
    for ai in (None, {}, {"times": 3}, {"kinds": ["Build"]}):
        assert calculate(_points(ai=ai), PLAN, D(100)).with_ai is None


def test_checking_hours_count_only_with_ai_and_included_hours_are_not_divided():
    result = calculate(_points(ai={"times": 3, "kinds": ["Design", "Build"], "check_hours": 8}), PLAN, D(100))
    assert (result.without_ai.hours, result.with_ai.hours) == (D("120.0"), D("74.7"))
    included = calculate(_points(ai={"times": 3, "kinds": ["Build"], "included": True}), PLAN, D(100))
    assert included.without_ai is None and included.offer.hours == D("120.0")


def test_the_allowance_is_added_after_ai():
    assert calculate(_points(allowance_percent="18.05"), PLAN, D(100)).offer.price == D("14170.00")


def test_tshirt_sizes_with_percents():
    sizes = _method([{"key": "s", "name": "S", "value": 8}, {"key": "m", "name": "M", "value": 20},
                     {"key": "l", "name": "L", "rule": "of_line", "of": "m", "value": 200},
                     {"key": "pm", "name": "Project management", "rule": "of_rest", "value": 15}])
    items = [_item("a", "s", 3), _item("b", "m", 2), _item("c", "l", 1), _item("d", "pm", 1)]
    side = calculate(sizes, items, D(100)).offer
    assert (side.hours, side.price) == (D("119.6"), D("11960.00")) and side.items["d"] == D("15.6")


def test_sizes_that_are_prices_have_no_hours():
    side = calculate(_method([{"key": "s", "name": "S", "value": "950.50"}], gives="price"), [_item("a", "s", 2)], None).offer
    assert (side.hours, side.price) == (None, D("1901.00"))


def test_no_rate_gives_hours_without_a_price():
    side = calculate(_points(), PLAN, None).offer
    assert side.hours == D("120.0") and side.price is None


def test_missing_numbers_are_named_and_never_zero():
    method = _method([{"key": "site", "name": "Hours per site"}])
    with pytest.raises(Missing, match="2 numbers are missing: Hours per site, Sites"):
        calculate(method, [_item("sites", "site", None)], D(100))


def test_a_percent_of_a_percent_and_an_unknown_size_are_refused():
    with pytest.raises(ValidationError, match="has its own number"):
        _method([{"key": "a", "name": "A", "value": 8}, {"key": "b", "name": "B", "rule": "of_line", "of": "a", "value": 50},
                 {"key": "c", "name": "C", "rule": "of_line", "of": "b", "value": 50}])
    with pytest.raises(ValueError, match="does not have"):
        calculate(_points(), [_item("a", "xl", 1)], D(100))
