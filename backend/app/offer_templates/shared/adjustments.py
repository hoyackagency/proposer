"""Discount, surcharge, revenue floor, amortization and proration (specification 5)."""
from decimal import ROUND_DOWN, Decimal

from app.offer_templates.shared import RuleError
from app.offer_templates.shared.rounding import RoundingPolicy, divide, round_money

NEGATIVE_AMOUNT = "An amount cannot be negative."


def _non_negative(*amounts: Decimal | None) -> None:
    if any(amount is not None and amount < 0 for amount in amounts):
        raise RuleError("negative_amount", NEGATIVE_AMOUNT)


def apply_discount(amount: Decimal, percent: Decimal) -> Decimal:
    _non_negative(amount)
    if percent < 0 or percent >= 100:
        raise RuleError("discount_out_of_range", "A discount must be at least 0 and below 100 percent.")
    return divide(amount * (100 - percent), Decimal(100))


def apply_surcharge(amount: Decimal, percent: Decimal) -> Decimal:
    _non_negative(amount)
    if percent < 0:
        raise RuleError("surcharge_negative", "A surcharge cannot be negative.")
    return divide(amount * (100 + percent), Decimal(100))


def percent_of(amount: Decimal, percent: Decimal) -> Decimal:
    """`percent` percent of `amount`, unrounded: a fee on a subtotal. Neither may be negative."""
    _non_negative(amount, percent)
    return divide(amount * percent, Decimal(100))


def apply_minimum_revenue(amount: Decimal, minimum: Decimal | None) -> Decimal:
    _non_negative(amount, minimum)
    return amount if minimum is None else max(amount, minimum)


def amortize(amount: Decimal, months: int, policy: RoundingPolicy = RoundingPolicy()) -> list[Decimal]:
    _non_negative(amount)
    if months < 1:
        raise RuleError("term_invalid", "A term must be at least one month.")
    total = round_money(amount, policy)
    quantum = Decimal(1) if policy.mode == "whole" else Decimal("0.01")
    installment = divide(total, Decimal(months)).quantize(quantum, rounding=ROUND_DOWN)  # the residue is never negative
    return [installment] * (months - 1) + [total - installment * (months - 1)]


def prorate(amount: Decimal, used: int, period: int) -> Decimal:
    _non_negative(amount)
    if period <= 0 or used < 0 or used > period:
        raise RuleError("proration_invalid", "Days used must be between 0 and the days in the period.")
    return divide(amount * used, Decimal(period))
