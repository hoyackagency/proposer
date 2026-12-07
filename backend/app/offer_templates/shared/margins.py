"""Margin, markup and blended-margin rules. Fractions in, unrounded Decimals out (specification 5)."""
from collections.abc import Iterable
from decimal import InvalidOperation, Overflow, Decimal

from app.offer_templates.shared import RuleError
from app.offer_templates.shared.rounding import CALC_CONTEXT, OUT_OF_RANGE, divide, round_money
from app.services.pricing.money import _plain

NEGATIVE = "An amount cannot be negative."


def _finite(*values: Decimal) -> None:
    if not all(value.is_finite() for value in values):
        raise RuleError("number_out_of_range", OUT_OF_RANGE)


def _non_negative(*amounts: Decimal) -> None:
    if any(amount < 0 for amount in amounts):
        raise RuleError("negative_amount", NEGATIVE)


def price_from_margin(cost: Decimal, margin: Decimal) -> Decimal:
    _finite(cost, margin)
    _non_negative(cost)
    if margin < 0 or margin >= 1:
        raise RuleError("margin_out_of_range", "A margin must be at least 0 and below 1.")
    return divide(cost, 1 - margin)


def price_from_markup(cost: Decimal, markup: Decimal) -> Decimal:
    _finite(cost, markup)
    _non_negative(cost)
    if markup < 0:
        raise RuleError("markup_negative", "A markup cannot be negative.")
    try:
        return _plain(CALC_CONTEXT.multiply(cost, CALC_CONTEXT.add(1, markup)))
    except (InvalidOperation, Overflow) as error:
        raise RuleError("number_out_of_range", OUT_OF_RANGE) from error


def margin_of(revenue: Decimal, cost: Decimal) -> Decimal | None:
    _finite(revenue, cost)
    _non_negative(revenue, cost)
    if revenue == 0:
        return None
    return divide(revenue - cost, revenue)


def blended_margin(lines: Iterable[tuple[Decimal, Decimal | None]]) -> Decimal | None:
    total_revenue = Decimal(0)
    total_cost = Decimal(0)
    for revenue, cost in lines:
        if cost is None:
            return None
        _finite(revenue, cost)
        _non_negative(revenue, cost)
        try:
            total_revenue = CALC_CONTEXT.add(total_revenue, revenue)
            total_cost = CALC_CONTEXT.add(total_cost, cost)
        except (InvalidOperation, Overflow) as error:
            raise RuleError("number_out_of_range", OUT_OF_RANGE) from error
    return margin_of(total_revenue, total_cost)


def as_percent(fraction: Decimal) -> Decimal:
    _finite(fraction)
    try:
        return round_money(CALC_CONTEXT.multiply(fraction, 100))
    except (InvalidOperation, Overflow) as error:
        raise RuleError("number_out_of_range", OUT_OF_RANGE) from error
