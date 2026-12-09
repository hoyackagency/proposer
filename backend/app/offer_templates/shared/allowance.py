"""Included-hours allowances and overage (Plan 2b task 5). Plan 4 adds rollover here. Decimal only; unrounded."""
from decimal import Decimal

from app.offer_templates.shared import RuleError


def overage_hours(used: Decimal, included: Decimal) -> Decimal:
    """Hours beyond the allowance, never negative."""
    if used < 0 or included < 0:
        raise RuleError("negative_amount", "Hours used and hours included cannot be negative.")
    return max(Decimal(0), used - included)


def overage_charge(used: Decimal, included: Decimal, rate: Decimal) -> Decimal:
    """The unrounded charge for the hours beyond the allowance."""
    if rate < 0:
        raise RuleError("negative_amount", "The overage rate cannot be negative.")
    return overage_hours(used, included) * rate
