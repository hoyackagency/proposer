"""Python port of Thunderstaff's shared/recurring-pricing.ts.

That module is the pricing authority for the public Pricing -> ROI flow. The
legacy shared/quote-core.ts engine (slots x $1,000 build, 15% management, term
build multipliers) is explicitly NOT used here -- its own header forbids the
current flow from importing it.

Two additions sit alongside the ported math, neither of which exists in the
TypeScript source:

  * ``build_cost`` amortized over the term and folded into the monthly fee
  * ``setup_fee`` charged once on day one

Both come from campaign defaults and are overridable per proposal.
"""

from decimal import ROUND_HALF_UP, Decimal

from app.schemas.thunderstaff import ThunderstaffPricingModel, ThunderstaffTermRow

PLATFORM_FEE = 299
TIER_PRICE = {"low": 89, "medium": 119, "high": 159}
TERM_DISCOUNT = {12: 0.0, 24: 0.10, 36: 0.15}

# Number.isSafeInteger bound, mirrored from recurring-pricing.ts's cent check.
_MAX_SAFE_CENTS = 2**53 - 1


class ThunderstaffPricingError(ValueError):
    """Raised instead of returning a partial or invented pricing model.

    recurring-pricing.ts returns null in these cases. Returning None here would
    invite a caller to fall back to guessed pricing, so we raise and let the
    writer surface a failed run.
    """


def money(value: float | int) -> float:
    """Round to cents, half-up.

    Must NOT be Python's round(), which is banker's rounding: round(78.125, 2)
    is 78.12, while roundCurrency in TypeScript gives 78.13. That exact value
    is the amortized monthly on the canonical 24-month deal, so the two
    implementations would disagree on the very first case.
    """
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _cent_safe(value: float) -> bool:
    return abs(round(value * 100)) <= _MAX_SAFE_CENTS


def _term_figures(
    base_monthly: float,
    term_months: int,
    build_cost: float,
    setup_fee: float,
) -> dict[str, float]:
    discount_rate = TERM_DISCOUNT[term_months]
    recurring_monthly = money(base_monthly * (1 - discount_rate))
    amortized_monthly = money(build_cost / term_months)
    monthly_shown = money(recurring_monthly + amortized_monthly)
    contract_total = money(money(monthly_shown * term_months) + setup_fee)
    return {
        "discount_rate": discount_rate,
        "recurring_monthly": recurring_monthly,
        "amortized_monthly": amortized_monthly,
        "monthly_shown": monthly_shown,
        "setup_fee": money(setup_fee),
        "contract_total": contract_total,
    }


def compute_pricing(
    connector_count: int,
    complexity: str,
    term_months: int,
    build_cost: float,
    setup_fee: float,
) -> ThunderstaffPricingModel:
    """Compute a full subscription pricing model. Raises on any invalid input."""
    if isinstance(connector_count, bool) or not isinstance(connector_count, int) or connector_count < 1:
        raise ThunderstaffPricingError("connector_count must be an integer >= 1")
    if complexity not in TIER_PRICE:
        raise ThunderstaffPricingError(f"complexity must be one of {sorted(TIER_PRICE)}")
    if term_months not in TERM_DISCOUNT:
        raise ThunderstaffPricingError(f"term_months must be one of {sorted(TERM_DISCOUNT)}")
    if build_cost < 0:
        raise ThunderstaffPricingError("build_cost must be >= 0")
    if setup_fee < 0:
        raise ThunderstaffPricingError("setup_fee must be >= 0")

    tier_price = TIER_PRICE[complexity]
    base_monthly = money(PLATFORM_FEE + connector_count * tier_price)
    selected = _term_figures(base_monthly, term_months, build_cost, setup_fee)

    checked = [base_monthly, *(v for k, v in selected.items() if k != "discount_rate")]
    if not all(_cent_safe(value) for value in checked):
        raise ThunderstaffPricingError("computed pricing is not cent-safe")

    term_comparison = [
        ThunderstaffTermRow(
            term_months=months,
            **_term_figures(base_monthly, months, build_cost, setup_fee),
        )
        for months in sorted(TERM_DISCOUNT)
    ]

    return ThunderstaffPricingModel(
        connector_count=connector_count,
        complexity=complexity,
        term_months=term_months,
        platform_fee=float(PLATFORM_FEE),
        tier_price=float(tier_price),
        base_monthly=base_monthly,
        build_cost=money(build_cost),
        term_comparison=term_comparison,
        **selected,
    )
