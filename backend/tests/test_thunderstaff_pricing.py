"""Parity tests against Thunderstaff's TypeScript pricing authority.

The Python port must agree with shared/recurring-pricing.ts and
shared/roi-economics.ts to the cent. Where those files reject input, the port
must reject it too -- never estimate, never partially compute.
"""

import json
from pathlib import Path

import pytest

from app.services.pricing.roi import compute_roi
from app.services.pricing.thunderstaff import (
    PLATFORM_FEE,
    TERM_DISCOUNT,
    TIER_PRICE,
    ThunderstaffPricingError,
    compute_pricing,
    compute_pricing_from_mix,
    money,
)


def test_money_rounds_half_up_not_bankers() -> None:
    # roundCurrency in TypeScript is Math.round((v + EPSILON) * 100) / 100.
    # Python's round(78.125, 2) is 78.12 -- banker's rounding -- which would
    # silently disagree with the site on the canonical 24-month deal.
    assert money(78.125) == 78.13
    assert money(0.005) == 0.01
    assert money(2.675) == 2.68


def test_constants_match_recurring_pricing_ts() -> None:
    assert PLATFORM_FEE == 299
    assert TIER_PRICE == {"low": 89, "medium": 119, "high": 159}
    assert TERM_DISCOUNT == {12: 0.0, 24: 0.10, 36: 0.15}


def test_canonical_15_connector_medium_24_month_deal() -> None:
    p = compute_pricing(
        connector_count=15, complexity="medium", term_months=24,
        build_cost=1875, setup_fee=750,
    )
    assert p.base_monthly == 2084.00
    assert p.recurring_monthly == 1875.60
    assert p.amortized_monthly == 78.13
    assert p.monthly_shown == 1953.73
    assert p.setup_fee == 750.00
    assert p.contract_total == 47639.52


def test_twelve_month_term_has_no_discount() -> None:
    p = compute_pricing(
        connector_count=15, complexity="medium", term_months=12,
        build_cost=0, setup_fee=0,
    )
    assert p.discount_rate == 0.0
    assert p.recurring_monthly == p.base_monthly == 2084.00


def test_thirty_six_month_term_discounts_fifteen_percent() -> None:
    p = compute_pricing(
        connector_count=15, complexity="medium", term_months=36,
        build_cost=0, setup_fee=0,
    )
    assert p.recurring_monthly == money(2084.00 * 0.85)


@pytest.mark.parametrize("complexity,tier", [("low", 89), ("medium", 119), ("high", 159)])
def test_tier_prices_match_recurring_pricing_ts(complexity, tier) -> None:
    p = compute_pricing(
        connector_count=1, complexity=complexity, term_months=12,
        build_cost=0, setup_fee=0,
    )
    assert p.tier_price == tier
    assert p.base_monthly == money(PLATFORM_FEE + tier)


def test_term_comparison_covers_all_three_terms() -> None:
    p = compute_pricing(
        connector_count=15, complexity="medium", term_months=24,
        build_cost=1875, setup_fee=750,
    )
    assert [row.term_months for row in p.term_comparison] == [12, 24, 36]
    selected = next(r for r in p.term_comparison if r.term_months == 24)
    assert selected.monthly_shown == p.monthly_shown
    assert selected.contract_total == p.contract_total


def test_no_annual_prepay_discount_is_applied() -> None:
    """The legacy engine's 10% prepay is deliberately out of scope."""
    p = compute_pricing(
        connector_count=10, complexity="low", term_months=12,
        build_cost=0, setup_fee=0,
    )
    assert p.monthly_shown == money(PLATFORM_FEE + 10 * 89)


@pytest.mark.parametrize("override", [
    {"connector_count": 0},
    {"connector_count": -1},
    {"connector_count": 1.5},
    {"complexity": "extreme"},
    {"term_months": 18},
    {"term_months": 0},
    {"build_cost": -1},
    {"setup_fee": -1},
])
def test_invalid_inputs_raise_rather_than_guess(override) -> None:
    base = {"connector_count": 5, "complexity": "medium", "term_months": 24,
            "build_cost": 0, "setup_fee": 0}
    with pytest.raises(ThunderstaffPricingError):
        compute_pricing(**{**base, **override})


def test_matches_typescript_reference_output_exactly() -> None:
    """Parity against values produced by the real recurring-pricing.ts.

    Regenerate with:
        node --input-type=module -e '
          const m = await import("./shared/recurring-pricing.ts");
          ...computeRecurringPricing(n, complexity, term)...'
    run from the thunderstaff-landing-page checkout (Node 24 strips TS types
    natively). Any drift here means the site and proposals would quote
    different prices for the same deal.
    """
    reference = json.loads((Path(__file__).parent / "ts_parity_reference.json").read_text())
    assert reference, "reference fixture is empty"
    for case in reference:
        p = compute_pricing(
            connector_count=case["n"], complexity=case["c"], term_months=case["t"],
            build_cost=0, setup_fee=0,
        )
        assert p.base_monthly == case["base"], case
        assert p.recurring_monthly == case["recurring"], case


def test_roi_salary_basis_matches_worked_example() -> None:
    roi = compute_roi(
        basis="salary", rate=65000, employees=3, wasted_hrs_per_day=2.0,
        monthly_cost=1953.73, setup_fee=750,
    )
    assert roi is not None
    assert roi.burdened_hourly == 40.63
    assert roi.recaptured_hrs_month == 120.0
    assert roi.monthly_savings == 4875.60
    assert roi.net_monthly == 2921.87
    assert roi.payback_months == money(750 / 2921.87)


def test_roi_hourly_basis_applies_burden_multiplier() -> None:
    roi = compute_roi(
        basis="hourly", rate=40, employees=1, wasted_hrs_per_day=1.0,
        monthly_cost=100, setup_fee=0,
    )
    assert roi is not None
    assert roi.burdened_hourly == 52.00


def test_roi_already_burdened_rate_is_not_multiplied_again() -> None:
    roi = compute_roi(
        basis="hourly", rate=40, employees=1, wasted_hrs_per_day=1.0,
        monthly_cost=100, setup_fee=0, already_burdened=True,
    )
    assert roi is not None
    assert roi.burdened_hourly == 40.00


def test_roi_payback_is_none_when_cost_exceeds_savings() -> None:
    roi = compute_roi(
        basis="hourly", rate=20, employees=1, wasted_hrs_per_day=1.0,
        monthly_cost=99_999, setup_fee=750,
    )
    assert roi is not None
    assert roi.net_monthly < 0
    assert roi.payback_months is None


@pytest.mark.parametrize("override", [
    {"employees": 0},
    {"employees": 1001},
    {"wasted_hrs_per_day": 0},
    {"wasted_hrs_per_day": 7.0},
    {"basis": "equity"},
    {"rate": 0},
    {"rate": -5},
])
def test_roi_returns_none_on_invalid_input_never_estimates(override) -> None:
    base = {"basis": "salary", "rate": 65000, "employees": 3,
            "wasted_hrs_per_day": 2.0, "monthly_cost": 1953.73, "setup_fee": 750}
    assert compute_roi(**{**base, **override}) is None


@pytest.mark.parametrize("rate", [2079, 2_080_001])
def test_roi_rejects_salary_outside_parse_bounds(rate) -> None:
    assert compute_roi(
        basis="salary", rate=rate, employees=1, wasted_hrs_per_day=1.0,
        monthly_cost=100, setup_fee=0,
    ) is None


def test_roi_rejects_hourly_rate_above_bound() -> None:
    assert compute_roi(
        basis="hourly", rate=1001, employees=1, wasted_hrs_per_day=1.0,
        monthly_cost=100, setup_fee=0,
    ) is None


REFERENCE_MIX = {"high": 6, "medium": 6, "low": 3}


def test_reference_15_connector_mix_matches_expected_pricing() -> None:
    """The Territory Harness scope: 6 High, 6 Medium, 3 Low across 15 units."""
    p = compute_pricing_from_mix(
        complexity_mix=REFERENCE_MIX, term_months=24, build_cost=1875, setup_fee=750,
    )
    assert p.connector_count == 15
    assert p.complexity == "mixed"
    assert p.base_monthly == 2234.00      # 299 + 6×159 + 6×119 + 3×89
    assert p.recurring_monthly == 2010.60
    assert p.monthly_shown == 2088.73
    assert p.contract_total == 50879.52


def test_mix_pricing_beats_flat_medium_for_the_same_count() -> None:
    """A flat deal complexity undercharges a High-weighted engagement."""
    mixed = compute_pricing_from_mix(REFERENCE_MIX, 24, 1875, 750)
    flat = compute_pricing(
        connector_count=15, complexity="medium", term_months=24,
        build_cost=1875, setup_fee=750,
    )
    assert mixed.contract_total > flat.contract_total
    assert round(mixed.contract_total - flat.contract_total, 2) == 3240.00


def test_single_tier_mix_agrees_with_the_parity_path() -> None:
    """compute_pricing stays the TypeScript parity path; the mix must not diverge."""
    mixed = compute_pricing_from_mix({"medium": 15}, 24, 1875, 750)
    flat = compute_pricing(
        connector_count=15, complexity="medium", term_months=24,
        build_cost=1875, setup_fee=750,
    )
    assert mixed.base_monthly == flat.base_monthly
    assert mixed.monthly_shown == flat.monthly_shown
    assert mixed.contract_total == flat.contract_total
    assert mixed.complexity == "medium"


def test_zero_count_tiers_are_dropped_from_the_mix() -> None:
    p = compute_pricing_from_mix({"high": 2, "medium": 0, "low": 0}, 12, 0, 0)
    assert p.complexity_mix == {"high": 2}
    assert p.complexity == "high"


@pytest.mark.parametrize("mix", [{}, {"extreme": 3}, {"high": -1}, {"high": 0}])
def test_invalid_mix_raises(mix) -> None:
    with pytest.raises(ThunderstaffPricingError):
        compute_pricing_from_mix(mix, 24, 0, 0)


POWERHOUSE = {"complexity_mix": {"low": 5}, "term_months": 12,
              "build_cost": 0, "setup_fee": 10_000,
              "build_credit": 7_500, "monthly_credit": 544}


def test_powerhouse_founding_partner_deal() -> None:
    p = compute_pricing_from_mix(**POWERHOUSE)
    assert p.connector_count == 5
    assert p.base_monthly == 744.00          # 299 + 5 x 89
    assert p.recurring_monthly == 744.00     # 12mo carries no term discount
    assert p.monthly_credit == 544.00
    assert p.monthly_shown == 200.00
    assert p.build_list_cost == 10_000.00
    assert p.build_credit == 7_500.00
    assert p.setup_fee == 2_500.00           # net due at execution
    assert p.contract_total == 4_900.00      # 2500 + 200 x 12


def test_credits_default_to_zero_and_change_nothing() -> None:
    with_defaults = compute_pricing_from_mix({"low": 5}, 12, 0, 0)
    assert with_defaults.monthly_credit == 0.0
    assert with_defaults.build_credit == 0.0
    assert with_defaults.monthly_shown == 744.00


def test_monthly_credit_cannot_produce_a_negative_invoice() -> None:
    p = compute_pricing_from_mix({"low": 1}, 12, 0, 0, monthly_credit=99_999)
    assert p.monthly_shown == 0.00
    assert p.contract_total == 0.00


def test_build_credit_larger_than_the_build_is_rejected() -> None:
    with pytest.raises(ThunderstaffPricingError):
        compute_pricing_from_mix({"low": 5}, 12, 0, 1_000, build_credit=5_000)


@pytest.mark.parametrize("override", [{"build_credit": -1}, {"monthly_credit": -1}])
def test_negative_credits_raise(override) -> None:
    with pytest.raises(ThunderstaffPricingError):
        compute_pricing_from_mix(**{**POWERHOUSE, **override})


def test_term_comparison_applies_the_same_credits() -> None:
    p = compute_pricing_from_mix(**POWERHOUSE)
    twelve = next(r for r in p.term_comparison if r.term_months == 12)
    assert twelve.monthly_shown == p.monthly_shown
    assert twelve.contract_total == p.contract_total
    for row in p.term_comparison:
        assert row.setup_fee == 2_500.00


FOUNDING_PROFILE = dict(
    complexity_mix={"medium": 4}, term_months=12, build_cost=0, setup_fee=5_000,
    platform_fee=0, connector_rate=100, partner_discount_pct=0.50,
)


def test_founding_design_partner_profile() -> None:
    p = compute_pricing_from_mix(**FOUNDING_PROFILE)
    assert p.connector_count == 4
    assert p.platform_fee == 0.00        # no platform fee in this profile
    assert p.tier_price == 100.00        # flat rate replaces the tier table
    assert p.base_monthly == 400.00      # 4 x 100, no platform fee
    assert p.monthly_credit == 200.00    # 50%
    assert p.monthly_shown == 200.00
    assert p.build_list_cost == 5_000.00
    assert p.build_credit == 2_500.00    # 50%
    assert p.setup_fee == 2_500.00
    assert p.contract_total == 4_900.00  # 2500 + 200 x 12


def test_flat_connector_rate_overrides_the_tier_table() -> None:
    """A negotiated rate must ignore per-tier pricing entirely."""
    mixed = compute_pricing_from_mix(
        {"high": 2, "low": 2}, 12, 0, 0, platform_fee=0, connector_rate=100,
    )
    assert mixed.base_monthly == 400.00   # not 2x159 + 2x89


def test_partner_discount_applies_equally_to_build_and_monthly() -> None:
    p = compute_pricing_from_mix(**FOUNDING_PROFILE)
    assert p.build_credit / p.build_list_cost == 0.50
    assert p.monthly_credit / p.recurring_monthly == 0.50


def test_explicit_credits_win_over_the_percentage() -> None:
    p = compute_pricing_from_mix(**{**FOUNDING_PROFILE, "monthly_credit": 100})
    assert p.monthly_credit == 100.00
    assert p.monthly_shown == 300.00


def test_platform_fee_defaults_to_the_standard_when_unset() -> None:
    p = compute_pricing_from_mix({"medium": 4}, 12, 0, 0)
    assert p.platform_fee == 299.00
    assert p.base_monthly == money(299 + 4 * 119)


@pytest.mark.parametrize("override", [
    {"partner_discount_pct": 1.0},
    {"partner_discount_pct": -0.1},
    {"platform_fee": -1},
    {"connector_rate": 0},
])
def test_invalid_profile_values_raise(override) -> None:
    with pytest.raises(ThunderstaffPricingError):
        compute_pricing_from_mix(**{**FOUNDING_PROFILE, **override})



BATH_PLANET_LINES = [
    {"label": "Lead Enrichment & Scoring Engine", "amount": 800, "complexity": "medium"},
    {"label": "CRM Integration Connector", "amount": 200, "complexity": "high"},
    {"label": "Direct Mail & QR Tracking Connector", "amount": 200, "complexity": "high"},
    {"label": "Slack Alerting & Remarketing Handoff", "amount": 150, "complexity": "medium"},
]


def test_bath_planet_line_item_deal() -> None:
    from app.services.pricing.thunderstaff import compute_pricing_from_line_items
    p = compute_pricing_from_line_items(BATH_PLANET_LINES, term_months=12, platform_fee=500)
    assert p.platform_fee == 500.00
    assert p.base_monthly == 1_850.00     # 500 + 800 + 200 + 200 + 150
    assert p.recurring_monthly == 1_850.00  # 12mo carries no term discount
    assert p.monthly_shown == 1_850.00
    assert p.setup_fee == 0.00            # no build fee
    assert p.contract_total == 22_200.00  # 1850 x 12
    assert p.connector_count == 4
    assert p.complexity_mix == {"medium": 2, "high": 2}


def test_line_items_are_preserved_in_order() -> None:
    from app.services.pricing.thunderstaff import compute_pricing_from_line_items
    p = compute_pricing_from_line_items(BATH_PLANET_LINES, 12, 500)
    assert [i.label for i in p.line_items] == [i["label"] for i in BATH_PLANET_LINES]
    assert [i.amount for i in p.line_items] == [800.0, 200.0, 200.0, 150.0]


def test_line_item_totals_are_not_forced_through_a_tier_rate() -> None:
    """The $800 engine and the $150 connector are both 'medium'."""
    from app.services.pricing.thunderstaff import compute_pricing_from_line_items
    p = compute_pricing_from_line_items(BATH_PLANET_LINES, 12, 500)
    mediums = [i.amount for i in p.line_items if i.complexity == "medium"]
    assert sorted(mediums) == [150.0, 800.0]


@pytest.mark.parametrize("items", [
    [],
    [{"label": "", "amount": 100}],
    [{"label": "x"}],
    [{"label": "x", "amount": -5}],
    [{"label": "x", "amount": "free"}],
])
def test_invalid_line_items_raise(items) -> None:
    from app.services.pricing.thunderstaff import compute_pricing_from_line_items
    with pytest.raises(ThunderstaffPricingError):
        compute_pricing_from_line_items(items, 12, 500)
