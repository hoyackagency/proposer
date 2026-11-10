"""Apply Phase 3 AI assumptions to immutable mixed-estimate activity and line copies."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING

from app.estimation.ai.adjust import AiAdjustmentResult, adjust_target, validate_applications
from app.estimation.ai.catalog_loader import AiCatalog
from app.estimation.ai.schemas import AiApplication, AiScenarioInput, AiTarget
from app.estimation.engine.activities import ACTIVITIES
from app.estimation.engine.estimate import Estimate, ItemEstimate, Phase3ActivityAi, ROLES, plan_line_hours, role_hours
from app.estimation.compute.budget import exact_sum
from app.estimation.engine.rounding import hierarchical_round
from app.estimation.engine.uncertainty import allocate
from app.estimation.methods.calculators import PackageEstimate
from app.estimation.trace import weakest

if TYPE_CHECKING:
    from app.estimation.methods.aggregate import MixedScope


@dataclass(frozen=True)
class AiMixedResult:
    sfp_estimate: Estimate | None
    package_estimates: tuple[PackageEstimate, ...]
    role_hours: dict[str, Decimal]
    details: tuple[dict, ...]

    @property
    def use_status(self) -> str:
        return "scenario_only" if any(d["use_status"] == "scenario_only" for d in self.details) else "committed"


def _formula(result: AiAdjustmentResult) -> str:
    if result.parameter_type == "throughput_multiplier":
        return "eligible_hours.divide_throughput_multiplier.v1"
    return "eligible_hours.multiply_time_ratio.v1"


def _detail(result: AiAdjustmentResult, application_index: int, **identity) -> dict:
    return {
        "target": result.target.model_dump(),
        **identity,
        "application_index": application_index,
        "assumption_id": result.assumption_id,
        "assumption_version": result.assumption_version,
        "parameter_type": result.parameter_type,
        "effect": str(result.effect),
        "original_metric": result.original_metric,
        "baseline_eligible": str(result.baseline_eligible),
        "adjusted_eligible": str(result.adjusted_eligible),
        "unaffected": str(result.unaffected),
        "baseline": str(result.baseline),
        "resultant": str(result.resultant),
        "savings": str(result.savings),
        "added": str(result.added),
        "adjustment": str(result.adjustment),
        "evidence_status": result.evidence_status,
        "use_status": result.use_status,
        "warnings": list(result.warnings),
        "formula": _formula(result),
        "assertion": f"ai.application.{application_index}.assumption",
    }


def _rebuild_sfp(estimate: Estimate, items: list[ItemEstimate]) -> Estimate:
    base_by_r = {
        r_id: sum((item.base for item in items if item.primary_r_id == r_id), Decimal(0))
        for r_id in estimate.base_by_requirement
    }
    base = sum(base_by_r.values(), Decimal(0))
    totals = {p: base * factor for p, factor in estimate.multipliers.items()}
    requirement_hours = {}
    for p in estimate.multipliers:
        shares = allocate(base_by_r, estimate.cv_by_requirement, totals[p] - base) if p != 50 else {
            r_id: Decimal(0) for r_id in base_by_r
        }
        requirement_hours[p] = {r_id: base_by_r[r_id] + shares[r_id] for r_id in base_by_r}
    item_hours = {
        p: {
            item.item_id: item.base + (requirement_hours[p][item.primary_r_id] - base_by_r[item.primary_r_id])
            * item.base / base_by_r[item.primary_r_id]
            for item in items
        }
        for p in estimate.multipliers
    }
    displayed = {
        p: hierarchical_round(
            [(mid, [(r_id, requirement_hours[p][r_id]) for r_id in group])
             for mid, group in zip(estimate.milestone_ids, estimate.milestone_groups)],
            estimate.rounding_quantum,
        )
        for p in estimate.multipliers
    }
    plan_displayed = None
    if estimate.plan is not None:
        plan_displayed = {
            p: hierarchical_round(
                [(milestone.milestone_id, [(line.key, plan_line_hours(items, item_hours[p], line)) for line in milestone.lines])
                 for milestone in estimate.plan],
                estimate.rounding_quantum,
            )
            for p in estimate.multipliers
        }
    return replace(
        estimate,
        ai_hours=sum((item.ai_hours for item in items), Decimal(0)),
        base=base,
        items=items,
        base_by_requirement=base_by_r,
        totals=totals,
        mean_hours=base * estimate.mean_multiplier,
        requirement_hours=requirement_hours,
        item_hours=item_hours,
        displayed=displayed,
        role_hours=role_hours(items),
        plan_displayed=plan_displayed,
    )


def _sfp_targets(
    applications: list[AiApplication], package_id: str,
) -> dict[tuple[str, str], list[tuple[int, AiApplication, AiTarget]]]:
    targets = {}
    for application_index, application in enumerate(applications):
        for target in application.targets:
            if target.package_id == package_id and target.r_id is not None:
                activity = target.coverage_key.removeprefix("functional.")
                targets.setdefault((target.r_id, activity), []).append((application_index, application, target))
    return targets


def _apply_sfp(
    estimate: Estimate,
    package: PackageEstimate,
    applications: list[AiApplication],
    catalog: AiCatalog,
    benchmark,
    details: list[dict],
) -> tuple[Estimate, PackageEstimate, tuple[AiAdjustmentResult, ...]]:
    targets = _sfp_targets(applications, package.package_id)
    results = []
    items = []
    for item in estimate.items:
        activities = dict(item.base_activity_hours)
        metadata = {}
        reduction = Decimal(0)
        for activity in ACTIVITIES:
            for application_index, application, target in targets.get((item.primary_r_id, activity), []):
                eligible = item.base_activity_hours[activity]
                result = adjust_target(
                    target, eligible, item.base - eligible, application, catalog,
                    benchmark=benchmark, baseline_evidence=package.evidence_status,
                )
                activities[activity] = result.adjusted_eligible
                reduction += result.savings
                results.append(result)
                details.append(_detail(result, application_index, item_id=item.item_id))
                metadata[activity] = Phase3ActivityAi(
                    reduction=result.savings, formula=_formula(result),
                    assertion=f"ai.application.{application_index}.assumption",
                )
        base = sum(activities.values(), Decimal(0))
        items.append(replace(
            item, ai_hours=reduction, base=base, base_activity_hours=activities, phase3_ai=metadata,
        ))
    adjusted = _rebuild_sfp(estimate, items)
    evidence = weakest([package.evidence_status, *(result.evidence_status for result in results)])
    warnings = tuple(dict.fromkeys((*package.warnings, *(warning for result in results for warning in result.warnings))))
    adjusted_package = replace(
        package, base_hours=adjusted.base, role_hours=dict(adjusted.role_hours),
        evidence_status=evidence, warnings=warnings,
    )
    return adjusted, adjusted_package, tuple(results)


def _apply_bottom_up(
    package: PackageEstimate,
    applications: list[AiApplication],
    catalog: AiCatalog,
    details: list[dict],
    *,
    exact: bool = False,
) -> PackageEstimate:
    targeted = False
    lines = list(package.lines)
    results = []
    for line_index, original in enumerate(package.lines):
        for application_index, application in enumerate(applications):
            for target in application.targets:
                if target.package_id != package.package_id or target.coverage_key != original.coverage_key:
                    continue
                targeted = True
                result = adjust_target(
                    target, original.hours, Decimal(0), application, catalog,
                    baseline_evidence=original.evidence_status, exact=exact,
                )
                lines[line_index] = replace(
                    original, hours=result.resultant, evidence_status=result.evidence_status,
                )
                results.append(result)
                details.append(_detail(result, application_index, line_index=line_index))
    if not targeted:
        return package
    if exact:
        roles = {role: exact_sum(line.hours for line in lines if line.role == role) for role in ROLES}
        base_hours = exact_sum(line.hours for line in lines)
    else:
        roles = {role: Decimal(0) for role in ROLES}
        for line in lines:
            roles[line.role] += line.hours
        base_hours = sum((line.hours for line in lines), Decimal(0))
    return replace(
        package,
        base_hours=base_hours,
        role_hours=roles,
        evidence_status=weakest(line.evidence_status for line in lines),
        lines=tuple(lines),
        warnings=tuple(dict.fromkeys((*package.warnings, *(warning for result in results for warning in result.warnings)))),
    )


def apply_mixed_ai(
    scope: MixedScope,
    sfp_estimate: Estimate | None,
    package_estimates: tuple[PackageEstimate, ...] | list[PackageEstimate],
    ai_input: AiScenarioInput,
    ai_catalog: AiCatalog,
    *,
    exact: bool = False,
) -> AiMixedResult:
    applications = list(ai_input.applications)
    validate_applications(applications, scope.packages, scope.benchmark_cohort, ai_catalog, scope.ledger.cells)
    if not applications:
        roles = {
            role: exact_sum(package.role_hours[role] for package in package_estimates) if exact
            else sum((package.role_hours[role] for package in package_estimates), Decimal(0))
            for role in ROLES
        }
        return AiMixedResult(sfp_estimate, tuple(package_estimates), roles, ())

    details: list[dict] = []
    adjusted_sfp = sfp_estimate
    adjusted_packages = []
    for package in package_estimates:
        if package.method == "sfp_parametric":
            adjusted_sfp, adjusted_package, _ = _apply_sfp(
                sfp_estimate, package, applications, ai_catalog, scope.benchmark_cohort, details,
            )
            adjusted_packages.append(adjusted_package)
        elif package.method == "bottom_up":
            adjusted_packages.append(_apply_bottom_up(package, applications, ai_catalog, details, exact=exact))
        else:
            adjusted_packages.append(package)
    roles = {
        role: exact_sum(package.role_hours[role] for package in adjusted_packages) if exact
        else sum((package.role_hours[role] for package in adjusted_packages), Decimal(0))
        for role in ROLES
    }
    return AiMixedResult(adjusted_sfp, tuple(adjusted_packages), roles, tuple(details))
