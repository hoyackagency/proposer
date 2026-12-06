"""Decimal money helpers beside the float ones (design record 5.2 and 9.11)."""
from decimal import Decimal as D

import pytest

from app.services.pricing.money import _plain, round_cents, to_decimal

NOT_NUMBERS = (float("nan"), float("inf"), -float("inf"), 1e400, "NaN", "Infinity", "-Infinity", "sNaN",
               D("NaN"), D("sNaN"), D("-Infinity"), "abc", "", "0x10", "1,5", True, None, [1],
               "1e1000000000000000000", "1e-1000000000000000000000")  # exponents Decimal itself cannot hold
NOT_EXACT = (0.1 + 0.2, 1 / 3, " 5", "5 ", "5 000", "1_000", "\u0663")  # binary noise; text Decimal() would tidy up


def test_to_decimal_goes_through_str() -> None:
    assert to_decimal(0.1) == D("0.1") and to_decimal(3) == D(3) and to_decimal("78.125") == D("78.125")
    assert str(to_decimal(D("1.50"))) == "1.50" and to_decimal("1e3") == D(1000) and to_decimal("+.5") == D("0.5")
    assert to_decimal(1234567.89) == D("1234567.89") and to_decimal(1e15) == D("1E+15")


@pytest.mark.parametrize("bad", NOT_NUMBERS + NOT_EXACT, ids=repr)
def test_to_decimal_refuses_what_is_not_one_finite_exact_number(bad) -> None:
    with pytest.raises(ValueError):
        to_decimal(bad)


def test_round_cents_is_half_up_and_stays_decimal() -> None:
    assert str(round_cents(D("78.125"))) == "78.13"
    assert round_cents(D("2.675")) == D("2.68") and round_cents(D("-0.005")) == D("-0.01")
    assert str(round_cents(D("7110"))) == "7110.00" and round_cents(D("1E+25")) == D("1E+25")
    for bad in (D("NaN"), D("Infinity"), D("1E+26")):  # not finite, or more than 28 digits once it has cents
        with pytest.raises(ValueError):
            round_cents(bad)
    with pytest.raises(TypeError):
        round_cents(78.125)


def test_plain_drops_a_positive_exponent_only() -> None:
    assert str(_plain(D("1E+3"))) == "1000" and str(_plain(D("1.5E+2"))) == "150"
    assert str(_plain(D("1.50"))) == "1.50" and str(_plain(D("7"))) == "7" and str(_plain(D("0E+2"))) == "0"


@pytest.mark.parametrize("tail", ["x", ".x", "e", ".5e", "e+"])
def test_a_long_near_miss_is_refused_in_linear_time(tail) -> None:   # one request must not freeze the backend
    import time
    started = time.perf_counter()
    with pytest.raises(ValueError):
        to_decimal("9" * 100_000 + tail)
    assert time.perf_counter() - started < 1.0    # quadratic backtracking took minutes at this length


def test_a_zero_result_is_positive_zero() -> None:   # "-0.00" changes result_hash and reads oddly to a customer
    for tiny in ("-0.001", "-0.004999", "-0", "-0E+3", "-0.00"):
        assert str(round_cents(D(tiny))) == "0.00", tiny
    assert str(round_cents(D("-0.005"))) == "-0.01"            # a non-zero result keeps its sign
