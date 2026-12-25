# backend/app/estimation/methods/aggregate.py
"""Mixed-method aggregation (MET-01, MET-04): an SFP package sized against one benchmark plus bottom-up, analogy and
expert-judgment packages, combined into one base, one uncertainty allocation and one milestone set. Phase 2 and no-risk
Phase 3 runs use the maturity cone; a Phase 3 risk model replaces it with aggregate Monte Carlo trial quantiles.

Pure: no I/O. The order is fixed (spec 6.1, Ruling P-A): scope, size the SFP scope and assess its benchmark, build
the coverage ledger with that benchmark's coverage, stop on ledger blocks, stop on a non-table benchmark, and only
then do effort arithmetic. ``assess_mixed_scope`` never raises for a block, so a stopped run can still show its
ledger; ``build_mixed_estimate`` is the two halves together."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from typing import Literal

from app.estimation.ai.adjust import validate_applications
from app.estimation.ai.catalog_loader import AiCatalog
from app.estimation.ai.mixed import apply_mixed_ai
from app.estimation.ai.schemas import AiScenarioInput
from app.estimation.compute.budget import exact_sum
from app.estimation.engine.activities import activities_in_scope
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import (
    ROLES, Estimate, EstimateOptions, _scope, build_estimate, positive_multiplier, require_percentile, scale_pdr,
)
from app.estimation.engine.milestones import epic_order, group_milestones, milestone_ids
from app.estimation.engine.rounding import DisplayedHours, hierarchical_round
from app.estimation.engine.schemas import FunctionList, ItemClassification, Requirement
from app.estimation.engine.sizing import base_function_list, sfp
from app.estimation.engine.uncertainty import FLAG_CLASSES, allocate, flag_class, multiplier
from app.estimation.methods.benchmarks import BenchmarkDecision, assess_benchmarks
from app.estimation.methods.calculators import PackageEstimate, package_estimate
from app.estimation.methods.catalog_loader import Cohort, MethodCatalog
from app.estimation.methods.coverage import CoverageLedger, build_ledger
from app.estimation.methods.packages import Exclusion, WorkPackageInput
from app.estimation.registry import Registry
from app.estimation.risk.catalog_loader import RiskPolicy
from app.estimation.risk.schemas import RiskModelInput
from app.estimation.risk.simulation import SIMULATION_CONTEXT, SimulationResult, simulate
from app.estimation.trace import weakest

SFP_METHOD = "sfp_parametric"
# SFP item counts are identified from the source text (inferred), the rate is a published benchmark, and the
# benchmark's size unit is reached through a rated conversion: the weakest of the three (BOE-03).
SFP_BASE_EVIDENCE = ("inferred", "published")


@dataclass(frozen=True)
class MixedScope:
    """Everything known before effort arithmetic: the scope, the SFP scope's size, its benchmark and the ledger."""

    scoped: tuple[Requirement, ...]
    in_scope_r_ids: tuple[str, ...]
    sfp_package: WorkPackageInput | None
    sfp_requirements: tuple[Requirement, ...]
    sfp_function_list: FunctionList | None
    sfp_size: Decimal | None
    sfp_activities: tuple[str, ...]
    size: Decimal | None
    benchmark: BenchmarkDecision | None
    benchmark_cohort: Cohort | None
    ledger: CoverageLedger
    packages: tuple[WorkPackageInput, ...]


@dataclass(frozen=True)
class Phase3EstimateInputs:
    ai_input: AiScenarioInput | None = None
    ai_catalog: AiCatalog | None = None
    risk_model: RiskModelInput | None = None
    risk_policy: RiskPolicy | None = None
    quote_percentile: int = 70
    preserve_legacy_ai: bool = False


@dataclass(frozen=True)
class MixedEstimate:
    packages: tuple[PackageEstimate, ...]          # input order; the SFP package has method sfp_parametric
    sfp: Estimate | None
    benchmark: BenchmarkDecision | None
    ledger: CoverageLedger
    line_order: list[str]                          # SFP R-ids in requirement order, then packages in input order
    line_package: dict[str, str]                   # line key -> package id
    base_by_line: dict[str, Decimal]
    cv_class_by_line: dict[str, str]
    cv_by_line: dict[str, Decimal]
    state: str
    multipliers: dict[int, Decimal]
    totals: dict[int, Decimal]
    line_hours: dict[int, dict[str, Decimal]]
    milestone_groups: list[list[str]]
    milestone_ids: list[str]
    displayed: dict[int, DisplayedHours]
    role_hours: dict[str, Decimal]
    base: Decimal
    size: Decimal | None                           # SFP of the whole in-scope function list, reported for information
    dependencies: dict[str, set[str]]              # line key -> line keys it waits for (requirements and packages)
    ai_adjustments: tuple[dict, ...] = ()
    simulation: SimulationResult | None = None
    quote_percentile: int = 70
    use_status: Literal["committed", "scenario_only"] = "committed"
    uncertainty_method: Literal["maturity_cone", "monte_carlo"] | None = None
    own_allowance: Decimal | None = None  # percent, from the firm's own method
    risk_model: RiskModelInput | None = None
    risk_policy: RiskPolicy | None = None
    sensitivity: bool = False

    @property
    def flags(self) -> tuple[str, ...]:
        return self.sfp.flags if self.sfp is not None else ()

    def displayed_milestone_requirements(self, percentile: int) -> list[tuple[str, list[tuple[str, Decimal]]]]:
        """(milestone id, [(line key, displayed hours)]) in the order pricing reads them."""
        require_percentile(percentile, self.displayed)
        shown = self.displayed[percentile]
        return [(mid, [(key, shown.requirements[key]) for key in group])
                for mid, group in zip(self.milestone_ids, self.milestone_groups)]


def _sfp_list(function_list: FunctionList, r_ids: set[str]) -> FunctionList:
    return FunctionList(
        logical_files=[lf for lf in function_list.logical_files if lf.primary_r_id in r_ids],
        elementary_processes=[ep for ep in function_list.elementary_processes if ep.primary_r_id in r_ids],
    )


def _out_of_scope_reasons(requirements: list[Requirement], options: EstimateOptions) -> dict[str, str]:
    """Why each R-id outside the priced scope is out of it, in the words the ledger uses."""
    reasons = {}
    for r in requirements:
        if r.r_id in options.strike:
            reasons[r.r_id] = "struck"
        elif r.withdrawn:
            reasons[r.r_id] = "withdrawn"
        elif r.provenance == "optional" and r.r_id not in options.include_optional:
            reasons[r.r_id] = "optional and not included"
    return reasons


def assess_mixed_scope(requirements: list[Requirement], function_list: FunctionList, packages: list[WorkPackageInput],
                       exclusions: list[Exclusion], lane: str, reg: Registry, catalog: MethodCatalog,
                       options: EstimateOptions) -> MixedScope:
    """Scope, SFP sizing, benchmark applicability and the coverage ledger. Raises only for invalid scope edits."""
    scoped = _scope(requirements, options)
    in_scope = tuple(r.r_id for r in scoped if r.provenance != "optional" and not r.withdrawn)
    base_list = base_function_list(function_list, scoped)
    scope_multiplier = positive_multiplier(options.scope_multiplier, "scope multiplier")
    size = sfp(base_list, reg) * scope_multiplier if base_list.items() else None
    sfp_package = next((p for p in packages if p.method == SFP_METHOD), None)
    sfp_requirements: tuple[Requirement, ...] = ()
    sfp_function_list = sfp_size = decision = None
    benchmark_cohort = None
    sfp_activities: tuple[str, ...] = ()
    includes: tuple[str, ...] = ()
    unsized: dict[str, str] = {}
    if sfp_package is not None:
        ids = set(sfp_package.r_ids)
        sfp_requirements = tuple(r for r in scoped if r.r_id in ids)
        sfp_function_list = _sfp_list(function_list, ids)
        sfp_base = base_function_list(sfp_function_list, list(sfp_requirements))
        sized = {item.primary_r_id for item in sfp_base.items()}
        unsized = {r: sfp_package.package_id for r in dict.fromkeys(sfp_package.r_ids) if r in in_scope and r not in sized}
        sfp_size = sfp(sfp_base, reg) * scope_multiplier
        decision = assess_benchmarks(sfp_size, options.development_type, options.resources, catalog, reg,
                                     requested=sfp_package.cohort_id)
        if decision.selection is not None:
            decision = replace(decision, selection=scale_pdr(decision.selection, options.pdr_multiplier))
        sfp_activities = activities_in_scope(options.activities_excluded)
        if decision.selected is not None:
            benchmark_cohort = next(c for c in catalog.cohorts if c.cohort_id == decision.selected)
            includes = benchmark_cohort.includes
    ledger = build_ledger(list(packages), list(in_scope), sfp_activities, includes, list(exclusions), lane, catalog,
                          out_of_scope_reasons=_out_of_scope_reasons(requirements, options), unsized=unsized)
    return MixedScope(tuple(scoped), in_scope, sfp_package, sfp_requirements, sfp_function_list, sfp_size,
                      sfp_activities, size, decision, benchmark_cohort, ledger, tuple(packages))


def _require_clear(scope: MixedScope) -> None:
    """Ledger blocks first, then the benchmark status (Ruling P-A); both before any effort arithmetic."""
    blocks = scope.ledger.blocking()
    if blocks:
        raise EstimationError("coverage ledger: " + "; ".join(i.message for i in blocks), status="needs_review")
    if scope.benchmark is not None and scope.benchmark.status != "table":
        raise EstimationError(scope.benchmark.reason, status=scope.benchmark.status)


def _package_cv_class(pkg: WorkPackageInput, by_id: dict[str, Requirement]) -> str:
    """Policy package_cv_class (P6): the highest flag class among the linked requirements, low when it links none."""
    classes = [flag_class(by_id[r].flags.count()) for r in pkg.r_ids if r in by_id]
    return max(classes, key=FLAG_CLASSES.index) if classes else "low"


def _line_dependencies(scope: MixedScope, sfp_lines: list[str], line_order: list[str],
                       depends_on: dict[str, set[str]]) -> dict[str, set[str]]:
    """Requirement and package dependencies as line-to-line edges. An R-id resolves to its own SFP line or to the
    line of the non-SFP functional package that owns it; the SFP package id resolves to every SFP line. Names that
    price nothing (struck, withdrawn, no items) resolve to no line; an edge from a line to itself is dropped."""
    lines = set(line_order)
    sfp_id = scope.sfp_package.package_id if scope.sfp_package is not None else None
    owner = {r: p.package_id for p in scope.packages
             if p.method != SFP_METHOD and p.package_class == "functional" for r in p.r_ids}

    def resolve(name: str) -> list[str]:
        if name == sfp_id:
            return list(sfp_lines)
        if name in lines:
            return [name]
        if name in owner and owner[name] in lines:
            return [owner[name]]
        return []

    edges: dict[str, set[str]] = {}

    def link(sources: list[str], targets: list[str]) -> None:
        for src in sources:
            for dst in targets:
                if dst != src:
                    edges.setdefault(src, set()).add(dst)

    for r_id, deps in depends_on.items():
        for dep in deps:
            link(resolve(r_id), resolve(dep))
    for pkg in scope.packages:
        for dep in pkg.depends_on:
            link(resolve(pkg.package_id), resolve(dep))
    return edges


def _scale_package(pkg: WorkPackageInput, factor: Decimal) -> WorkPackageInput:
    factor = positive_multiplier(factor, f"package hours multiplier for {pkg.package_id}")
    if factor == 1:
        return pkg
    if pkg.method == SFP_METHOD:
        raise EstimationError("SFP package hours multipliers are not supported; use scope or PDR multipliers",
                              status="needs_review")
    if pkg.method == "bottom_up":
        lines = [line.model_copy(update={"hours_per_unit": line.hours_per_unit * factor}) for line in pkg.lines]
        return pkg.model_copy(update={"lines": lines})
    if pkg.method == "analogy":
        comparables = []
        for comparable in pkg.comparables:
            adjustments = [adjustment.model_copy(update={"delta_hours": adjustment.delta_hours * factor})
                           for adjustment in comparable.adjustments]
            comparables.append(comparable.model_copy(update={
                "actual_hours": None if comparable.actual_hours is None else comparable.actual_hours * factor,
                "adjustments": adjustments,
            }))
        return pkg.model_copy(update={"comparables": comparables})
    judgment = pkg.judgment.model_copy(update={
        "low_hours": pkg.judgment.low_hours * factor,
        "likely_hours": pkg.judgment.likely_hours * factor,
        "high_hours": pkg.judgment.high_hours * factor,
    })
    return pkg.model_copy(update={"judgment": judgment})


def estimate_mixed_scope(scope: MixedScope, classifications: list[ItemClassification], reg: Registry,
                         options: EstimateOptions, depends_on: dict[str, set[str]] | None = None,
                         ai_input: AiScenarioInput | None = None, ai_catalog: AiCatalog | None = None,
                         phase3: Phase3EstimateInputs | None = None) -> MixedEstimate:
    """Effort, percentiles, allocation, milestones and display for an assessed scope; stops on its blocks first."""
    _require_clear(scope)
    phase3_active = phase3 is not None or ai_input is not None
    risk_model = risk_policy = None
    quote_percentile = 70
    if phase3 is not None:
        if ai_input is not None or ai_catalog is not None:
            raise EstimationError("pass Phase 3 AI inputs either directly or in the bundle, not both", status="needs_review")
        ai_input, ai_catalog = phase3.ai_input, phase3.ai_catalog
        risk_model, risk_policy = phase3.risk_model, phase3.risk_policy
        quote_percentile = phase3.quote_percentile
    if quote_percentile not in options.percentiles:
        raise EstimationError(f"quote percentile P{quote_percentile} was not computed", status="needs_review")
    if risk_model is not None and risk_policy is None:
        raise EstimationError("Phase 3 Monte Carlo calculation requires its archived risk policy", status="needs_review")
    if ai_input is not None:
        if ai_catalog is None:
            raise EstimationError("Phase 3 AI calculation requires its archived catalog", status="needs_review")
        validate_applications(ai_input.applications, scope.packages, scope.benchmark_cohort, ai_catalog, scope.ledger.cells)
    package_multipliers = options.package_hours_multipliers
    unknown_multipliers = set(package_multipliers) - {pkg.package_id for pkg in scope.packages}
    if unknown_multipliers:
        raise EstimationError("unknown package hours multiplier target: " + ", ".join(sorted(unknown_multipliers)),
                              status="needs_review")
    sfp_estimate: Estimate | None = None
    estimates: list[PackageEstimate] = []
    for pkg in scope.packages:
        if pkg.method != SFP_METHOD:
            estimates.append(package_estimate(
                _scale_package(pkg, package_multipliers.get(pkg.package_id, Decimal(1))), exact=options.story_points
            ))
            continue
        if pkg.package_id in package_multipliers:
            _scale_package(pkg, package_multipliers[pkg.package_id])
        # Strike and include were applied by _scope; the sub-estimate sees the scoped SFP requirements only.
        sub_options = replace(
            options, strike=(), include_optional=(), dependencies=None, milestone_groups=None, milestone_plan=None,
            legacy_ai=not phase3_active or (phase3 is not None and phase3.preserve_legacy_ai), pdr_multiplier=Decimal(1),
        )
        sfp_estimate = build_estimate(list(scope.sfp_requirements), scope.sfp_function_list, classifications, reg,
                                      sub_options, pdr_override=scope.benchmark.selection)
        coverage = tuple(f"functional.{a}" for a in scope.sfp_activities)
        estimates.append(PackageEstimate(pkg.package_id, SFP_METHOD, pkg.package_class, sfp_estimate.base,
                                         dict(sfp_estimate.role_hours), coverage,
                                         weakest([*SFP_BASE_EVIDENCE, scope.benchmark.normalization.evidence_status])))
    ai_adjustments: tuple[dict, ...] = ()
    if ai_input is not None:
        adjusted = apply_mixed_ai(scope, sfp_estimate, estimates, ai_input, ai_catalog, exact=options.story_points)
        sfp_estimate, estimates, ai_adjustments = adjusted.sfp_estimate, list(adjusted.package_estimates), adjusted.details
    if options.delivery_block_cap_hours is not None:
        cap = options.delivery_block_cap_hours
        if sfp_estimate is not None:
            oversized_requirements = [
                r_id for r_id, hours in sfp_estimate.base_by_requirement.items() if hours > cap
            ]
            if oversized_requirements:
                raise EstimationError(
                    f"requirements exceed the {cap}-hour delivery-block cap; decompose them explicitly: "
                    + ", ".join(oversized_requirements),
                    status="needs_review",
                )
        for estimate in estimates:
            if estimate.base_hours > cap:
                raise EstimationError(
                    f"{estimate.package_id} has {estimate.base_hours} hours, exceeding the {cap}-hour delivery-block cap; "
                    "decompose it explicitly", status="needs_review",
                )
            oversized_lines = [line for line in estimate.lines if line.hours > cap]
            if oversized_lines:
                raise EstimationError(
                    f"{estimate.package_id} has a task over the {cap}-hour delivery-block cap; decompose it explicitly",
                    status="needs_review",
                )
    sfp_lines = list(sfp_estimate.base_by_requirement) if sfp_estimate is not None else []
    line_order = [*sfp_lines, *(e.package_id for e in estimates if e.method != SFP_METHOD)]
    line_package = {r: scope.sfp_package.package_id for r in sfp_lines}
    line_package.update({e.package_id: e.package_id for e in estimates if e.method != SFP_METHOD})
    by_pkg = {e.package_id: e for e in estimates}
    base_by_line = {r: sfp_estimate.base_by_requirement[r] for r in sfp_lines}
    base_by_line.update({k: by_pkg[k].base_hours for k in line_order[len(sfp_lines):]})
    req_by_id = {r.r_id: r for r in scope.scoped}
    pkg_by_id = {p.package_id: p for p in scope.packages}
    cv_class = {r: sfp_estimate.cv_class_by_requirement[r] for r in sfp_lines}
    cv_class.update({k: _package_cv_class(pkg_by_id[k], req_by_id) for k in line_order[len(sfp_lines):]})
    cv = {k: reg[f"cv.{c}"] for k, c in cv_class.items()}
    base = exact_sum(base_by_line.values()) if options.story_points else sum(base_by_line.values(), Decimal(0))
    simulation = None
    if risk_model is not None:
        with localcontext(SIMULATION_CONTEXT):
            simulation = simulate(base_by_line, line_package, risk_model, risk_policy)
            totals = dict(simulation.totals)
            mults = {p: totals[p] / base for p in options.percentiles}
            line_hours = {
                p: {
                    line: base_by_line[line] + simulation.allocation_weights[line] * (totals[p] - base)
                    for line in line_order
                }
                for p in options.percentiles
            }
    else:
        own = None if options.own_allowance is None else 1 + options.own_allowance / 100
        mults = {p: multiplier(options.priced_state, p, reg) if own is None or p == 50 else own for p in options.percentiles}
        totals = {p: base if options.story_points and p == 50 else base * m for p, m in mults.items()}
        line_hours = {}
        for p in options.percentiles:
            if options.story_points and p == 50:
                line_hours[p] = dict(base_by_line)
                continue
            shares = allocate(base_by_line, cv, totals[p] - base) if p != 50 else {k: Decimal(0) for k in line_order}
            line_hours[p] = {k: base_by_line[k] + shares[k] for k in line_order}
    dependencies = _line_dependencies(scope, sfp_lines, line_order, depends_on or {})
    milestone_cap = options.delivery_block_cap_hours or reg["milestone.cut_hours"]
    groups = group_milestones(
        epic_order(line_order, dependencies), base_by_line, milestone_cap, exact=options.story_points
    )
    ids = milestone_ids(groups)
    position = {k: i for i, k in enumerate(line_order)}
    groups = [sorted(g, key=position.__getitem__) for g in groups]
    if options.delivery_block_cap_hours is not None:
        cap = options.delivery_block_cap_hours
        for milestone_id, group in zip(ids, groups, strict=True):
            hours = exact_sum(base_by_line[key] for key in group) if options.story_points else sum(
                (base_by_line[key] for key in group), Decimal(0)
            )
            if hours > cap:
                raise EstimationError(
                    f"{milestone_id} has {hours} hours, exceeding the {cap}-hour delivery-block cap; "
                    "decompose it explicitly",
                    status="needs_review",
                )
    quantum = reg["rounding.hours_quantum"]
    displayed = {p: hierarchical_round([(mid, [(k, line_hours[p][k]) for k in g]) for mid, g in zip(ids, groups)], quantum)
                 for p in options.percentiles}
    role_hours = {
        role: exact_sum(e.role_hours[role] for e in estimates) if options.story_points
        else sum((e.role_hours[role] for e in estimates), Decimal(0))
        for role in ROLES
    }
    scenario_only = any(detail["use_status"] == "scenario_only" for detail in ai_adjustments) or (
        simulation is not None and simulation.use_status == "scenario_only"
    )
    return MixedEstimate(
        packages=tuple(estimates), sfp=sfp_estimate, benchmark=scope.benchmark, ledger=scope.ledger,
        line_order=line_order, line_package=line_package, base_by_line=base_by_line, cv_class_by_line=cv_class,
        cv_by_line=cv, state=options.priced_state, multipliers=mults, totals=totals, line_hours=line_hours,
        milestone_groups=groups, milestone_ids=ids, displayed=displayed, role_hours=role_hours, base=base,
        size=scope.size, dependencies=dependencies, ai_adjustments=ai_adjustments, simulation=simulation,
        quote_percentile=quote_percentile, use_status="scenario_only" if scenario_only else "committed",
        own_allowance=options.own_allowance,
        uncertainty_method=("monte_carlo" if simulation is not None else "maturity_cone") if phase3_active else None,
        risk_model=risk_model, risk_policy=risk_policy,
    )


def build_mixed_estimate(requirements: list[Requirement], function_list: FunctionList,
                         classifications: list[ItemClassification], packages: list[WorkPackageInput],
                         exclusions: list[Exclusion], lane: str, reg: Registry, catalog: MethodCatalog,
                         options: EstimateOptions, depends_on: dict[str, set[str]] | None = None,
                         ai_input: AiScenarioInput | None = None, ai_catalog: AiCatalog | None = None,
                         phase3: Phase3EstimateInputs | None = None) -> MixedEstimate:
    """Deterministic hours for a run with work packages. Raises EstimationError (with the run status) on a ledger
    block, a non-table benchmark, a dependency cycle or an invalid package."""
    scope = assess_mixed_scope(requirements, function_list, packages, exclusions, lane, reg, catalog, options)
    return estimate_mixed_scope(scope, classifications, reg, options, depends_on, ai_input, ai_catalog, phase3)
