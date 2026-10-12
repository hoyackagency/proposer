"""Cone of uncertainty, percentiles, mean and allowance allocation (planning-suite spec 6.7.2-6.7.4)."""

from __future__ import annotations

from decimal import Decimal, localcontext

from app.estimation.engine.errors import EstimationError
from app.estimation.registry import Registry

STATES = ("ic", "apd", "rc", "uid")
FLAG_CLASSES = ("low", "medium", "high", "extra_high")


def _pi() -> Decimal:
    """pi to the current precision (the Python decimal documentation recipe)."""
    with localcontext() as ctx:
        ctx.prec += 2
        three = Decimal(3)
        last, t, s, n, na, d, da = 0, three, 3, 1, 0, 0, 24
        while s != last:
            last = s
            n, na = n + na, na + 8
            d, da = d + da, da + 32
            t = (t * n) / d
            s += t
    return +s


def normal_cdf(x: Decimal) -> Decimal:
    """Standard normal CDF (NORM.S.DIST) by its Taylor series, in Decimal."""
    with localcontext() as ctx:
        ctx.prec += 10
        tolerance = Decimal(10) ** -(ctx.prec - 2)
        term = x
        total = x
        n = 0
        while abs(term) > tolerance:
            n += 1
            term = term * x * x / (2 * n + 1)
            total += term
        result = Decimal(1) / 2 + (-(x * x) / 2).exp() / (2 * _pi()).sqrt() * total
    return +result


def z_value(percentile: int, reg: Registry) -> Decimal:
    table = {50: Decimal(0), 70: reg["z.p70"], 80: reg["z.p80"], 90: reg["z.p90"]}
    if percentile in table:
        return table[percentile]
    if 100 - percentile in table:
        return -table[100 - percentile]
    raise EstimationError(f"no z value for P{percentile}")


def _state(state: str) -> str:
    key = "rc" if state == "rc_on_signature" else state
    if key not in STATES:
        raise EstimationError(f"unknown maturity state {state!r}")
    return key


def sigmas(state: str, reg: Registry) -> tuple[Decimal, Decimal]:
    """(sigma_up, sigma_down) = (ln(high) / z90, ln(1/low) / z90)."""
    key = _state(state)
    z90 = reg["z.p90"]
    return reg[f"cone.{key}.high"].ln() / z90, (1 / reg[f"cone.{key}.low"]).ln() / z90


def multiplier(state: str, percentile: int, reg: Registry) -> Decimal:
    """H_p / B for the split lognormal centred on B."""
    up, down = sigmas(state, reg)
    z = z_value(percentile, reg)
    return (z * (up if z >= 0 else down)).exp()


def mean_multiplier(state: str, reg: Registry) -> Decimal:
    """Mean / B = exp(su^2/2) Phi(su) + exp(sd^2/2) Phi(-sd)."""
    up, down = sigmas(state, reg)
    return (up * up / 2).exp() * normal_cdf(up) + (down * down / 2).exp() * normal_cdf(-down)


def flag_class(flag_count: int) -> str:
    """K-FLAGMAP: 0/1/2/3-4 flags -> low/medium/high/extra_high."""
    if not 0 <= flag_count <= 4:
        raise EstimationError(f"flag count {flag_count} outside 0-4")
    return FLAG_CLASSES[min(flag_count, 3)]


def allocate(base_by_requirement: dict[str, Decimal], cv_by_requirement: dict[str, Decimal], allowance: Decimal) -> dict[str, Decimal]:
    """alloc_R = w_R x A_p with w_R = CV_R T_R / sum(CV_S T_S). Shares sum to A_p."""
    weights = {r: cv_by_requirement[r] * t for r, t in base_by_requirement.items()}
    total = sum(weights.values(), Decimal(0))
    if total == 0:
        raise EstimationError("allocation weights sum to zero")
    return {r: w / total * allowance for r, w in weights.items()}
