# backend/app/services/engine_runs/mixed.py
"""The estimate stage of a run with work packages (Phase 2, MET-01, MET-04).

Writes ``outputs.coverage`` and ``outputs.benchmarks`` as soon as they are known, so a run the ledger or the
benchmark stops still shows them; then ``outputs.estimate`` (the legacy keys plus ``method: mixed``) and
``outputs.packages``. The rest of the pipeline (critical path, menu, target, client block) is shared with legacy."""

import logging
from decimal import Decimal

from app.estimation.engine.estimate import EstimateOptions
from app.estimation.engine.schemas import FunctionList, ItemClassification
from app.estimation.methods.aggregate import SFP_METHOD, MixedEstimate, assess_mixed_scope, estimate_mixed_scope
from app.estimation.methods.benchmarks import BenchmarkDecision
from app.estimation.methods.catalog_loader import MethodCatalog
from app.estimation.methods.trace_mixed import build_mixed_trace
from app.estimation.registry import Registry
from app.services.engine_runs.pipeline import PERCENTILES, jsonable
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


def _milestones(mixed: MixedEstimate) -> list[dict]:
    return [{"id": mid, "r_ids": list(group)} for mid, group in zip(mixed.milestone_ids, mixed.milestone_groups)]


def mixed_trace(mixed: MixedEstimate, reg: Registry, classes: list[ItemClassification], state: str,
                adopted: str) -> tuple[list[dict] | None, str | None]:
    """The mixed calculation trace as JSON-ready nodes, or why it could not be built. Never raises: the trace explains
    a run, it must not change one."""
    try:
        nodes = build_mixed_trace(mixed, reg, {c.item_id: c for c in classes}, state, adopted.replace(" ", "-"))
        return [node.model_dump(mode="json") for node in nodes], None
    except Exception as exc:  # noqa: BLE001 - any failure is recorded as a run warning
        logger.exception("mixed calculation trace failed")
        return None, f"{type(exc).__name__}: {exc}"


def mixed_estimate_stage(inputs: EngineRunInput, requirements, adopted: FunctionList, classes: list[ItemClassification],
                         reg: Registry, plan: Plan, catalog: MethodCatalog, out: dict) -> tuple[MixedEstimate, Decimal]:
    options = EstimateOptions(
        development_type=inputs.estimate.development_type,
        activities_excluded=tuple(inputs.estimate.activities_excluded),
        priced_state=inputs.maturity.state,
        percentiles=PERCENTILES,
        include_optional=tuple(inputs.estimate.include_optional),
        strike=tuple(inputs.estimate.strike),
    )
    dependencies = {item.requirement.r_id: set(item.depends_on) for item in inputs.requirements if item.depends_on}
    scope = assess_mixed_scope(requirements, adopted, inputs.packages, inputs.exclusions, inputs.estimate.lane, reg,
                               catalog, options)
    out["coverage"] = scope.ledger.as_json()
    out["benchmarks"] = _benchmarks(scope.benchmark)
    mixed = estimate_mixed_scope(scope, classes, reg, options, dependencies)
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
        "milestones": _milestones(mixed),
        "flags": list(mixed.flags),
    }
    out["packages"] = _packages(inputs, mixed, catalog)
    return mixed, role_mix
