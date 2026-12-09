"""Supplier commitment exposure, discount, surcharge, floors, amortization and proration (AC-08, AC-22)."""
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.offer_templates.shared.adjustments import amortize, apply_discount, apply_minimum_revenue, apply_surcharge, percent_of, prorate
from app.offer_templates.shared.commitments import SupplierTerms, commitment_exposure
from app.offer_templates.shared.margins import as_percent, margin_of
from app.offer_templates.shared.rounding import RoundingPolicy, round_money
from tests.offer_template_fixtures import refuses

ANNUAL = SupplierTerms(billing="annual_billed_monthly", reducible=False)


def exposure(supplier: SupplierTerms, **over) -> D:  # 50 licenses at 22 a month
    return commitment_exposure(supplier, **{"unit_cost": D("22"), "quantity": D("50"), "customer_term_months": None, **over})


def test_annual_supplier_commitment_against_a_monthly_customer() -> None:  # AC-08
    assert exposure(ANNUAL) == D("13200")                                               # the customer may cancel at once
    assert exposure(ANNUAL, customer_term_months=12, customer_can_reduce=False) == D("0")
    assert exposure(ANNUAL, customer_term_months=12) == D("13200")                      # the customer may reduce seats
    assert exposure(ANNUAL, customer_term_months=6, customer_can_reduce=False) == D("6600")
    for months in range(0, 40):
        assert exposure(ANNUAL, customer_term_months=months, customer_can_reduce=False) == D("22") * 50 * max(0, 12 - months)


def test_supplier_billing_kinds_and_minimums() -> None:
    assert SupplierTerms() == SupplierTerms(term_months=None, billing="monthly", minimum_quantity=None, reducible=True)
    assert exposure(SupplierTerms()) == D("0")                                           # month to month
    assert exposure(SupplierTerms(billing="annual_billed_monthly")) == D("0")            # reducible, no minimum
    assert exposure(SupplierTerms(billing="annual_billed_monthly", minimum_quantity=D(10))) == D("2640")
    assert exposure(SupplierTerms(billing="annual_prepaid")) == D("13200")               # prepaid is never reducible
    assert exposure(SupplierTerms(billing="annual_prepaid"), customer_billing="annual_prepaid") == D("0")
    assert exposure(SupplierTerms(term_months=12, reducible=False)) == D("13200")
    assert exposure(SupplierTerms(term_months=36, billing="annual_billed_monthly", reducible=False),
                    customer_term_months=12, customer_can_reduce=False) == D("26400")
    assert exposure(SupplierTerms(billing="annual_billed_monthly", reducible=False, minimum_quantity=D(60)),
                    customer_term_months=12, customer_can_reduce=False) == D("2640")     # 10 seats nobody pays for
    with refuses("negative_quantity"):
        exposure(ANNUAL, quantity=D(-1))
    for bad in ("Infinity", " 10 ", 0.1 + 0.2):
        with pytest.raises(ValidationError):
            SupplierTerms(minimum_quantity=bad)
    with pytest.raises(ValidationError):
        SupplierTerms(term_months=-1)


def test_discount_surcharge_and_minimum_revenue() -> None:
    assert apply_discount(D("2000"), D("10")) == D("1800") and apply_surcharge(D("2000"), D("3")) == D("2060")
    assert apply_discount(D("2000"), D("0")) == D("2000") and apply_discount(D("2000"), D("99.99")) == D("0.2")
    assert as_percent(margin_of(apply_discount(D("2000"), D("10")), D("1000"))) == D("44.44")  # margin after discount
    for bad in (D("-1"), D("100"), D("100.01")):  # a discount never gives the line away or turns it negative
        with refuses("discount_out_of_range"):
            apply_discount(D("2000"), bad)
    with refuses("surcharge_negative"):
        apply_surcharge(D("2000"), D("-1"))
    assert apply_minimum_revenue(D("1800"), D("2500")) == D("2500") and apply_minimum_revenue(D("3000"), D("2500")) == D("3000")
    assert apply_minimum_revenue(D("1800"), None) == D("1800")


def test_amortization_puts_the_residue_on_the_last_installment() -> None:  # AC-22
    assert amortize(D("1000"), 3) == [D("333.33"), D("333.33"), D("333.34")]
    assert amortize(D("200"), 3) == [D("66.66"), D("66.66"), D("66.68")]
    assert amortize(D("1200"), 12) == [D("100.00")] * 12 and amortize(D("500"), 1) == [D("500.00")]
    assert amortize(D("1000"), 3, RoundingPolicy(mode="whole")) == [D("333"), D("333"), D("334")]
    for cents in range(1, 500000, 9973):
        for months in range(1, 37):
            parts = amortize(D(cents) / 100, months)
            assert len(parts) == months and sum(parts) == D(cents) / 100
            assert parts[-1] >= parts[0] >= 0 and len(set(parts[:-1])) <= 1
    with refuses("term_invalid"):
        amortize(D("1000"), 0)


def test_proration_by_days() -> None:
    assert prorate(D("300"), 10, 30) == D("100") and prorate(D("310"), 31, 31) == D("310") and prorate(D("300"), 0, 30) == D("0")
    assert round_money(prorate(D("100"), 10, 31)) == D("32.26")
    for used, period in ((31, 30), (-1, 30), (1, 0)):
        with refuses("proration_invalid"):
            prorate(D("300"), used, period)


def test_percent_of_an_amount_is_unrounded_and_refuses_negatives() -> None:
    assert percent_of(D("1350"), D("5")) == D("67.5") and percent_of(D("100"), D("0")) == D("0")
    assert percent_of(D("10.01"), D("3")) == D("0.3003") and percent_of(D("100"), D("250")) == D("250")
    for amount, percent in ((D("-1"), D("5")), (D("100"), D("-5"))):
        with refuses("negative_amount"):
            percent_of(amount, percent)
