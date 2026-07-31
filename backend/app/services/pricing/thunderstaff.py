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

from app.schemas.thunderstaff import (
    ThunderstaffLineItem,
    ThunderstaffPricingModel,
    ThunderstaffTermRow,
)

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
    monthly_credit: float = 0.0,
) -> dict[str, float]:
    discount_rate = TERM_DISCOUNT[term_months]
    recurring_monthly = money(base_monthly * (1 - discount_rate))
    amortized_monthly = money(build_cost / term_months)
    # Clamp at zero: a credit larger than the fee means a free month, never a
    # negative invoice.
    monthly_shown = money(max(0.0, recurring_monthly + amortized_monthly - monthly_credit))
    contract_total = money(money(monthly_shown * term_months) + setup_fee)
    return {
        "discount_rate": discount_rate,
        "recurring_monthly": recurring_monthly,
        "amortized_monthly": amortized_monthly,
        "monthly_credit": money(monthly_credit),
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


def compute_pricing_from_mix(
    complexity_mix: dict[str, int],
    term_months: int,
    build_cost: float,
    setup_fee: float,
    build_credit: float = 0.0,
    monthly_credit: float = 0.0,
    platform_fee: float | None = None,
    connector_rate: float | None = None,
    partner_discount_pct: float = 0.0,
) -> ThunderstaffPricingModel:
    """Price a deal whose connectors span more than one complexity tier.

    ``computeRecurringPricing`` takes a single deal-level complexity, which
    cannot express a real engagement: a 15-connector build spanning a Low
    direct-mail export and a High CAD ingestion adapter prices identically to
    15 Medium connectors, and undercharges by thousands over the term.

    This sums each connector's own tier instead. It is a deliberate deviation
    from the TypeScript authority -- ``compute_pricing`` remains the parity
    path, and a single-tier mix through this function returns the same result.
    """
    if not complexity_mix:
        raise ThunderstaffPricingError("complexity_mix must name at least one tier")
    unknown = sorted(set(complexity_mix) - set(TIER_PRICE))
    if unknown:
        raise ThunderstaffPricingError(f"unknown complexity tiers: {unknown}")
    for tier, count in complexity_mix.items():
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ThunderstaffPricingError(f"{tier} count must be an integer >= 0")
    if term_months not in TERM_DISCOUNT:
        raise ThunderstaffPricingError(f"term_months must be one of {sorted(TERM_DISCOUNT)}")
    if build_cost < 0 or setup_fee < 0:
        raise ThunderstaffPricingError("build_cost and setup_fee must be >= 0")
    if build_credit < 0 or monthly_credit < 0:
        raise ThunderstaffPricingError("build_credit and monthly_credit must be >= 0")
    if build_credit > setup_fee:
        raise ThunderstaffPricingError(
            f"build_credit ({build_credit}) exceeds the build price ({setup_fee}); "
            "a credit larger than the fee would imply paying the client"
        )

    connector_count = sum(complexity_mix.values())
    if connector_count < 1:
        raise ThunderstaffPricingError("complexity_mix must total at least one connector")

    if not 0.0 <= partner_discount_pct < 1.0:
        raise ThunderstaffPricingError("partner_discount_pct must be >= 0 and < 1")
    if platform_fee is not None and platform_fee < 0:
        raise ThunderstaffPricingError("platform_fee must be >= 0")
    if connector_rate is not None and connector_rate <= 0:
        raise ThunderstaffPricingError("connector_rate must be > 0")

    effective_platform = PLATFORM_FEE if platform_fee is None else platform_fee
    if connector_rate is None:
        connector_subtotal = sum(TIER_PRICE[tier] * count for tier, count in complexity_mix.items())
    else:
        # A negotiated flat per-connector rate replaces the tier table entirely.
        connector_subtotal = connector_rate * connector_count
    base_monthly = money(effective_platform + connector_subtotal)
    # setup_fee carries the list build price; the net due at execution is what
    # remains after the credit, and that net is what the term totals use.
    build_list_cost = money(setup_fee)
    if partner_discount_pct:
        # A single negotiated percentage drives both credits, so the build and
        # the monthly always discount by the same stated rate.
        if not build_credit:
            build_credit = money(build_list_cost * partner_discount_pct)
        if not monthly_credit:
            pre_credit = money(
                money(base_monthly * (1 - TERM_DISCOUNT[term_months]))
                + money(build_cost / term_months)
            )
            monthly_credit = money(pre_credit * partner_discount_pct)
    net_setup = money(build_list_cost - build_credit)
    selected = _term_figures(base_monthly, term_months, build_cost, net_setup, monthly_credit)

    checked = [base_monthly, *(v for k, v in selected.items() if k != "discount_rate")]
    if not all(_cent_safe(value) for value in checked):
        raise ThunderstaffPricingError("computed pricing is not cent-safe")

    populated = {tier: count for tier, count in complexity_mix.items() if count}
    return ThunderstaffPricingModel(
        connector_count=connector_count,
        complexity=next(iter(populated)) if len(populated) == 1 else "mixed",
        complexity_mix=populated,
        term_months=term_months,
        platform_fee=money(effective_platform),
        tier_price=money(connector_subtotal / connector_count),
        base_monthly=base_monthly,
        build_cost=money(build_cost),
        build_list_cost=build_list_cost,
        build_credit=money(build_credit),
        term_comparison=[
            ThunderstaffTermRow(
                term_months=months,
                **_term_figures(base_monthly, months, build_cost, net_setup, monthly_credit),
            )
            for months in sorted(TERM_DISCOUNT)
        ],
        **selected,
    )


def compute_pricing_from_line_items(
    line_items: list[dict],
    term_months: int,
    platform_fee: float,
    build_cost: float = 0.0,
    setup_fee: float = 0.0,
    build_credit: float = 0.0,
    monthly_credit: float = 0.0,
) -> ThunderstaffPricingModel:
    """Price a deal quoted as explicitly named monthly lines.

    Some engagements are not uniform: a large enrichment engine may carry its
    own negotiated price beside ordinary tier-priced connectors. Forcing those
    through a single tier rate would either overcharge the small connectors or
    undercharge the large one.

    Each item is {"label": str, "amount": float, "complexity": str | None}.
    """
    if not line_items:
        raise ThunderstaffPricingError("line_items must contain at least one entry")
    parsed: list[ThunderstaffLineItem] = []
    for raw in line_items:
        label = str(raw.get("label", "")).strip()
        if not label:
            raise ThunderstaffPricingError("every line item needs a label")
        amount = raw.get("amount")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount < 0:
            raise ThunderstaffPricingError(f"line item {label!r} needs an amount >= 0")
        parsed.append(
            ThunderstaffLineItem(label=label, amount=money(amount), complexity=raw.get("complexity"))
        )
    if term_months not in TERM_DISCOUNT:
        raise ThunderstaffPricingError(f"term_months must be one of {sorted(TERM_DISCOUNT)}")
    if platform_fee < 0 or build_cost < 0 or setup_fee < 0:
        raise ThunderstaffPricingError("platform_fee, build_cost, and setup_fee must be >= 0")
    if build_credit < 0 or monthly_credit < 0:
        raise ThunderstaffPricingError("credits must be >= 0")
    if build_credit > setup_fee:
        raise ThunderstaffPricingError("build_credit exceeds the build price")

    connector_subtotal = sum(item.amount for item in parsed)
    base_monthly = money(platform_fee + connector_subtotal)
    build_list_cost = money(setup_fee)
    net_setup = money(build_list_cost - build_credit)
    selected = _term_figures(base_monthly, term_months, build_cost, net_setup, monthly_credit)

    checked = [base_monthly, *(v for k, v in selected.items() if k != "discount_rate")]
    if not all(_cent_safe(value) for value in checked):
        raise ThunderstaffPricingError("computed pricing is not cent-safe")

    counts: dict[str, int] = {}
    for item in parsed:
        tier = (item.complexity or "").strip().lower()
        if tier in TIER_PRICE:
            counts[tier] = counts.get(tier, 0) + 1

    return ThunderstaffPricingModel(
        connector_count=len(parsed),
        complexity=next(iter(counts)) if len(counts) == 1 else "mixed",
        complexity_mix=counts,
        term_months=term_months,
        platform_fee=money(platform_fee),
        tier_price=money(connector_subtotal / len(parsed)),
        base_monthly=base_monthly,
        build_cost=money(build_cost),
        build_list_cost=build_list_cost,
        build_credit=money(build_credit),
        line_items=parsed,
        term_comparison=[
            ThunderstaffTermRow(
                term_months=months,
                **_term_figures(base_monthly, months, build_cost, net_setup, monthly_credit),
            )
            for months in sorted(TERM_DISCOUNT)
        ],
        **selected,
    )
