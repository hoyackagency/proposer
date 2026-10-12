"""Bottom-up correlated total, JA CSRUH method of moments (planning-suite spec 6.8.1). Shown, never priced."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.estimation.engine.uncertainty import z_value
from app.estimation.registry import Registry


@dataclass(frozen=True)
class BottomUp:
    rho: Decimal
    mean: Decimal
    sigma: Decimal
    percentiles: dict[int, Decimal]


def bottom_up(base_by_requirement: dict[str, Decimal], class_by_requirement: dict[str, str], rho: Decimal, reg: Registry) -> BottomUp:
    means = {r: reg[f"mf.{class_by_requirement[r]}"] * t for r, t in base_by_requirement.items()}
    sds = [reg[f"cv.{class_by_requirement[r]}"] * m for r, m in means.items()]
    total = sum(means.values(), Decimal(0))
    variance = (1 - rho) * sum((s * s for s in sds), Decimal(0)) + rho * sum(sds, Decimal(0)) ** 2
    s2 = (1 + variance / (total * total)).ln()
    mu = total.ln() - s2 / 2
    s = s2.sqrt()
    return BottomUp(rho, total, variance.sqrt(), {p: (mu + z_value(p, reg) * s).exp() for p in (50, 70, 80)})
