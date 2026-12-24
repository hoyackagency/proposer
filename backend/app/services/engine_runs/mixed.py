# backend/app/services/engine_runs/mixed.py
"""The estimate stage of a run with work packages (Phase 2, MET-01, MET-04, and Phase 3 AI/risk scenarios).

Writes ``outputs.coverage`` and ``outputs.benchmarks`` as soon as they are known, so a run the ledger or the
benchmark stops still shows them; then ``outputs.estimate`` (the legacy keys plus ``method: mixed``) and
``outputs.packages``. Phase 3 adds client-safe AI, risk and uncertainty disclosures; compute budgets and delivery
economics remain internal. The rest of the pipeline (critical path, menu, target, client block) is shared with legacy."""

import logging
from dataclasses import replace
from datetime import date
from decimal import Decimal

from app.estimation.ai.catalog_loader import load_ai_catalog
from app.estimation.compute.budget import compute_budgets
from app.estimation.compute.catalog_loader import ComputePriceCatalog, load_compute_prices
from app.estimation.engine.crosscheck import bottom_up
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import EstimateOptions
from app.estimation.engine.schemas import FunctionList, ItemClassification
from app.estimation.methods.aggregate import (
    SFP_METHOD, MixedEstimate, Phase3EstimateInputs, assess_mixed_scope, estimate_mixed_scope,
)
from app.estimation.methods.benchmarks import BenchmarkDecision
from app.estimation.methods.catalog_loader import MethodCatalog
from app.estimation.methods.economics import ECONOMICS_CURRENCY, ECONOMICS_NOTE, row_economics
from app.estimation.methods.trace_mixed import build_mixed_trace
from app.estimation.registry import Registry
from app.estimation.risk.catalog_loader import RiskPolicy, load_risk_policy
from app.services.engine_runs.calendar import end_date
from app.services.engine_runs.critical_path import wait_aware_chain
from app.services.engine_runs.pipeline import PERCENTILES, jsonable, priced_percentile, recommend
from app.services.engine_runs.schemas import EngineRunInput
from app.services.pricing.sliding_rate import Plan, m_role

logger = logging.getLogger(__name__)

MIXED_TRACE_STOPPED = "the run stopped before the estimate"


def counting_edition(catalog: MethodCatalog) -> str:
    """The counting method edition the SFP engine implements, from the run's (archived) method catalog."""
    return catalog.policy.decisions["counting_edition"].value


def _benchmarks(decision: BenchmarkDecision | None) -> dict:
    if decision is None:
        return {"decision": None, "assessments": []}
    return {
        "decision": {"status": decision.status, "selected": decision.selected, "reason": decision.reason,
                     "normalization": jsonable(decision.normalization)},
        "assessments": jsonable(list(decision.assessments)),
    }


def _packages(inputs: EngineRunInput, mixed: MixedEstimate, catalog: MethodCatalog) -> list[dict]:
    entries = []
    for pkg, est in zip(inputs.packages, mixed.packages):
        entry = {
            "package_id": pkg.package_id, "title": pkg.title, "package_class": pkg.package_class, "method": pkg.method,
            "rationale": pkg.rationale, "alternatives_rejected": jsonable(pkg.alternatives_rejected),
            "r_ids": list(pkg.r_ids), "coverage": list(est.coverage), "base_hours": str(est.base_hours),
            "role_hours": {role: str(hours) for role, hours in est.role_hours.items()},
            "evidence_status": est.evidence_status, "warnings": list(est.warnings),
            "lines": jsonable(list(est.lines)), "comparables": jsonable(list(est.comparables)),
            "judgment_range": jsonable(est.judgment_range),
        }
        if pkg.method == SFP_METHOD:
            entry["size_sfp"] = str(mixed.sfp.size)
            entry["cohort_id"] = mixed.benchmark.selected
            entry["counting"] = {"method": "ifpug_sfp", "edition": counting_edition(catalog), "boundary": pkg.boundary}
        entries.append(entry)
    return entries


def _milestones(mixed: MixedEstimate, capped: bool = False) -> list[dict]:
    """{id, r_ids} per milestone; a capped non-story run also records the base hours the engine enforced the
    delivery-block cap on (internal only: the export check reads them, client milestones never carry them)."""
    out = [{"id": mid, "r_ids": list(group)} for mid, group in zip(mixed.milestone_ids, mixed.milestone_groups)]
    if capped:
        for entry, group in zip(out, mixed.milestone_groups, strict=True):
            entry["base_hours"] = str(sum((mixed.base_by_line[key] for key in group), Decimal(0)))
    return out


def mixed_trace(mixed: MixedEstimate, reg: Registry, classes: list[ItemClassification], state: str,
                adopted: str, compute: list[dict] | None = None, *, exact: bool = False) -> tuple[list[dict] | None, str | None]:
    """The mixed calculation trace as JSON-ready nodes, or why it could not be built. Never raises: the trace explains
    a run, it must not change one."""
    try:
        nodes = build_mixed_trace(mixed, reg, {c.item_id: c for c in classes}, state, adopted.replace(" ", "-"),
                                  compute=compute, exact=exact)
        return [node.model_dump(mode="json") for node in nodes], None
    except Exception as exc:  # noqa: BLE001 - any failure is recorded as a run warning
        logger.exception("mixed calculation trace failed")
        return None, f"{type(exc).__name__}: {exc}"


CONE_POLICY_LABEL = "Hoyack model policy; not calibrated forecast"


def _phase3_requested(inputs: EngineRunInput) -> bool:
    return any((inputs.ai is not None, inputs.risk_model is not None, bool(inputs.compute),
                inputs.quote_policy is not None, inputs.scenario is not None))


def _phase3_disclosures(inputs: EngineRunInput, mixed: MixedEstimate, policy: RiskPolicy, out: dict) -> None:
    simulation = mixed.simulation
    if inputs.ai is None:
        out["ai"] = None
    else:
        out["ai"] = {
            "adjustments": list(mixed.ai_adjustments),
            "use_status": "scenario_only" if any(
                detail["use_status"] == "scenario_only" for detail in mixed.ai_adjustments
            ) else "committed",
            "warnings": list(dict.fromkeys(
                warning for detail in mixed.ai_adjustments for warning in detail["warnings"]
            )),
        }
    if simulation is None:
        out["risk"] = None
        label = CONE_POLICY_LABEL
    else:
        out["risk"] = {
            "method": "monte_carlo",
            "model": jsonable(inputs.risk_model),
            "algorithm": simulation.algorithm,
            "quantile_rule": policy.quantile_rule,
            "allocation_rule": policy.allocation_rule,
            "trials": simulation.trials,
            "seed": simulation.seed,
            "totals": {f"P{p}": str(value) for p, value in simulation.totals.items()},
            "allocation_weights": {line: str(value) for line, value in simulation.allocation_weights.items()},
            "converged": simulation.converged,
            "convergence": {
                "converged": simulation.converged,
                "rule": policy.convergence_rule,
                "threshold": str(policy.convergence_threshold),
                "batches": {f"P{p}": jsonable(values) for p, values in simulation.batch_statistics.items()},
            },
            "use_status": simulation.use_status,
            "warnings": list(simulation.warnings),
        }
        label = policy.uncertainty_display
    quote_version = inputs.quote_policy.version if inputs.quote_policy is not None else policy.quote_version
    out["uncertainty"] = {
        "method": mixed.uncertainty_method,
        "label": label,
        "quote_policy": {"version": quote_version, "percentile": mixed.quote_percentile},
        "modeled_percentile": mixed.quote_percentile,
        "scenario_range": dict(out["estimate"]["hours"]),
        "measured_coverage": "not_assessed",
        "calibration": "not_validated",
        "use_status": mixed.use_status,
    }


def mixed_estimate_stage(inputs: EngineRunInput, requirements, adopted: FunctionList, classes: list[ItemClassification],
                         reg: Registry, plan: Plan, catalog: MethodCatalog, out: dict, *, ai_catalog=None,
                         risk_policy: RiskPolicy | None = None,
                         compute_prices: ComputePriceCatalog | None = None) -> tuple[MixedEstimate, Decimal]:
    options = EstimateOptions(
        development_type=inputs.estimate.development_type,
        activities_excluded=tuple(inputs.estimate.activities_excluded),
        priced_state=inputs.maturity.state,
        percentiles=PERCENTILES,
        include_optional=tuple(inputs.estimate.include_optional),
        strike=tuple(inputs.estimate.strike),
        delivery_block_cap_hours=inputs.delivery_block_cap_hours,
        story_points=inputs.bidding_methodology == "story_points",
        own_allowance=inputs.own_method.allowance_percent if inputs.own_method is not None else None,
    )
    if inputs.scenario is not None:
        driver = inputs.scenario.driver_data()
        if driver.kind == "sfp_size_multiplier":
            options = replace(options, scope_multiplier=driver.multiplier)
        elif driver.kind == "pdr_multiplier":
            options = replace(options, pdr_multiplier=driver.multiplier)
        elif driver.kind == "package_hours_multiplier":
            options = replace(options, package_hours_multipliers={driver.package_id: driver.multiplier})
    dependencies = {item.requirement.r_id: set(item.depends_on) for item in inputs.requirements if item.depends_on}
    scope = assess_mixed_scope(requirements, adopted, inputs.packages, inputs.exclusions, inputs.estimate.lane, reg,
                               catalog, options)
    out["coverage"] = scope.ledger.as_json()
    out["benchmarks"] = _benchmarks(scope.benchmark)
    phase3 = None
    if _phase3_requested(inputs):
        risk_policy = risk_policy or load_risk_policy()
        if inputs.quote_policy is not None and inputs.quote_policy.version != risk_policy.quote_version:
            raise EstimationError("quote policy version does not match the archived risk policy", status="needs_review")
        phase3 = Phase3EstimateInputs(
            ai_input=inputs.ai,
            ai_catalog=(ai_catalog or load_ai_catalog()) if inputs.ai is not None else None,
            risk_model=inputs.risk_model,
            risk_policy=risk_policy,
            quote_percentile=priced_percentile(inputs),
            preserve_legacy_ai=inputs.scenario is not None and inputs.scenario.preserve_legacy_ai,
        )
    if inputs.compute:
        priced_compute = compute_budgets(inputs.compute, compute_prices or load_compute_prices())
        out.setdefault("internal", {})["compute"] = jsonable(priced_compute)
    mixed = estimate_mixed_scope(scope, classes, reg, options, dependencies, phase3=phase3)
    if inputs.scenario is not None:
        mixed = replace(
            mixed,
            use_status="scenario_only",
            sensitivity=True,
            ai_adjustments=tuple({**detail, "use_status": "scenario_only"} for detail in mixed.ai_adjustments),
            simulation=None if mixed.simulation is None else replace(mixed.simulation, use_status="scenario_only"),
        )
        out["scenario"] = {**inputs.scenario.model_dump(mode="json"), "use_status": "scenario_only"}
    role_mix = m_role(mixed.role_hours, plan)
    out["estimate"] = {
        "method": "mixed",
        "size_sfp": None if mixed.size is None else str(mixed.size),
        "pdr": jsonable(mixed.sfp.pdr) if mixed.sfp is not None else None,
        "base_hours": str(mixed.base),
        "hours": {f"P{p}": str(mixed.displayed[p].total) for p in PERCENTILES},
        "requirement_hours": {f"P{p}": {k: str(h) for k, h in mixed.displayed[p].requirements.items()} for p in PERCENTILES},
        "role_hours": jsonable(mixed.role_hours),
        "m_role": str(role_mix),
        "milestones": _milestones(mixed, capped=inputs.delivery_block_cap_hours is not None
                                 and inputs.bidding_methodology != "story_points"),
        "flags": list(mixed.flags),
    }
    out["packages"] = _packages(inputs, mixed, catalog)
    if phase3 is not None:
        out["estimate"]["quote_percentile"] = mixed.quote_percentile
        out["estimate"]["use_status"] = mixed.use_status
        _phase3_disclosures(inputs, mixed, risk_policy, out)
    return mixed, role_mix


SCHEDULE_NOTE = "elapsed time only; effort hours are unchanged by waits, availability or target dates"
NEEDS_REVIEW = "Needs owner review before signature"


def _availability_floor(client: dict, mixed: MixedEstimate, cap, total_role_hours: Decimal) -> Decimal:
    """Weeks needed by the most constrained stated role, using this row's selected-percentile billed hours."""
    if mixed.uncertainty_method is None or not cap.role_availability or total_role_hours <= 0 or not client["priced"]:
        return Decimal(0)
    billed = Decimal(client["billed_hours"])
    return max(
        (billed * hours / total_role_hours / available
         for role, available in cap.role_availability.items()
         for hours in (mixed.role_hours.get(role, Decimal(0)),) if hours > 0),
        default=Decimal(0),
    )


def apply_schedule(inputs: EngineRunInput, mixed: MixedEstimate, client_rows: list[dict], internal_rows: list[dict],
                   out: dict) -> Decimal:
    """Package waits and, in Phase 3, role-availability floors extend elapsed time without changing effort or price.
    Owner-review shortages and Phase 2 output remain unchanged. Returns the fastest wait/availability-aware chain."""
    cap = inputs.capacity
    holidays = frozenset(cap.holidays)
    hours = dict(mixed.displayed[priced_percentile(inputs)].requirements)
    depends_on = {k: sorted(v) for k, v in mixed.dependencies.items()}
    waits = {pkg.package_id: pkg.wait_weeks for pkg in inputs.packages if pkg.package_id in hours and pkg.wait_weeks > 0}
    total_role_hours = sum(mixed.role_hours.values(), Decimal(0))
    for client, internal in zip(client_rows, internal_rows):
        internal["role_capacity_short"] = []
        if not client["priced"]:
            continue
        if mixed.use_status == "scenario_only":
            client["selectable"] = False
            client["advice"] = client["advice"] or NEEDS_REVIEW
        pace = Decimal(client["pace"])
        chain_weeks, _ = wait_aware_chain(hours, waits, depends_on, pace)
        weeks = Decimal(client["weeks"])
        availability = _availability_floor(client, mixed, cap, total_role_hours).quantize(Decimal("0.01"))
        # compared at the row's own 2-decimal precision, so rounding alone never reads as a wait
        client["waits_extend"] = chain_weeks.quantize(Decimal("0.01")) > weeks
        client["elapsed_weeks"] = str(max(weeks, chain_weeks.quantize(Decimal("0.01")), availability))
        if client["waits_extend"] or availability > weeks:
            client["end_date"] = end_date(cap.start_date, Decimal(client["elapsed_weeks"]), holidays).isoformat()
            client["meets_target"] = cap.target_date is not None and date.fromisoformat(client["end_date"]) <= cap.target_date
        if cap.role_availability and total_role_hours > 0:
            demand = {role: client["resources"] * pace * hours_ / total_role_hours for role, hours_ in mixed.role_hours.items()}
            internal["role_capacity_short"] = sorted(role for role, available in cap.role_availability.items()
                                                     if demand.get(role, Decimal(0)) > available)
            if internal["role_capacity_short"]:
                client["selectable"] = False
                client["advice"] = client["advice"] or NEEDS_REVIEW
    recommend(client_rows, inputs.commercial.approved_rate is not None)
    fastest = max(cap.paces)
    chain_weeks, chain = wait_aware_chain(hours, waits, depends_on, fastest)
    if mixed.uncertainty_method is not None and cap.role_availability:
        constrained = [max(chain_weeks, _availability_floor(client, mixed, cap, total_role_hours))
                       for client in client_rows if client["priced"] and Decimal(client["pace"]) == fastest]
        if constrained:
            chain_weeks = min(constrained)
    out["schedule"] = {"waits": {k: str(w) for k, w in waits.items()}, "chain": chain, "note": SCHEDULE_NOTE}
    if mixed.uncertainty_method is not None:
        out["schedule"]["percentile"] = mixed.quote_percentile
        out["schedule"]["percentile_label"] = f"modeled P{mixed.quote_percentile}"
    return chain_weeks


def add_economics(inputs: EngineRunInput, mixed: MixedEstimate, internal_rows: list[dict], out: dict,
                  currency: str = ECONOMICS_CURRENCY) -> None:
    """Internal economics (ECO-01) per priced menu row, under ``outputs.internal`` only. The price is what Hoyack keeps: the
    engine fee before the Upwork gross-up, or at an approved rate the charged fee less Upwork's share when the bid is
    Upwork-safe. The sell unit is the matching unit (the engine or floor unit, or the approved rate, on the same basis)."""
    rates = inputs.labor_cost.rates if inputs.labor_cost is not None else None
    implementation = next((entry for entry in out["internal"].get("compute", [])
                           if entry["purpose"] == "implementation"), None)
    rows = []
    for row in internal_rows:
        if "engine_fee" not in row:  # an unpriced row
            continue
        sell_unit = Decimal(row["sell_unit"]) if "sell_unit" in row else max(Decimal(row["engine_unit"]), Decimal(row["loaded_floor"]))
        economics = {"row_id": row["row_id"], **row_economics(
            mixed.role_hours, Decimal(row["billed_hours"]), Decimal(row["engine_fee"]), sell_unit, rates, inputs.costs,
            compute=implementation, currency=currency)}
        if mixed.uncertainty_method is not None:
            economics["priced_percentile"] = mixed.quote_percentile
        rows.append(economics)
    out["internal"]["economics"] = rows
    out["internal"]["economics_note"] = ECONOMICS_NOTE


CORRELATED_NOTE = ("derived from this run's own base hours (bottom_up(), JA CSRUH); repeatability-style diagnostic, "
                   "not an independent check")
GATE_MEANING = "agreement between repeated identification runs is repeatability, not independent validation"


def add_correlated_diagnostic(mixed: MixedEstimate, reg: Registry, out: dict) -> None:
    """The bottom-up cross-check of the run's own base hours, labelled a correlated diagnostic (MET-07), and the gate's
    meaning, under ``outputs.internal`` only. Neither is an independent check and neither records a check row."""
    rho = reg["rho.bottom_up"]
    result = bottom_up(mixed.base_by_line, mixed.cv_class_by_line, rho, reg)
    out["internal"]["correlated_diagnostic"] = {
        "independence": "correlated_diagnostic", "rho": str(rho), "mean": str(result.mean),
        "sigma": str(result.sigma), "percentiles": {f"P{p}": str(result.percentiles[p]) for p in (50, 70, 80)},
        "note": CORRELATED_NOTE,
    }
    out["internal"]["gate"] = {**out["internal"]["gate"], "meaning": GATE_MEANING}  # a copy: outputs.gate is unchanged
