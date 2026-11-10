"""Purpose-separated compute pricing from an exact archived price catalog (ECO-02).

Unknown quantity, price, unit or currency never becomes zero. Known line charges and their subtotal remain visible
when a purpose total is not calculable. Decimal contexts are sized from operand digits, exponents and term counts so
line products and purpose sums are exact before half-up cent quantization; delivery economics never sums rounded lines.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext
from typing import Literal

from app.estimation.compute.catalog_loader import ComputePriceCatalog
from app.estimation.compute.schemas import ComputeBudget, ComputeUsage
from app.estimation.engine.errors import EstimationError

CENT = Decimal("0.01")
BUNDLED_ROLES = frozenset({"bundle", "bundled", "bundled_rate"})
INCLUDED_ROLES = frozenset({"included", "included_component"})


def exact_product(left: Decimal, right: Decimal) -> Decimal:
    """A finite Decimal product whose coefficient and exponent range cannot be rounded by the context."""
    left_parts, right_parts = left.as_tuple(), right.as_tuple()
    exponent = left_parts.exponent + right_parts.exponent
    with localcontext() as context:
        context.prec = max(1, len(left_parts.digits) + len(right_parts.digits))
        context.Emax = max(context.Emax, left.adjusted() + right.adjusted() + 1, exponent)
        context.Emin = min(context.Emin, exponent)
        return left * right


def exact_sum(values) -> Decimal:
    """Sum finite Decimals exactly by sizing precision for alignment and the term-count carry."""
    terms = tuple(value for value in values if value)
    if not terms:
        return Decimal(0)
    minimum_exponent = min(value.as_tuple().exponent for value in terms)
    aligned_digits = max(len(value.as_tuple().digits) + value.as_tuple().exponent - minimum_exponent
                         for value in terms)
    carry_digits = len(str(max(len(terms) - 1, 1)))
    with localcontext() as context:
        context.prec = max(1, aligned_digits + carry_digits)
        context.Emax = max(context.Emax, max(value.adjusted() for value in terms) + carry_digits)
        context.Emin = min(context.Emin, minimum_exponent)
        return sum(terms[1:], terms[0])


def _money(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    integer_places = max(value.adjusted() + 1, 1) if value else 1
    try:
        with localcontext() as context:
            context.prec = max(1, len(value.as_tuple().digits), integer_places + 2)
            context.Emax = max(context.Emax, value.adjusted())
            context.Emin = min(context.Emin, value.as_tuple().exponent, -2)
            return value.quantize(CENT, rounding=ROUND_HALF_UP)
    except DecimalException as exc:
        raise EstimationError("compute cent rounding failed", status="needs_review") from exc


@dataclass(frozen=True)
class ComputeLine:
    usage_id: str
    kind: str
    status: Literal["calculated", "not_calculated"]
    reason: str | None
    quantity: Decimal | None
    unit: str
    price_id: str | None
    price_version: str | None
    provider: str | None
    model: str | None
    price_per_unit: Decimal | None
    currency: str | None
    effective_from: str | None
    effective_to: str | None
    price_basis: str | None
    billing_role: str | None
    bundle_id: str | None
    basis: str | None
    amount: Decimal | None
    display_amount: Decimal | None


@dataclass(frozen=True)
class ComputeBudgetResult:
    purpose: Literal["proposal", "implementation", "operation"]
    catalog_version: str
    status: Literal["calculated", "not_calculated"]
    currency: str | None
    lines: list[ComputeLine]
    known_subtotal: Decimal
    display_known_subtotal: Decimal
    allowance: Decimal
    display_allowance: Decimal
    total: Decimal | None
    display_total: Decimal | None
    reasons: list[str]


def price_usage(usage: ComputeUsage, catalog: ComputePriceCatalog) -> ComputeLine:
    """Price one usage entry, retaining every reason that prevents an exact charge."""
    reasons = []
    if usage.quantity is None:
        reasons.append(f"quantity is unknown; basis: {usage.basis}")
    price = catalog.prices.get(usage.price_id) if usage.price_id is not None else None
    if usage.price_id is None:
        reasons.append("price_id is not supplied")
    elif price is None:
        reasons.append(f"archived price '{usage.price_id}' was not found")
    elif price.unit != usage.unit:
        reasons.append(f"usage unit '{usage.unit}' does not match archived price unit '{price.unit}'")

    amount = None
    if not reasons:
        assert usage.quantity is not None and price is not None
        try:
            amount = exact_product(usage.quantity, price.price_per_unit)
        except DecimalException as exc:
            raise EstimationError(f"compute charge arithmetic failed for {usage.usage_id}", status="needs_review") from exc
        if not amount.is_finite():
            raise EstimationError(f"compute charge is not finite for {usage.usage_id}", status="needs_review")
    return ComputeLine(
        usage_id=usage.usage_id,
        kind=usage.kind,
        status="not_calculated" if reasons else "calculated",
        reason="; ".join(reasons) or None,
        quantity=usage.quantity,
        unit=usage.unit,
        price_id=usage.price_id,
        price_version=None if price is None else price.version,
        provider=None if price is None else price.provider,
        model=None if price is None else price.model,
        price_per_unit=None if price is None else price.price_per_unit,
        currency=None if price is None else price.currency,
        effective_from=None if price is None else price.effective_from,
        effective_to=None if price is None else price.effective_to,
        price_basis=None if price is None else price.basis,
        billing_role=None if price is None else price.billing_role,
        bundle_id=None if price is None else price.bundle_id,
        basis=usage.basis,
        amount=amount,
        display_amount=_money(amount),
    )


def _reject_duplicate_bundles(lines: list[ComputeLine]) -> None:
    bundled = {line.bundle_id for line in lines
               if line.bundle_id is not None and line.billing_role in BUNDLED_ROLES}
    included = {line.bundle_id for line in lines
                if line.bundle_id is not None and line.billing_role in INCLUDED_ROLES}
    duplicates = sorted(bundled & included)
    if duplicates:
        raise EstimationError(
            f"duplicate bundled compute: bundle(s) {', '.join(duplicates)} include both a bundled rate "
            "and an already-included component",
            status="needs_review",
        )


def compute_budgets(inputs: list[ComputeBudget], catalog: ComputePriceCatalog) -> list[ComputeBudgetResult]:
    """Price each purpose independently, while rejecting duplicate bundles across the whole run."""
    priced = [(budget, [price_usage(entry, catalog) for entry in budget.usage]) for budget in inputs]
    _reject_duplicate_bundles([line for _, lines in priced for line in lines])
    results = []
    for budget, original_lines in priced:
        currency = next((line.currency for line in original_lines if line.amount is not None), None)
        lines = []
        reasons = []
        for original in original_lines:
            line = original
            if line.amount is not None and currency is not None and line.currency != currency:
                reason = f"currency '{line.currency}' does not match budget currency '{currency}'"
                line = replace(
                    line, status="not_calculated", reason=reason, amount=None, display_amount=None,
                )
            if line.reason is not None:
                reasons.append(f"{line.usage_id}: {line.reason}")
            lines.append(line)
        try:
            subtotal = exact_sum(line.amount for line in lines if line.amount is not None)
            allowance = budget.allowance if budget.allowance is not None else Decimal(0)
            total = None if reasons else exact_sum((subtotal, allowance))
        except DecimalException as exc:
            raise EstimationError(f"compute purpose arithmetic failed for {budget.purpose}", status="needs_review") from exc
        if not subtotal.is_finite() or (total is not None and not total.is_finite()):
            raise EstimationError(f"compute purpose total is not finite for {budget.purpose}", status="needs_review")
        results.append(ComputeBudgetResult(
            purpose=budget.purpose,
            catalog_version=catalog.version,
            status="not_calculated" if reasons else "calculated",
            currency=currency,
            lines=lines,
            known_subtotal=subtotal,
            display_known_subtotal=_money(subtotal),
            allowance=allowance,
            display_allowance=_money(allowance),
            total=total,
            display_total=_money(total),
            reasons=reasons,
        ))
    return results
