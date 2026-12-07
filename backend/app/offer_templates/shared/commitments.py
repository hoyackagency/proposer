"""Supplier commitment exposure: cost committed to a supplier that no customer commitment covers (specification 5.4)."""
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field

from app.offer_templates.contracts import ExactDecimal
from app.offer_templates.shared import RuleError
from app.schemas.gov import StrictModel


class SupplierTerms(StrictModel):
    term_months: Annotated[int, Field(ge=0)] | None = None
    billing: Literal["monthly", "annual_prepaid", "annual_billed_monthly"] = "monthly"
    minimum_quantity: ExactDecimal | None = None
    reducible: bool = True


def commitment_exposure(supplier: SupplierTerms, *, unit_cost: Decimal, quantity: Decimal, customer_term_months: int | None,
                        customer_billing: Literal["monthly", "annual_prepaid"] = "monthly", customer_can_reduce: bool = True) -> Decimal:
    if unit_cost < 0:
        raise RuleError("negative_amount", "Unit cost cannot be negative.")
    if quantity < 0:
        raise RuleError("negative_quantity", "Quantity cannot be negative.")
    months = supplier.term_months if supplier.term_months is not None else (0 if supplier.billing == "monthly" else 12)
    if months <= 0:
        return Decimal(0)
    floor = supplier.minimum_quantity or Decimal(0)
    locked = supplier.billing == "annual_prepaid" or not supplier.reducible     # prepaid seats cannot be handed back
    committed = max(quantity, floor) if locked else floor
    covered_months = min(months, max(12 if customer_billing == "annual_prepaid" else 0,
                                     0 if customer_can_reduce else (customer_term_months or 0)))
    return unit_cost * (committed * (months - covered_months) + max(Decimal(0), committed - quantity) * covered_months)
