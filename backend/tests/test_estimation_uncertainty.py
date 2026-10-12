"""Cone multipliers, means, allocation and the bottom-up cross-check (planning-suite spec 6.7, 6.8.1)."""

from decimal import Decimal

import pytest

from app.estimation.engine.crosscheck import bottom_up
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.uncertainty import allocate, flag_class, mean_multiplier, multiplier, normal_cdf
from app.estimation.registry import registry

REG = registry()
D = Decimal
Q = D("0.001")

CONE = {
    "ic": {10: "0.250", 20: "0.402", 50: "1.000", 70: "1.763", 80: "2.485", 90: "4.000", "mean": "1.795"},
    "apd": {10: "0.500", 20: "0.634", 50: "1.000", 70: "1.328", 80: "1.576", 90: "2.000", "mean": "1.158"},
    "rc": {10: "0.670", 20: "0.769", 50: "1.000", 70: "1.180", 80: "1.305", 90: "1.500", "mean": "1.052"},
    "uid": {10: "0.800", 20: "0.864", 50: "1.000", 70: "1.096", 80: "1.158", 90: "1.250", "mean": "1.015"},
}


@pytest.mark.parametrize("state", list(CONE))
def test_cone_multiplier_table(state: str) -> None:
    for p, expected in CONE[state].items():
        got = mean_multiplier(state, REG) if p == "mean" else multiplier(state, p, REG)
        assert got.quantize(Q) == D(expected), (state, p)


def test_rc_on_signature_uses_rc_band_and_unknown_states_raise() -> None:
    assert multiplier("rc_on_signature", 70, REG) == multiplier("rc", 70, REG)
    assert multiplier("rc", 70, REG).quantize(D("0.0000001")) == D("1.1804704")
    with pytest.raises(EstimationError):
        multiplier("design_complete", 70, REG)
    with pytest.raises(EstimationError):
        multiplier("rc", 95, REG)


def test_normal_cdf() -> None:
    assert normal_cdf(D(0)) == D("0.5")
    assert normal_cdf(D("1.2815516")).quantize(D("0.000001")) == D("0.900000")
    assert (normal_cdf(D("0.7")) + normal_cdf(D("-0.7"))).quantize(D("1E-20")) == D(1)


def test_flag_classes() -> None:
    assert [flag_class(n) for n in range(5)] == ["low", "medium", "high", "extra_high", "extra_high"]
    with pytest.raises(EstimationError):
        flag_class(5)


def test_allocation_sums_to_the_allowance_and_follows_cv_times_hours() -> None:
    shares = allocate({"R-001": D("100"), "R-002": D("100")}, {"R-001": D("0.1509"), "R-002": D("0.4743")}, D("50"))
    assert (shares["R-001"] + shares["R-002"]).quantize(D("1E-20")) == D("50")
    ratio = shares["R-002"] / shares["R-001"]
    assert ratio.quantize(D("1E-20")) == (D("0.4743") / D("0.1509")).quantize(D("1E-20"))


BASE_B = {"R-001": D("161.9752"), "R-002": D("274.6941"), "R-003": D("235.9482"), "R-004": D("235.9482"), "R-005": D("187.96")}
CLASSES = {"R-001": "low", "R-002": "medium", "R-003": "medium", "R-004": "medium", "R-005": "extra_high"}


def test_bottom_up_matches_appendix_b_phase_4() -> None:
    zero = bottom_up(BASE_B, CLASSES, D(0), REG)
    corr = bottom_up(BASE_B, CLASSES, REG["rho.bottom_up"], REG)
    assert zero.mean.quantize(D("0.1")) == D("1142.2")
    assert zero.sigma.quantize(D("0.1")) == D("152.3")
    assert zero.percentiles[80].quantize(D("0.1")) == D("1265.9")
    assert corr.sigma.quantize(D("0.1")) == D("216.3")
    assert corr.percentiles[80].quantize(D("0.1")) == D("1314.3")
