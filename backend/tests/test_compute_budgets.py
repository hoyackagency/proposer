"""Purpose-separated compute pricing against a synthetic archived catalog (ECO-02)."""
from decimal import Decimal as D
from pathlib import Path

import pytest

from app.estimation.compute.budget import compute_budgets, price_usage
from app.estimation.compute.catalog_loader import load_compute_prices
from app.estimation.compute.schemas import ComputeBudget, ComputeUsage
from app.estimation.engine.errors import EstimationError

FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "compute" / "prices.yaml"


@pytest.fixture(scope="module")
def catalog():
    loaded = load_compute_prices([FIXTURE])
    assert loaded.version == "compute-prices.synthetic.v1"
    assert {price.provider for price in loaded.prices.values()} <= {
        "synthetic-provider", "synthetic-tool", "synthetic-infrastructure",
    }
    return loaded


def usage(usage_id, kind, quantity, unit, price_id, **over):
    return ComputeUsage(
        usage_id=usage_id, kind=kind, quantity=quantity, unit=unit, price_id=price_id,
        basis="Synthetic usage forecast", **over,
    )


def complete_usage():
    return [
        usage("input", "input_tokens", "2000000", "input_token", "synthetic.input"),
        usage("output", "output_tokens", "125000", "output_token", "synthetic.output"),
        usage("cached", "cached_input_tokens", "4000000", "cached_input_token", "synthetic.cached"),
        usage("calls", "calls", "250", "call", "synthetic.call"),
        usage("retries", "retries", "25", "retry", "synthetic.retry"),
        usage("tools", "tool_calls", "40", "tool_call", "synthetic.tool"),
        usage("gpu", "gpu_runtime", "3.5", "gpu_hour", "synthetic.gpu"),
        usage("storage", "storage", "12", "gb_month", "synthetic.storage"),
        usage("egress", "egress", "8", "gib", "synthetic.egress"),
    ]


def test_hand_calculated_all_usage_kinds_allowance_and_cent_rounding(catalog):
    result = compute_budgets(
        [ComputeBudget(purpose="implementation", usage=complete_usage(), allowance=D("1.005"))], catalog,
    )[0]
    amounts = {line.usage_id: line.amount for line in result.lines}
    assert amounts == {
        "input": D("2.50"), "output": D("1.25"), "cached": D("0.50"), "calls": D("0.50"),
        "retries": D("0.075"), "tools": D("0.60"), "gpu": D("2.625"),
        "storage": D("0.24"), "egress": D("0.72"),
    }
    displays = {line.usage_id: line.display_amount for line in result.lines}
    assert displays["retries"] == D("0.08")
    assert displays["gpu"] == D("2.63")
    assert result.known_subtotal == D("9.01")
    assert result.display_known_subtotal == D("9.01")
    assert result.allowance == D("1.005") and result.display_allowance == D("1.01")
    assert result.total == D("10.015") and result.display_total == D("10.02")
    assert result.status == "calculated" and result.reasons == [] and result.currency == "USD"


def test_price_usage_resolves_archived_price_attribution(catalog):
    line = price_usage(complete_usage()[0], catalog)
    assert line.status == "calculated" and line.reason is None
    assert line.price_version == "synthetic.v1" and line.provider == "synthetic-provider"
    assert line.price_per_unit == D("0.00000125") and line.currency == "USD"
    assert line.amount == D("2.50") and line.display_amount == D("2.50")


@pytest.mark.parametrize("change,reason", [
    ({"quantity": None}, "quantity is unknown"),
    ({"price_id": None}, "price_id is not supplied"),
    ({"price_id": "synthetic.absent"}, "was not found"),
    ({"unit": "output_token"}, "does not match archived price unit"),
])
def test_unknowns_are_explicit_and_never_priced_as_zero(catalog, change, reason):
    raw = complete_usage()[0].model_dump(mode="python") | change
    line = price_usage(ComputeUsage.model_validate(raw), catalog)
    assert line.status == "not_calculated" and reason in line.reason
    assert line.amount is None and line.display_amount is None


def test_known_subtotal_survives_unknown_quantity_and_missing_price(catalog):
    entries = complete_usage()[:2]
    entries.append(usage("unknown", "tool_calls", None, "tool_call", "synthetic.tool"))
    entries.append(usage("unpriced", "calls", "10", "call", "synthetic.absent"))
    result = compute_budgets([ComputeBudget(purpose="operation", usage=entries)], catalog)[0]
    assert result.known_subtotal == D("3.75") and result.display_known_subtotal == D("3.75")
    assert result.total is None and result.display_total is None and result.status == "not_calculated"
    assert len(result.reasons) == 2
    assert "unknown: quantity is unknown" in result.reasons[0]
    assert "unpriced: archived price 'synthetic.absent' was not found" in result.reasons[1]
    assert [line.amount for line in result.lines[:2]] == [D("2.50"), D("1.25")]


def test_bundled_rate_and_included_component_are_rejected_across_purposes(catalog):
    budgets = [
        ComputeBudget(purpose="implementation", usage=[
            usage("bundle", "calls", "1", "bundle_call", "synthetic.bundle"),
        ]),
        ComputeBudget(purpose="operation", usage=[
            usage("included", "calls", "1", "included_call", "synthetic.included"),
        ]),
    ]
    with pytest.raises(EstimationError, match="duplicate bundled compute") as caught:
        compute_budgets(budgets, catalog)
    assert caught.value.status == "needs_review"
    assert "synthetic-suite" in str(caught.value)


def test_purpose_attribution_is_preserved(catalog):
    budgets = [ComputeBudget(purpose=purpose, usage=[entry]) for purpose, entry in zip(
        ("proposal", "implementation", "operation"), complete_usage()[:3],
    )]
    results = compute_budgets(budgets, catalog)
    assert [result.purpose for result in results] == ["proposal", "implementation", "operation"]
    assert [result.total for result in results] == [D("2.50"), D("1.25"), D("0.50")]


def test_empty_budget_is_known_zero_but_unpriced_known_quantity_is_not(catalog):
    empty = compute_budgets([ComputeBudget(purpose="proposal")], catalog)[0]
    assert empty.status == "calculated" and empty.total == D(0) and empty.display_total == D("0.00")
    unpriced = compute_budgets([ComputeBudget(purpose="proposal", usage=[
        usage("zero-quantity", "calls", "0", "call", None),
    ])], catalog)[0]
    assert unpriced.status == "not_calculated" and unpriced.total is None


@pytest.mark.parametrize("raw,display", [
    ("0.004" + "9" * 60, "0.00"),
    ("0.005", "0.01"),
    ("0.005" + "0" * 60 + "1", "0.01"),
])
def test_long_digit_line_multiplication_is_exact_before_half_up_cent_rounding(catalog, raw, display):
    from dataclasses import replace

    price = replace(catalog.prices["synthetic.input"], price_per_unit=D(raw))
    altered = replace(catalog, prices={**catalog.prices, price.price_id: price})
    line = price_usage(usage("boundary", "input_tokens", "1", "input_token", "synthetic.input"), altered)
    assert line.amount == D(raw)
    assert line.display_amount == D(display)


@pytest.mark.parametrize("raw,expected,display", [
    ("0.004" + "9" * 60, "0.014" + "9" * 59 + "7", "0.01"),
    ("0.005", "0.015", "0.02"),
    ("0.005" + "0" * 60 + "1", "0.015" + "0" * 60 + "3", "0.02"),
])
def test_long_digit_purpose_sum_is_exact_before_half_up_cent_rounding(catalog, raw, expected, display):
    from dataclasses import replace

    price = replace(catalog.prices["synthetic.input"], price_per_unit=D(raw))
    altered = replace(catalog, prices={**catalog.prices, price.price_id: price})
    entries = [usage(f"boundary-{index}", "input_tokens", "1", "input_token", "synthetic.input")
               for index in range(3)]
    result = compute_budgets([ComputeBudget(purpose="implementation", usage=entries)], altered)[0]
    assert result.known_subtotal == D(expected)
    assert result.total == D(expected)
    assert result.display_known_subtotal == D(display)
    assert result.display_total == D(display)
