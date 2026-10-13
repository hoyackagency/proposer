# backend/app/services/engine_runs/pipeline.py
"""run_engines: the deterministic estimate-and-price pipeline over the phase-1 engines (WS3a spec, Pipeline).

Pure: no I/O, no database, no LLM. Each stage writes its own block to ``outputs`` so a stopped run shows how
far it got. Engine errors become needs_review with their message; they never escape as exceptions."""

import re
from dataclasses import dataclass, field, is_dataclass
from datetime import date
from decimal import Decimal

from pydantic import BaseModel

from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import EstimateOptions, build_estimate
from app.estimation.engine.repeatability import majority_list
from app.estimation.engine.schemas import FunctionList, ItemClassification
from app.estimation.engine.sizing import sfp, validate_function_list
from app.estimation.registry import Registry, registry
from app.services.engine_runs.critical_path import DependencyError, longest_chain
from app.services.engine_runs.schemas import AdoptRun, EngineRunInput
from app.services.pricing.sliding_rate import Plan, SlidingRateError, load_plan, m_role

PERCENTILES = (50, 70, 80)
PRICED = 70
RUN_SUFFIX = re.compile(r"-run\d+(?:-\d+)?$")


@dataclass
class RunResult:
    status: str
    reason: str | None
    outputs: dict = field(default_factory=dict)


class _Stop(Exception):
    def __init__(self, status: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if is_dataclass(value) and not isinstance(value, type):
        return {key: jsonable(item) for key, item in vars(value).items()}
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    return value


def classification_for(item, runs: list[FunctionList], classifications: list[list[ItemClassification]]) -> ItemClassification | None:
    """The classification of an adopted item, taken from the run it came from.

    majority_list keeps the representative's id, or qualifies it as ``<id>-run<k>[-n]`` on a clash; the
    source run is the first run holding an item with the base id, the same name and the same primary R-id."""
    base = RUN_SUFFIX.sub("", item.item_id)
    for run, classes in zip(runs, classifications):
        if any(c.item_id == base and c.name == item.name and c.primary_r_id == item.primary_r_id for c in run.items()):
            found = next((cls for cls in classes if cls.item_id == base), None)
            return found.model_copy(update={"item_id": item.item_id}) if found else None
    return None


def _validate(inputs: EngineRunInput, requirements, reg: Registry, out: dict) -> None:
    block = []
    for index, run in enumerate(inputs.runs, start=1):
        issues = validate_function_list(run, requirements, reg)
        block.append({
            "run": index,
            "sfp": str(sfp(run, reg)),
            "blocking": [jsonable(issue) for issue in issues if issue.blocking],
            "warnings": [jsonable(issue) for issue in issues if not issue.blocking],
        })
    out["validate"] = block
    failing = [entry["run"] for entry in block if entry["blocking"]]
    if failing:
        raise _Stop("needs_review", "identification run(s) " + ", ".join(map(str, failing)) + " have blocking validation issues")


def _gate_and_classify(inputs: EngineRunInput, reg: Registry, out: dict) -> tuple[FunctionList, list[ItemClassification]]:
    result = majority_list(inputs.runs, reg)
    gate = {
        "run_sfp": [str(x) for x in result.run_sfp],
        "max_are": str(result.max_are),
        "are_max": str(reg["repeat.are_max"]),
        "passed": result.passed,
        "identical_runs": result.identical_runs,
        "minority": [{"run": run_index + 1, "item_id": item_id} for run_index, item_id in result.minority],
    }
    out["gate"] = gate
    if isinstance(inputs.adopt, AdoptRun):
        adopted = inputs.runs[inputs.adopt.run - 1]
        gate["adopted"] = f"run {inputs.adopt.run}"
        gate["override_reason"] = inputs.adopt.reason
        runs, classifications = [adopted], [inputs.classifications[inputs.adopt.run - 1]]
    else:
        if not result.passed:
            raise _Stop("gate_failed", f"repeatability gate failed: max ARE {result.max_are} exceeds {reg['repeat.are_max']}")
        adopted = result.function_list
        gate["adopted"] = "majority"
        runs, classifications = inputs.runs, inputs.classifications
    gate["adopted_sfp"] = str(sfp(adopted, reg))
    classes, missing = [], []
    for item in adopted.items():
        found = classification_for(item, runs, classifications)
        if found is None:
            missing.append(item.item_id)
        else:
            classes.append(found)
    out["classify"] = {"items": len(classes), "missing": missing}
    if missing:
        raise _Stop("needs_review", "no classification for " + ", ".join(missing))
    return adopted, classes


def _estimate(inputs: EngineRunInput, requirements, adopted, classes, reg: Registry, plan: Plan, out: dict):
    dependencies = {item.requirement.r_id: set(item.depends_on) for item in inputs.requirements if item.depends_on}
    options = EstimateOptions(
        development_type=inputs.estimate.development_type,
        activities_excluded=tuple(inputs.estimate.activities_excluded),
        priced_state=inputs.maturity.state,
        percentiles=PERCENTILES,
        include_optional=tuple(inputs.estimate.include_optional),
        strike=tuple(inputs.estimate.strike),
        dependencies=dependencies or None,
    )
    estimate = build_estimate(requirements, adopted, classes, reg, options)
    role_mix = m_role(estimate.role_hours, plan)
    out["estimate"] = {
        "size_sfp": str(estimate.size),
        "pdr": jsonable(estimate.pdr),
        "base_hours": str(estimate.base),
        "hours": {f"P{p}": str(estimate.displayed[p].total) for p in PERCENTILES},
        "requirement_hours": {f"P{p}": {r: str(h) for r, h in estimate.displayed[p].requirements.items()} for p in PERCENTILES},
        "role_hours": jsonable(estimate.role_hours),
        "m_role": str(role_mix),
        "milestones": [{"id": mid, "r_ids": list(group)} for mid, group in zip(estimate.milestone_ids, estimate.milestone_groups)],
        "flags": list(estimate.flags),
    }
    return estimate, role_mix


def _critical_path(inputs: EngineRunInput, estimate, out: dict) -> Decimal:
    hours = dict(estimate.displayed[PRICED].requirements)
    depends_on = {item.requirement.r_id: list(item.depends_on) for item in inputs.requirements if item.depends_on}
    known = {item.requirement.r_id for item in inputs.requirements}
    try:
        total, chain = longest_chain(hours, depends_on, known)
    except DependencyError as exc:
        raise _Stop("needs_review", str(exc)) from exc
    out["critical_path"] = {"hours": str(total), "r_ids": chain}
    return total


def run_engines(inputs: EngineRunInput, reg: Registry | None = None, plan: Plan | None = None) -> RunResult:
    reg = reg or registry()
    plan = plan or load_plan(reg)
    out: dict = {}
    try:
        requirements = [item.requirement for item in inputs.requirements]
        _validate(inputs, requirements, reg, out)
        adopted, classes = _gate_and_classify(inputs, reg, out)
        estimate, role_mix = _estimate(inputs, requirements, adopted, classes, reg, plan, out)
        _critical_path(inputs, estimate, out)
    except _Stop as stop:
        return RunResult(stop.status, stop.reason, out)
    except (EstimationError, SlidingRateError, ValueError) as exc:
        return RunResult("needs_review", str(exc), out)
    return RunResult("complete", None, out)
