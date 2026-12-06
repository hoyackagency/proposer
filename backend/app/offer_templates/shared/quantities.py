"""Quantity resolution (unknown is not zero) and allowances (specification 5)."""
from collections.abc import Mapping
from decimal import Decimal
from typing import Literal

from app.offer_templates.contracts import QuantityInput
from app.offer_templates.shared import RuleError


class UnknownQuantity(LookupError):
    def __init__(self, key: str):
        super().__init__(f"quantity '{key}' is unknown")
        self.key = key


def resolve_quantity(
    key: str, quantities: Mapping[str, QuantityInput], *, bound: Literal["value", "low", "high"] = "value"
) -> Decimal:
    entry = quantities.get(key)
    if entry is None:
        raise UnknownQuantity(key)
    present = [number for number in (entry.low, entry.value, entry.high) if number is not None]
    if any(number < 0 for number in present):
        raise RuleError("negative_quantity", f"Quantity '{key}' cannot be negative.")
    if any(earlier > later for earlier, later in zip(present, present[1:])):
        raise RuleError("quantity_range_invalid", f"Quantity '{key}' must satisfy low <= value <= high.")
    chosen = getattr(entry, bound)
    if chosen is None:
        raise UnknownQuantity(key)
    return chosen


def excess_quantity(quantity: Decimal, allowance_units: Decimal, allowance_per_unit: Decimal = Decimal(1)) -> Decimal:
    if quantity < 0 or allowance_units < 0 or allowance_per_unit < 0:
        raise RuleError("negative_quantity", "A quantity or allowance cannot be negative.")
    return max(Decimal(0), quantity - allowance_units * allowance_per_unit)
