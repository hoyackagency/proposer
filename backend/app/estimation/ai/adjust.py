"""Pure activity-level AI arithmetic and applicability/oversight validation."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal, DecimalException, InvalidOperation
from typing import Literal

from app.estimation.ai.catalog_loader import AiAssumption, AiCatalog
from app.estimation.ai.schemas import OVERSIGHT_KEYS, AiApplication, AiScenarioInput, AiTarget
from app.estimation.compute.budget import exact_product, exact_sum
from app.estimation.engine.errors import EstimationError
from app.estimation.methods.catalog_loader import Cohort
from app.estimation.methods.coverage import CoverageCell
from app.estimation.methods.packages import WorkPackageInput
from app.estimation.trace import EvidenceStatus, weakest

SFP_AI_ACTIVITIES = frozenset({"functional.specify", "functional.design", "functional.build"})
_OUTPUT_RATE = re.compile(r"\bper\s+(?:hour|day|week|month|sprint|iteration)\b", re.IGNORECASE)


def _invalid(message: str) -> EstimationError:
    return EstimationError(message, status="needs_review")


def _derived(label: str, operation: Callable[[], Decimal]) -> Decimal:
    try:
        result = operation()
    except DecimalException as exc:
        raise _invalid(f"derived AI adjustment arithmetic for {label} is outside the supported decimal range") from exc
    if not result.is_finite():
        raise _invalid(f"derived AI adjustment arithmetic for {label} produced nonfinite hours")
    return result


@dataclass(frozen=True)
class AiAdjustmentResult:
    target: AiTarget
    assumption_id: str
    assumption_version: str
    parameter_type: Literal["throughput_multiplier", "time_ratio"]
    effect: Decimal
    original_metric: str
    baseline_eligible: Decimal
    adjusted_eligible: Decimal
    unaffected: Decimal
    resultant: Decimal
    savings: Decimal
    added: Decimal
    evidence_status: EvidenceStatus
    use_status: Literal["committed", "scenario_only"]
    warnings: tuple[str, ...] = ()
    exact: bool = False

    @property
    def baseline(self) -> Decimal:
        return _derived(
            "baseline hours",
            lambda: exact_sum((self.baseline_eligible, self.unaffected)) if self.exact
            else self.baseline_eligible + self.unaffected,
        )

    @property
    def adjustment(self) -> Decimal:
        if self.adjusted_eligible == self.baseline_eligible:
            return Decimal(0)
        return _derived(
            "signed adjustment hours",
            lambda: exact_sum((self.adjusted_eligible, self.baseline_eligible.copy_negate())) if self.exact
            else self.adjusted_eligible - self.baseline_eligible,
        )


def _decimal(value: Decimal | str | int, label: str) -> Decimal:
    if isinstance(value, float):
        raise _invalid(f"{label} is an ambiguous binary float; use an explicit Decimal")
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise _invalid(f"{label} must be an explicit decimal")
    try:
        result = value if isinstance(value, Decimal) else Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise _invalid(f"{label} must be a decimal") from exc
    if not result.is_finite():
        raise _invalid(f"{label} must be finite")
    return result


def _nonnegative(value: Decimal | str | int, label: str) -> Decimal:
    result = _decimal(value, label)
    if result < 0:
        raise _invalid(f"{label} must be greater than or equal to zero")
    return result


def _effect(value: Decimal | str | int) -> Decimal:
    try:
        result = _decimal(value, "AI effect")
    except EstimationError as exc:
        if "finite" in str(exc):
            raise _invalid("AI effect must be finite and greater than zero") from exc
        raise
    if result <= 0:
        raise _invalid("AI effect must be finite and greater than zero")
    return result


def adjusted_hours(baseline: Decimal, parameter_type: str, effect: Decimal, *, exact: bool = False) -> Decimal:
    eligible = _nonnegative(baseline, "baseline eligible hours")
    factor = _effect(effect)
    if parameter_type not in ("throughput_multiplier", "time_ratio"):
        raise _invalid(f"unknown AI parameter_type {parameter_type!r}")
    if factor == 1:
        return eligible
    try:
        if parameter_type == "throughput_multiplier":
            result = eligible / factor
        else:
            result = exact_product(eligible, factor) if exact else eligible * factor
    except DecimalException as exc:
        raise _invalid("AI adjustment arithmetic is outside the supported decimal range") from exc
    if not result.is_finite():
        raise _invalid("AI adjustment produced nonfinite hours")
    return result


def _assumption(application: AiApplication, ai_catalog: AiCatalog) -> AiAssumption:
    try:
        return ai_catalog.assumptions[application.assumption_id]
    except KeyError as exc:
        raise _invalid(f"unknown AI assumption: {application.assumption_id}") from exc


def effective_parameters(application: AiApplication, ai_catalog: AiCatalog) -> tuple[str, Decimal]:
    assumption = _assumption(application, ai_catalog)
    if (application.parameter_type is None) != (application.effect is None):
        raise _invalid("parameter_type and effect overrides must be supplied together")
    parameter_type = application.parameter_type or assumption.parameter_type
    if parameter_type not in ("throughput_multiplier", "time_ratio"):
        raise _invalid(f"unknown AI parameter_type {parameter_type!r}")
    if application.parameter_type is not None and parameter_type != assumption.parameter_type:
        raise _invalid("parameter_type override must match the catalog assumption's parameter_type")
    effect = application.effect if application.effect is not None else assumption.effect
    return parameter_type, _effect(effect)


def _benchmark_inclusion(benchmark: Cohort | None) -> str | None:
    if benchmark is None:
        return None
    inclusion = benchmark.ai_inclusion
    if inclusion not in ("included", "excluded", "unknown"):
        raise _invalid(f"unknown benchmark AI inclusion {inclusion!r}")
    return inclusion


def _output_volume(assumption: AiAssumption) -> bool:
    metric = assumption.original_metric.lower()
    return bool(_OUTPUT_RATE.search(metric)) or "output volume" in metric or "output-volume" in metric


def application_warnings(application: AiApplication, benchmark: Cohort | None, ai_catalog: AiCatalog) -> tuple[str, ...]:
    assumption = _assumption(application, ai_catalog)
    warnings = []
    if _benchmark_inclusion(benchmark) == "unknown":
        warnings.append("Benchmark AI inclusion is unknown; the adjustment is scenario-only pending review")
    if _output_volume(assumption):
        warnings.append(
            f"output-volume transfer from {assumption.original_metric!r}; this is not a measured person-hour saving"
        )
    return tuple(warnings)


def scenario_only(application: AiApplication, benchmark: Cohort | None, ai_catalog: AiCatalog) -> bool:
    assumption = _assumption(application, ai_catalog)
    if application.applicability.status != "approved_for_offer":
        return True
    if _benchmark_inclusion(benchmark) == "unknown":
        return True
    return _output_volume(assumption) and application.applicability.status != "approved_for_offer"


def adjust_target(
    target: AiTarget,
    baseline_eligible: Decimal,
    unaffected: Decimal,
    application: AiApplication,
    ai_catalog: AiCatalog,
    *,
    benchmark: Cohort | None = None,
    baseline_evidence: EvidenceStatus | None = None,
    exact: bool = False,
) -> AiAdjustmentResult:
    eligible = _nonnegative(baseline_eligible, "baseline eligible hours")
    other = _nonnegative(unaffected, "unaffected hours")
    assumption = _assumption(application, ai_catalog)
    parameter_type, effect = effective_parameters(application, ai_catalog)
    adjusted = adjusted_hours(eligible, parameter_type, effect, exact=exact)
    resultant = _derived(
        "resultant hours", lambda: exact_sum((adjusted, other)) if exact else adjusted + other
    )
    _derived("baseline hours", lambda: exact_sum((eligible, other)) if exact else eligible + other)
    if adjusted == eligible:
        savings = adjustment = Decimal(0)
    else:
        savings = _derived(
            "signed savings hours",
            lambda: exact_sum((eligible, adjusted.copy_negate())) if exact else eligible - adjusted,
        )
        adjustment = _derived(
            "signed adjustment hours",
            lambda: exact_sum((adjusted, eligible.copy_negate())) if exact else adjusted - eligible,
        )
    added = max(adjustment, Decimal(0))
    assumption_evidence = "judgment" if application.effect is not None else assumption.evidence_status
    evidence = weakest([baseline_evidence, assumption_evidence])
    assert evidence is not None
    return AiAdjustmentResult(
        target=target,
        assumption_id=assumption.assumption_id,
        assumption_version=assumption.version,
        parameter_type=parameter_type,
        effect=effect,
        original_metric=assumption.original_metric,
        baseline_eligible=eligible,
        adjusted_eligible=adjusted,
        unaffected=other,
        resultant=resultant,
        savings=savings,
        added=added,
        evidence_status=evidence,
        use_status="scenario_only" if scenario_only(application, benchmark, ai_catalog) else "committed",
        warnings=application_warnings(application, benchmark, ai_catalog),
        exact=exact,
    )


def _validate_target(target: AiTarget, packages: dict[str, WorkPackageInput]) -> None:
    if target.package_id not in packages:
        raise _invalid(f"unknown AI target package: {target.package_id}")
    package = packages[target.package_id]
    if package.method == "sfp_parametric":
        if target.coverage_key not in SFP_AI_ACTIVITIES:
            raise _invalid("SFP AI coverage_key must be functional.specify, functional.design or functional.build")
        if target.r_id is None:
            raise _invalid("SFP AI target requires r_id")
        if target.r_id not in package.r_ids:
            raise _invalid(f"SFP AI target names unknown requirement: {target.r_id}")
        return
    if package.method != "bottom_up":
        raise _invalid("AI targeting requires sfp_parametric or bottom_up package decomposition")
    if target.r_id is not None:
        raise _invalid("non-SFP AI target takes no r_id")
    if target.coverage_key not in {line.coverage_key for line in package.lines}:
        raise _invalid(f"AI target coverage_key has no bottom_up line in {package.package_id}: {target.coverage_key}")


def _validate_oversight(
    application: AiApplication,
    assumption: AiAssumption,
    packages: dict[str, WorkPackageInput],
    oversight_cells: tuple[CoverageCell, ...],
) -> None:
    keys = [entry.key for entry in application.oversight]
    if len(keys) != len(OVERSIGHT_KEYS) or set(keys) != set(OVERSIGHT_KEYS) or len(set(keys)) != len(keys):
        raise _invalid("oversight must name every oversight key exactly once")
    for entry in application.oversight:
        source_covers = entry.key in assumption.measurement_boundary
        owners = sorted({
            cell.owner for cell in oversight_cells
            if cell.coverage_key == entry.key and cell.source == "package"
        })
        if entry.disposition == "source_included":
            if not source_covers:
                raise _invalid(f"{entry.key} is outside the source measurement boundary")
            if owners:
                raise _invalid(f"duplicate oversight for {entry.key}: source measurement and package coverage")
        elif entry.disposition == "package":
            if source_covers:
                raise _invalid(f"duplicate oversight for {entry.key}: source measurement and named package")
            if entry.package_id is None:
                raise _invalid(f"package oversight disposition for {entry.key} requires package_id")
            if entry.package_id not in packages:
                raise _invalid(f"unknown oversight package: {entry.package_id}")
            package = packages[entry.package_id]
            if package.package_class != "ai_oversight" or entry.key not in package.covers:
                raise _invalid(f"{entry.package_id} does not cover {entry.key}")
            if entry.package_id not in owners:
                raise _invalid(f"{entry.package_id} does not own {entry.key} in the coverage ledger")
            if len(owners) != 1:
                raise _invalid(f"duplicate oversight package coverage for {entry.key}")
        elif source_covers or owners:
            raise _invalid(f"contradictory oversight for {entry.key}: not_applicable conflicts with existing coverage")


def validate_applications(
    applications: AiScenarioInput | Iterable[AiApplication],
    packages: Iterable[WorkPackageInput],
    benchmark: Cohort | None,
    ai_catalog: AiCatalog,
    oversight_cells: Iterable[CoverageCell],
) -> None:
    package_list = list(packages)
    by_id = {package.package_id: package for package in package_list}
    if len(by_id) != len(package_list):
        raise _invalid("duplicate package ids")
    inclusion = _benchmark_inclusion(benchmark)
    cells = tuple(oversight_cells)
    entries = applications.applications if isinstance(applications, AiScenarioInput) else applications
    seen: set[tuple[str, str, str | None]] = set()
    for application in entries:
        assumption = _assumption(application, ai_catalog)
        effective_parameters(application, ai_catalog)
        if not application.transfer_rationale.strip():
            raise _invalid("AI transfer_rationale must be explicit")
        has_sfp_target = False
        for target in application.targets:
            _validate_target(target, by_id)
            has_sfp_target |= by_id[target.package_id].method == "sfp_parametric"
            identity = (target.package_id, target.coverage_key, target.r_id)
            if identity in seen:
                raise _invalid("overlapping AI target: " + ", ".join(part or "" for part in identity))
            seen.add(identity)
        if has_sfp_target and benchmark is None:
            raise _invalid("SFP AI validation requires benchmark AI-inclusion metadata")
        if has_sfp_target and inclusion == "included" and not (application.incremental_evidence or "").strip():
            raise _invalid(
                "benchmark is already AI-inclusive; separate incremental comparative evidence is required"
            )
        _validate_oversight(application, assumption, by_id, cells)
