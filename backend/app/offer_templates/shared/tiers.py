"""Volume (all-units) and graduated tiers, and minimum units (specification 5)."""
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation, Overflow

from app.offer_templates.contracts import ExactDecimal
from app.offer_templates.shared import RuleError
from app.offer_templates.shared.rounding import CALC_CONTEXT, OUT_OF_RANGE
from app.schemas.gov import StrictModel
from app.services.pricing.money import _plain

NEGATIVE_QUANTITY = "A quantity cannot be negative."


class Tier(StrictModel):
    """One band: ``up_to`` is its inclusive upper bound in units (None: no upper bound, last tier only)."""

    up_to: ExactDecimal | None = None
    unit_price: ExactDecimal | None = None  # None only in a draft


def _quantity(quantity: Decimal) -> None:
    if not quantity.is_finite():
        raise RuleError("number_out_of_range", OUT_OF_RANGE)
    if quantity < 0:
        raise RuleError("negative_quantity", NEGATIVE_QUANTITY)


def _validated(quantity: Decimal, tiers: Sequence[Tier]) -> None:
    _quantity(quantity)
    if not tiers:
        raise RuleError("tiers_invalid", "At least one tier is required.")
    previous = Decimal(0)
    for index, tier in enumerate(tiers):
        if tier.up_to is None:
            if index != len(tiers) - 1:
                raise RuleError("tiers_invalid", "Only the last tier can have no upper bound.")
        elif tier.up_to <= previous:
            raise RuleError("tiers_invalid", "Each tier must end above the one before it.")
        else:
            previous = tier.up_to
    if any(tier.unit_price is None for tier in tiers):
        raise RuleError("tier_price_missing", "Every tier needs a unit price.")
    last = tiers[-1].up_to
    if last is not None and quantity > last:
        raise RuleError("quantity_above_last_tier", "The quantity is above the last tier.")


def volume_price(quantity: Decimal, tiers: Sequence[Tier]) -> Decimal:
    """All units at the unit price of the one band containing the quantity."""
    _validated(quantity, tiers)
    for tier in tiers:
        if tier.up_to is None or quantity <= tier.up_to:
            return _multiply(quantity, tier.unit_price)
    return _multiply(quantity, tiers[-1].unit_price)  # validation leaves only an open or exact-fit last band


def graduated_price(quantity: Decimal, tiers: Sequence[Tier]) -> Decimal:
    """Each band's units at that band's unit price, summed."""
    _validated(quantity, tiers)
    total = Decimal(0)
    previous = Decimal(0)
    for tier in tiers:
        top = quantity if tier.up_to is None else min(quantity, tier.up_to)
        units = top - previous
        if units > 0:
            try:
                total = CALC_CONTEXT.add(total, _multiply(units, tier.unit_price))
            except (InvalidOperation, Overflow) as error:
                raise RuleError("number_out_of_range", OUT_OF_RANGE) from error
        if tier.up_to is not None:
            previous = tier.up_to
    try:
        return _plain(total)
    except (InvalidOperation, Overflow) as error:
        raise RuleError("number_out_of_range", OUT_OF_RANGE) from error


def apply_minimum_units(quantity: Decimal, minimum_units: Decimal | None) -> Decimal:
    _quantity(quantity)
    if minimum_units is None:
        return quantity
    _quantity(minimum_units)
    return max(quantity, minimum_units)


def _multiply(quantity: Decimal, unit_price: Decimal | None) -> Decimal:
    try:
        return _plain(CALC_CONTEXT.multiply(quantity, unit_price))
    except (InvalidOperation, Overflow) as error:
        raise RuleError("number_out_of_range", OUT_OF_RANGE) from error
