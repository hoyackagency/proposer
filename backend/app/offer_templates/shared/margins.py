"""Margin, markup and blended-margin rules. Fractions in, unrounded Decimals out (specification 5)."""
from collections.abc import Iterable
from decimal import Decimal, Overflow

from app.offer_templates.shared import RuleError
from app.offer_templates.shared.rounding import OUT_OF_RANGE, divide, round_money

NEGATIVE = "An amount cannot be negative."


def _non_negative(*amounts: Decimal) -> None:
    if any(amount < 0 for amount in amounts):
        raise RuleError("negative_amount", NEGATIVE)


def price_from_margin(cost: Decimal, margin: Decimal) -> Decimal:
    _non_negative(cost)
    if margin < 0 or margin >= 1:
        raise RuleError("margin_out_of_range", "A margin must be at least 0 and below 1.")
    return divide(cost, 1 - margin)


def price_from_markup(cost: Decimal, markup: Decimal) -> Decimal:
    _non_negative(cost)
    if markup < 0:
        raise RuleError("markup_negative", "A markup cannot be negative.")
    return cost * (1 + markup)


def margin_of(revenue: Decimal, cost: Decimal) -> Decimal | None:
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
        total_revenue += revenue
        total_cost += cost
    return margin_of(total_revenue, total_cost)


def as_percent(fraction: Decimal) -> Decimal:
    try:
        return round_money(fraction * 100)
    except Overflow as error:
        raise RuleError("number_out_of_range", OUT_OF_RANGE) from error
