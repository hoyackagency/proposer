# backend/app/estimation/methods/calculators.py
"""Package calculators (MET-04, MET-06): bottom-up, analogy and expert judgment. Pure: no I/O.

Full precision throughout; displayed rounding is left to aggregation. The SFP method is built elsewhere."""

from dataclasses import dataclass
from decimal import Decimal

from app.estimation.compute.budget import exact_product, exact_sum
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import ROLES
from app.estimation.methods.packages import WorkPackageInput
from app.estimation.trace import weakest


@dataclass(frozen=True)
class LineResult:
    index: int
    coverage_key: str
    role: str
    quantity: Decimal
    unit: str
    hours_per_unit: Decimal
    hours: Decimal
    evidence_status: str


@dataclass(frozen=True)
class AdjustmentResult:
    delta_hours: Decimal
    evidence_status: str


@dataclass(frozen=True)
class ComparableResult:
    project_ref: str
    version: str
    actual_hours: Decimal
    adjusted_hours: Decimal
    actuals_status: str
    evidence_status: str
    adjustments: tuple[AdjustmentResult, ...] = ()


@dataclass(frozen=True)
class PackageEstimate:
    package_id: str
    method: str
    package_class: str
    base_hours: Decimal
    role_hours: dict[str, Decimal]
    coverage: tuple[str, ...]
    evidence_status: str
    lines: tuple[LineResult, ...] = ()
    comparables: tuple[ComparableResult, ...] = ()
    judgment_range: tuple[Decimal, Decimal, Decimal] | None = None
    warnings: tuple[str, ...] = ()
    role_split: dict[str, Decimal] | None = None   # analogy and expert judgment: the shares role_hours came from


def _split(base: Decimal, role_split: dict[str, Decimal]) -> dict[str, Decimal]:
    return {role: base * role_split.get(role, Decimal(0)) for role in ROLES}


def _bottom_up(pkg: WorkPackageInput, *, exact: bool = False) -> PackageEstimate:
    lines = tuple(LineResult(
        i, ln.coverage_key, ln.role, ln.quantity, ln.unit, ln.hours_per_unit,
        exact_product(ln.quantity, ln.hours_per_unit) if exact else ln.quantity * ln.hours_per_unit,
        ln.basis.status,
    ) for i, ln in enumerate(pkg.lines))
    if exact:
        role_hours = {role: exact_sum(line.hours for line in lines if line.role == role) for role in ROLES}
        base_hours = exact_sum(line.hours for line in lines)
    else:
        role_hours = {role: Decimal(0) for role in ROLES}
        for ln in lines:
            role_hours[ln.role] += ln.hours
        base_hours = sum((ln.hours for ln in lines), Decimal(0))
    return PackageEstimate(pkg.package_id, pkg.method, pkg.package_class, base_hours, role_hours, tuple(pkg.covers),
                           weakest(ln.evidence_status for ln in lines), lines=lines)


def _analogy(pkg: WorkPackageInput) -> PackageEstimate:
    who = pkg.package_id
    results: list[ComparableResult] = []
    warnings: list[str] = []
    for comp in pkg.comparables:
        label = f"{comp.project_ref} {comp.version}"
        if comp.actuals_status == "missing" or comp.actual_hours is None:
            raise EstimationError(f"analogy {who}: comparable {label} has no actual effort", status="needs_review")
        adjusted = comp.actual_hours + sum((a.delta_hours for a in comp.adjustments), Decimal(0))
        if adjusted <= 0:
            raise EstimationError(f"analogy {who}: comparable {label} has adjusted hours of {adjusted}, "
                                  "which must be greater than 0", status="needs_review")
        reviewed = comp.actuals_status == "reviewed"
        if not reviewed:
            warnings.append(f"{who}: actuals for {label} are not reviewed")
        evidence = weakest(["measured" if reviewed else "inferred", *(a.basis.status for a in comp.adjustments)])
        results.append(ComparableResult(comp.project_ref, comp.version, comp.actual_hours, adjusted,
                                        comp.actuals_status, evidence,
                                        tuple(AdjustmentResult(a.delta_hours, a.basis.status) for a in comp.adjustments)))
    base = sum((c.adjusted_hours for c in results), Decimal(0)) / len(results)
    return PackageEstimate(who, pkg.method, pkg.package_class, base, _split(base, pkg.role_split), tuple(pkg.covers),
                           weakest(c.evidence_status for c in results), comparables=tuple(results),
                           warnings=tuple(warnings), role_split=dict(pkg.role_split))


def _judgment(pkg: WorkPackageInput) -> PackageEstimate:
    j = pkg.judgment
    return PackageEstimate(pkg.package_id, pkg.method, pkg.package_class, j.likely_hours,
                           _split(j.likely_hours, pkg.role_split), tuple(pkg.covers), "judgment",
                           judgment_range=(j.low_hours, j.likely_hours, j.high_hours), role_split=dict(pkg.role_split))


def package_estimate(pkg: WorkPackageInput, *, exact: bool = False) -> PackageEstimate:
    if pkg.method == "bottom_up":
        return _bottom_up(pkg, exact=exact)
    if pkg.method == "analogy":
        return _analogy(pkg)
    if pkg.method == "expert_judgment":
        return _judgment(pkg)
    raise ValueError(f"{pkg.package_id}: method {pkg.method} is not handled by package_estimate")
