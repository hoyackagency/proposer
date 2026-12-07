"""One precision for unrounded intermediates, one place that rounds money (specification 5)."""
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Context, Decimal, InvalidOperation, Overflow
from typing import Literal

from pydantic import ConfigDict

from app.offer_templates.shared import RuleError
from app.schemas.gov import StrictModel
from app.services.pricing.money import _plain, positive_zero, round_cents

CALC_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)
OUT_OF_RANGE = "A number is not finite or is too large to calculate with."


def divide(numerator: Decimal, denominator: Decimal) -> Decimal:
    if not (numerator.is_finite() and denominator.is_finite()):
        raise RuleError("number_out_of_range", OUT_OF_RANGE)
    if denominator == 0:
        raise RuleError("division_by_zero", "Cannot divide by zero.")
    try:
        return _plain(CALC_CONTEXT.divide(numerator, denominator))
    except (InvalidOperation, Overflow) as error:  # more than 28 digits, or an exponent past the context's limit
        raise RuleError("number_out_of_range", OUT_OF_RANGE) from error


class RoundingPolicy(StrictModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["cents", "whole"] = "cents"


def round_money(value: Decimal, policy: RoundingPolicy = RoundingPolicy()) -> Decimal:
    if not value.is_finite():
        raise RuleError("number_out_of_range", OUT_OF_RANGE)
    try:
        if policy.mode == "whole":
            return positive_zero(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
        return round_cents(value)
    except (InvalidOperation, ValueError) as error:
        raise RuleError("number_out_of_range", OUT_OF_RANGE) from error
