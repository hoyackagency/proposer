"""Volume (all-units) and graduated tiers, and minimum units (specification 5)."""
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.offer_templates.shared.tiers import Tier, apply_minimum_units, graduated_price, volume_price
from tests.offer_template_fixtures import refuses

TIERS = [Tier(up_to=D(10), unit_price=D(20)), Tier(up_to=D(50), unit_price=D(15)), Tier(unit_price=D(12))]


def test_volume_prices_all_units_in_one_band_and_graduated_fills_each_band() -> None:
    for quantity, volume, graduated in ((0, 0, 0), (10, 200, 200), (11, 165, 215), (50, 750, 800), (65, 780, 980)):
        assert volume_price(D(quantity), TIERS) == D(volume) and graduated_price(D(quantity), TIERS) == D(graduated)
    assert volume_price(D("10.5"), TIERS) == D("157.5") and graduated_price(D("10.5"), TIERS) == D("207.5")


def test_tier_invariants_over_a_range() -> None:
    for quantity in range(0, 120):
        band = D(20) if quantity <= 10 else D(15) if quantity <= 50 else D(12)
        assert volume_price(D(quantity), TIERS) == quantity * band
        step = graduated_price(D(quantity + 1), TIERS) - graduated_price(D(quantity), TIERS)
        assert step == (D(20) if quantity < 10 else D(15) if quantity < 50 else D(12))
        assert graduated_price(D(quantity), TIERS) >= volume_price(D(quantity), TIERS)


def test_bad_tiers_and_quantities_are_refused() -> None:
    capped = TIERS[:2]
    assert volume_price(D(50), capped) == D(750)
    for price in (volume_price, graduated_price):
        with refuses("quantity_above_last_tier"):
            price(D(51), capped)
        with refuses("negative_quantity"):
            price(D(-1), TIERS)
        with refuses("tiers_invalid"):
            price(D(1), [])
        with refuses("tiers_invalid"):
            price(D(1), [TIERS[1], TIERS[0]])
        with refuses("tiers_invalid"):
            price(D(1), [TIERS[2], TIERS[0]])
        with refuses("tier_price_missing"):
            price(D(1), [Tier(up_to=D(10)), Tier(unit_price=D(12))])
    for field in ("up_to", "unit_price"):  # a tier is configuration a tenant types
        for bad in ("NaN", "Infinity", " 5 ", 0.1 + 0.2, "1e12"):
            with pytest.raises(ValidationError) as caught:
                Tier(**{field: bad})
            assert [error["loc"] for error in caught.value.errors()] == [(field,)]


def test_minimum_units_raise_the_billable_quantity() -> None:
    assert apply_minimum_units(D(7), D(10)) == D(10) and apply_minimum_units(D(12), D(10)) == D(12)
    assert apply_minimum_units(D(7), None) == D(7)
    assert volume_price(apply_minimum_units(D(7), D(10)), TIERS) == D(200)
    with refuses("negative_quantity"):
        apply_minimum_units(D(-1), D(10))


def test_numbers_too_large_to_compute_are_a_rule_error() -> None:
    huge = D("9" * 28)
    for price in (volume_price, graduated_price):
        with refuses("number_out_of_range"):
            price(huge, [Tier(up_to=D(10), unit_price=D(20)), Tier(unit_price=D(10))])  # the product overflows
        with refuses("number_out_of_range"):
            price(D("NaN"), TIERS)
    with refuses("number_out_of_range"):  # each band fits; only their sum overflows
        graduated_price(huge, [Tier(up_to=D(10), unit_price=D(20)), Tier(unit_price=D(1))])
    with refuses("number_out_of_range"):
        apply_minimum_units(D("NaN"), D(10))
    with refuses("number_out_of_range"):
        apply_minimum_units(D(1), D("Infinity"))
    with refuses("negative_quantity"):
        apply_minimum_units(D(1), D(-10))
