# backend/app/services/engine_runs/pipeline.py
"""run_engines: the deterministic estimate-and-price pipeline over the phase-1 engines (WS3a spec, Pipeline).

Pure: no I/O, no database, no LLM. Each stage writes its own block to ``outputs`` so a stopped run shows how
far it got. Engine errors become needs_review with their message; they never escape as exceptions."""

import logging
from dataclasses import dataclass, field, is_dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel

from app.estimation.compute.budget import exact_sum
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import EstimateOptions, build_estimate, plan_line_hours
from app.estimation.engine.milestones import PlanLineSpec, PlanMilestoneSpec, PlanRuleSpec
from app.estimation.engine.repeatability import majority_list
from app.estimation.engine.schemas import FunctionList, ItemClassification
from app.estimation.engine.sizing import _normalise_ws, sfp, validate_function_list
from app.estimation.methods.catalog_loader import MethodCatalog, load_catalog
from app.estimation.methods.economics import ECONOMICS_CURRENCY
from app.estimation.registry import Registry, registry
from app.estimation.trace import build_trace
from app.services.engine_runs.calendar import end_date, working_weeks
from app.services.engine_runs.critical_path import DependencyError, longest_chain
from app.services.engine_runs.schemas import AdoptRun, EngineRunInput, PlanRuleInput
from app.services.pricing.sliding_rate import (
    CapacityPlan, Plan, SlidingRateError, capacity_menu, compute_fee, load_plan, m_role, milestone_inputs, money, roundup, tier_unit,
)

PERCENTILES = (50, 70, 80)
PRICED = 70

logger = logging.getLogger(__name__)


def priced_percentile(inputs: EngineRunInput) -> int:
    """The run's explicit quote policy, or the historical P70 behavior when it has none."""
    return inputs.quote_policy.percentile if inputs.quote_policy is not None else PRICED


@dataclass
class RunResult:
    status: str
    reason: str | None
    outputs: dict = field(default_factory=dict)
    trace: list[dict] | None = None  # calculation nodes (BOE-05), once the run reached the estimate stage
    quote_locators: dict[str, dict] = field(default_factory=dict)
    trace_error: str | None = None  # the trace failed to build: a warning that never changes status or outputs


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


def _validate(inputs: EngineRunInput, requirements, reg: Registry, out: dict, snapshot: str | None = None) -> None:
    if inputs.bidding_methodology == "story_points":
        out["validate"] = {"status": "not_applicable", "reason": "story-point bottom-up lines do not use SFP identification"}
        return
    block = []
    for index, run in enumerate(inputs.runs, start=1):
        issues = validate_function_list(run, requirements, reg, snapshot=snapshot)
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
    if inputs.bidding_methodology == "story_points":
        out["gate"] = {
            "status": "not_applicable",
            "adopted": "not_applicable",
            "reason": "story-point bottom-up lines do not use SFP repeatability or classification",
        }
        out["classify"] = {"status": "not_applicable", "items": 0, "missing": []}
        return FunctionList(), []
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
        source = lambda item: (inputs.adopt.run - 1, item.item_id)  # noqa: E731
    else:
        if not result.passed:
            raise _Stop("gate_failed", f"repeatability gate failed: max ARE {result.max_are} exceeds {reg['repeat.are_max']}")
        adopted = result.function_list
        gate["adopted"] = "majority"
        source = lambda item: result.sources.get(item.item_id)  # noqa: E731
    gate["adopted_sfp"] = str(sfp(adopted, reg))
    classes, missing = [], []
    for item in adopted.items():
        origin = source(item)
        found = None
        if origin is not None:
            run_index, original_id = origin
            found = next((c for c in inputs.classifications[run_index] if c.item_id == original_id), None)
        if found is None:
            missing.append(item.item_id)
        else:
            classes.append(found.model_copy(update={"item_id": item.item_id}))
    out["classify"] = {"items": len(classes), "missing": missing}
    if missing:
        raise _Stop("needs_review", "no classification for " + ", ".join(missing))
    return adopted, classes


def _plan_specs(entries) -> tuple | None:
    """The run input's milestone plan as the engine's frozen specs ("rest" and "all" become None)."""
    if entries is None:
        return None
    specs = []
    for entry in entries:
        if isinstance(entry, PlanRuleInput):
            specs.append(PlanRuleSpec(None if entry.activities == "all" else tuple(entry.activities)))
            continue
        lines = tuple(PlanLineSpec(None if line.r_ids == "rest" else tuple(line.r_ids),
                                   None if line.activities == "all" else tuple(line.activities)) for line in entry.lines)
        specs.append(PlanMilestoneSpec(lines=lines, label=entry.label, note=entry.note))
    return tuple(specs)


def _estimate_milestones(estimate, capped: bool = False) -> list[dict]:
    """The estimate's milestones for the run outputs: today's {id, r_ids}, or the plan's labelled lines with P70 hours.
    A capped run also records each milestone's base hours, the basis the engine enforces the delivery-block cap on, so
    the export check compares the same hours (internal only: client milestones are built field by field)."""
    if estimate.plan is None:
        out = [{"id": mid, "r_ids": list(group)} for mid, group in zip(estimate.milestone_ids, estimate.milestone_groups)]
        if capped:
            for entry, group in zip(out, estimate.milestone_groups, strict=True):
                entry["base_hours"] = str(sum((estimate.base_by_requirement[r] for r in group), Decimal(0)))
        return out
    shown = estimate.plan_displayed[PRICED]
    out = [
        {"id": m.milestone_id, "label": m.label, "note": m.note,
         "r_ids": list(dict.fromkeys(line.r_id for line in m.lines)), "hours": str(shown.milestones[m.milestone_id]),
         "lines": [{"key": line.key, "r_id": line.r_id, "activities": list(line.activities),
                    "hours": str(shown.requirements[line.key])} for line in m.lines]}
        for m in estimate.plan
    ]
    if capped:
        for entry, m in zip(out, estimate.plan, strict=True):
            entry["base_hours"] = str(sum((plan_line_hours(estimate.items, estimate.item_hours[50], line) for line in m.lines),
                                          Decimal(0)))
    return out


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
        milestone_plan=_plan_specs(inputs.estimate.milestone_plan),
        delivery_block_cap_hours=inputs.delivery_block_cap_hours,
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
        "milestones": _estimate_milestones(estimate, capped=inputs.delivery_block_cap_hours is not None),
        "flags": list(estimate.flags),
    }
    return estimate, role_mix


def _critical_path(inputs: EngineRunInput, estimate, out: dict, depends_on: dict[str, list[str]] | None = None,
                   known: set[str] | None = None) -> Decimal:
    """The heaviest dependency chain over the priced lines. Legacy runs read the requirements' depends_on; a mixed run
    passes its merged line-to-line map and its line keys."""
    hours = dict(estimate.displayed[priced_percentile(inputs)].requirements)
    if depends_on is None:
        depends_on = {item.requirement.r_id: list(item.depends_on) for item in inputs.requirements if item.depends_on}
    if known is None:
        known = {item.requirement.r_id for item in inputs.requirements}
    try:
        total, chain = longest_chain(hours, depends_on, known)
    except DependencyError as exc:
        raise _Stop("needs_review", str(exc)) from exc
    out["critical_path"] = {"hours": str(total), "r_ids": chain}
    return total


def _gross(amount: Decimal, inputs: EngineRunInput) -> Decimal:
    c = inputs.commercial
    return money(amount / (1 - c.upwork_fee_percent / 100)) if c.upwork_safe else money(amount)


def _net(amount: Decimal, inputs: EngineRunInput) -> Decimal:
    """What Hoyack keeps of a charged amount: Upwork keeps `upwork_fee_percent` of it when the bid is Upwork-safe."""
    c = inputs.commercial
    return money(amount * (1 - c.upwork_fee_percent / 100)) if c.upwork_safe else money(amount)


def _client_advice(menu_row) -> str | None:
    """Client wording for an engine menu row; the engine's own advice (method detail) stays internal."""
    if menu_row.quote is None:
        return "Not available at this capacity"
    if menu_row.subject_to_hiring:
        return "Subject to hiring; needs owner approval before signature"
    if not menu_row.selectable:
        return "Needs owner review before signature"
    return None


def _row_id(resources: int, pace: Decimal) -> str:
    return f"R{resources}@{pace.normalize():f}"


def _menu(inputs: EngineRunInput, estimate, role_mix: Decimal, cp_hours: Decimal, plan: Plan, out: dict) -> tuple[list[dict], list[dict]]:
    premium = frozenset(item.requirement.r_id for item in inputs.requirements if item.requirement.premium)
    premium |= frozenset(p.package_id for p in inputs.packages or () if p.premium)  # a premium package line (mixed runs)
    groups = estimate.displayed_milestone_requirements(priced_percentile(inputs))
    # A plan line is premium when its requirement is: line keys are "R-042" or "R-042 plan+specify+design".
    milestones = milestone_inputs(groups, frozenset(key for _, lines in groups for key, _ in lines if key.partition(" ")[0] in premium))
    cap_in = inputs.capacity
    holidays = frozenset(cap_in.holidays)
    # The payment-terms surcharge applies to the fully loaded number (owner, 2026-10-13): the floor is loaded the same
    # way the engine unit already is, then the higher of the two is billed.
    floor = roundup(inputs.commercial.rate_floor * (1 + plan.surcharge(cap_in.payment_terms)))
    advance_share = inputs.commercial.advance_percent / 100
    approved = inputs.commercial.approved_rate
    client_rows, internal_rows = [], []
    for pace in cap_in.paces:
        for resources in range(cap_in.resources_min, cap_in.resources_max + 1):
            row_id = _row_id(resources, pace)
            capacity = CapacityPlan(resources=resources, hours_per_resource_week=pace, commitment=cap_in.commitment,
                                    payment_terms=cap_in.payment_terms, invoice_schedule="milestone")
            menu = capacity_menu(milestones, plan, depth="full", m_role=role_mix, requested=capacity,
                                 critical_path_hours=cp_hours, invoice_schedule="milestone")
            menu_row = next(r for r in menu if r.capacity == capacity)
            q = menu_row.quote
            if q is None:
                client_rows.append({"row_id": row_id, "resources": resources, "pace": str(pace), "priced": False,
                                    "selectable": False, "advice": _client_advice(menu_row), "recommended": False})
                internal_rows.append({"row_id": row_id, "advice": menu_row.advice})
                continue
            engine_unit = q.rate.core_unit
            if approved is not None:
                # An approved rate is the client-facing rate and the only one: hours x rate, no floor, premium tier,
                # minimum fee, residue or gross-up (owner, 2026-11-12). The engine still supplies hours and schedule.
                ids = [m.milestone_id for m in milestones]
                amounts = [money(m.hours * approved) for m in milestones]
                client_fee = sum(amounts, Decimal(0))
                shown_unit = shown_premium = approved
                # Internal revenue is what Hoyack keeps: the charged fee less Upwork's share when the bid is Upwork-safe.
                charged_before_gross_up = _net(client_fee, inputs)
                sell_unit, gross_up = _net(approved, inputs), client_fee - charged_before_gross_up
                billed_hours, floor_bound = sum((m.hours for m in milestones), Decimal(0)), False
            else:
                unit = max(engine_unit, floor)
                priced_rate = q.rate if unit == engine_unit else replace(q.rate, core_unit=unit, premium_unit=tier_unit(plan, unit, "premium"))
                fee = compute_fee(milestones, priced_rate, resources, plan)
                ids = list(fee.milestone_prices)
                amounts = [_gross(fee.milestone_prices[mid], inputs) for mid in ids]
                client_fee = _gross(fee.fee, inputs)
                amounts[-1] += client_fee - sum(amounts, Decimal(0))  # minimum-fee line and rounding residue on the last milestone
                shown_unit, shown_premium = _gross(unit, inputs), _gross(priced_rate.premium_unit, inputs)
                billed_hours, sell_unit, floor_bound = q.rate.billed_hours, unit, unit != engine_unit
                charged_before_gross_up, gross_up = fee.fee, client_fee - money(fee.fee)
            invoices = []
            for mid, amount in zip(ids, amounts):
                advance = money(advance_share * amount)
                invoices.append({"milestone": mid, "advance": str(advance), "balance": str(amount - advance)})
            finish = end_date(cap_in.start_date, q.rate.weeks, holidays)
            client_rows.append({
                "row_id": row_id, "resources": resources, "pace": str(pace), "priced": True,
                "selectable": menu_row.selectable, "advice": _client_advice(menu_row),
                "unit": str(shown_unit), "premium_unit": str(shown_premium),
                "billed_hours": str(billed_hours), "fee": str(client_fee),
                "weeks": str(q.rate.weeks.quantize(Decimal("0.01"))), "end_date": finish.isoformat(),
                "meets_target": cap_in.target_date is not None and finish <= cap_in.target_date,
                "recommended": False,
                "milestone_amounts": {mid: str(amount) for mid, amount in zip(ids, amounts)},
                "invoices": invoices,
            })
            internal_rows.append({
                "row_id": row_id, "advice": menu_row.advice, "engine_unit": str(engine_unit), "floor_bound": floor_bound, "loaded_floor": str(floor),
                "utilization": jsonable(q.rate.utilization), "vs_standard_pct": str(menu_row.vs_standard_pct),
                "flags": list(q.rate.flags), "billed_hours": str(billed_hours),
                "capacity_weeks": str(q.rate.billed_hours / (resources * pace)), "floor_weeks": str(cp_hours / pace),
                "engine_fee": str(charged_before_gross_up), "gross_up": str(gross_up),
                **({"sell_unit": str(sell_unit)} if approved is not None else {}),
            })
    recommend(client_rows, approved is not None)
    return client_rows, internal_rows


def lowest_fee_row(rows: list[dict], approved: bool = False) -> dict | None:
    """The row to offer among eligible ones (the one rule for `recommend` and the planning chain): the lowest fee. At an
    approved rate every row has the same fee, so ties go to the fewest resources, then the earliest end date, then menu
    order (owner, 2026-11-12). Without an approved rate the first lowest-fee row in menu order wins, as before."""
    if not rows:
        return None
    if approved:
        return min(rows, key=lambda r: (Decimal(str(r["fee"])), r["resources"], r["end_date"]))
    return min(rows, key=lambda r: Decimal(str(r["fee"])))


def recommend(client_rows: list[dict], approved: bool = False) -> None:
    """Flag the cheapest priced, selectable row that meets the target (clearing any earlier flag)."""
    for row in client_rows:
        row["recommended"] = False
    winner = lowest_fee_row([r for r in client_rows if r["priced"] and r["selectable"] and r["meets_target"]], approved)
    if winner is not None:
        winner["recommended"] = True


def _client_milestone(m: dict, titles: dict, priced_hours: dict) -> dict:
    entry = {"id": m["id"], "r_ids": m["r_ids"], "titles": [titles.get(r, r) for r in m["r_ids"]]}
    if "lines" not in m:  # no milestone plan: today's shape and hours
        entry["hours"] = str(sum((Decimal(priced_hours[r]) for r in m["r_ids"] if r in priced_hours), Decimal(0)))
        return entry
    parts: dict[str, list[str]] = {}
    for line in m["lines"]:
        parts.setdefault(line["key"].partition(" ")[2] or "all", []).append(line["r_id"])
    entry.update(hours=m["hours"], label=m["label"], note=m["note"],
                 parts=[{"activities": activities, "r_ids": r_ids} for activities, r_ids in parts.items()])
    return entry


def _target(inputs: EngineRunInput, cp_hours: Decimal, client_rows: list[dict], chain_weeks: Decimal | None = None) -> dict | None:
    """Target-date facts (WS6 spec A3): the verdict, where the longest dependency chain ends at the fastest pace, and
    how much of each priced row's billed effort falls by the target (pro rata, the model the milestone dates use); a row
    that misses the target shows at most 99%."""
    cap = inputs.capacity
    if cap.target_date is None:
        return None
    holidays = frozenset(cap.holidays)
    # a mixed run passes its wait-aware chain (in weeks, at the fastest pace)
    chain_end = end_date(cap.start_date, cp_hours / max(cap.paces) if chain_weeks is None else chain_weeks, holidays)
    by_target = working_weeks(cap.start_date, cap.target_date, holidays)
    for row in client_rows:
        if row["priced"]:
            weeks = Decimal(row.get("elapsed_weeks", row["weeks"]))
            share = 100 if weeks <= 0 else int((by_target / weeks * 100).to_integral_value(rounding=ROUND_HALF_UP))
            row["done_by_target_pct"] = min(100 if row.get("meets_target") else 99, share)
    if any(row["priced"] and row["selectable"] and row["meets_target"] for row in client_rows):
        verdict = "met"
    elif chain_end > cap.target_date:
        verdict = "not_achievable"
    else:
        verdict = "not_met_offered"
    return {"date": cap.target_date.isoformat(), "verdict": verdict, "chain_end": chain_end.isoformat()}


def _adjusted_story_blocks(inputs: EngineRunInput, estimate) -> list:
    packages = {package.package_id: package for package in estimate.packages}
    adjusted = []
    for block in inputs.delivery_blocks or []:
        package = packages[block.package_id]
        tasks = [
            task.model_copy(update={"hours": line.hours})
            for task, line in zip(block.tasks, package.lines, strict=True)
        ]
        hours = exact_sum(task.hours for task in tasks)
        if inputs.delivery_block_cap_hours is not None and hours > inputs.delivery_block_cap_hours:
            raise EstimationError(
                f"{block.id} has {hours} adjusted hours, exceeding the "
                f"{inputs.delivery_block_cap_hours}-hour delivery-block cap; decompose it explicitly",
                status="needs_review",
            )
        adjusted.append(block.model_copy(update={"tasks": tasks, "hours": hours}))
    return adjusted


def _assemble(inputs: EngineRunInput, cp_chain: list[str], client_rows: list[dict], internal_rows: list[dict], out: dict,
              estimate, target: dict | None = None) -> None:
    titles = {item.requirement.r_id: item.title for item in inputs.requirements}
    titles.update({p.package_id: p.title for p in inputs.packages or ()})  # package lines (mixed runs, P3)
    est = out["estimate"]
    percentile = priced_percentile(inputs)
    priced_hours = est["requirement_hours"][f"P{percentile}"]
    out["client"] = {
        "priced_percentile": percentile,
        "maturity_state": inputs.maturity.state,
        "start_date": inputs.capacity.start_date.isoformat(),
        "target_date": inputs.capacity.target_date.isoformat() if inputs.capacity.target_date else None,
        "hours": est["hours"],
        "requirements": [{"r_id": r, "title": titles.get(r, r), "hours": h} for r, h in priced_hours.items()],
        "milestones": [_client_milestone(m, titles, priced_hours) for m in est["milestones"]],
        "critical_path": {"r_ids": cp_chain, "titles": [titles.get(r, r) for r in cp_chain], "hours": out["critical_path"]["hours"]},
        "menu": client_rows,
        "recommended": next((r["row_id"] for r in client_rows if r.get("recommended")), None),
    }
    if inputs.bidding_methodology == "story_points":
        out["client"]["bidding_methodology"] = "story_points"
        out["client"]["delivery_blocks"] = jsonable(_adjusted_story_blocks(inputs, estimate))
    if "uncertainty" in out:
        out["client"]["percentile_label"] = f"modeled P{percentile}"
        out["client"]["uncertainty"] = out["uncertainty"]
        out["client"]["use_status"] = out["uncertainty"]["use_status"]
    if target is not None:
        out["client"]["target"] = target
    if inputs.packages:
        out["client"]["packages"] = [{"package_id": p.package_id, "title": p.title, "package_class": p.package_class,
                                      "method": p.method} for p in inputs.packages]
    out["internal"] = {**out.get("internal", {}), "m_role": est["m_role"], "pdr": est["pdr"],
                       "gate": out["gate"], "rows": internal_rows}


def _trace(estimate, reg: Registry, classes: list[ItemClassification], state: str, adopted: str) -> tuple[list[dict] | None, str | None]:
    """The calculation trace as JSON-ready nodes, or why it could not be built. Never raises: the trace explains a run,
    it must not change one."""
    try:
        nodes = build_trace(estimate, reg, {c.item_id: c for c in classes}, state, adopted=adopted.replace(" ", "-"))
        return [node.model_dump(mode="json") for node in nodes], None
    except Exception as exc:  # noqa: BLE001 - any failure is recorded as a run warning
        logger.exception("calculation trace failed")
        return None, f"{type(exc).__name__}: {exc}"


def _locators(adopted: FunctionList, snapshot: str, snapshot_id: str | None) -> dict[str, dict]:
    """Where each adopted item's quote sits in the whitespace-normalised snapshot (first match)."""
    normalised = _normalise_ws(snapshot)
    found: dict[str, dict] = {}
    for item in adopted.items():
        quote = _normalise_ws(item.quote)
        offset = normalised.find(quote) if quote else -1
        if offset >= 0:
            found[item.item_id] = {"snapshot_id": snapshot_id, "offset": offset, "length": len(quote)}
    return found


def run_engines(inputs: EngineRunInput, reg: Registry | None = None, plan: Plan | None = None,
                snapshot: str | None = None, snapshot_id: str | None = None, catalog: MethodCatalog | None = None,
                *, ai_catalog=None, risk_policy=None, compute_prices=None,
                economics_currency: str = ECONOMICS_CURRENCY) -> RunResult:
    """A run with work packages takes the mixed estimate stage (with ``catalog``, the live one when None); a run
    without them is the legacy pipeline, byte for byte."""
    reg = reg or registry()
    plan = plan or load_plan(reg)
    if inputs.own_method is not None:  # the firm's own hours a week count as they are; the plan's limit is Hoyack's
        plan = Plan({**plan.values, "hpr_max": max(plan.hpr_max, *inputs.capacity.paces)})
    out: dict = {}
    locators: dict[str, dict] = {}
    trace = trace_error = None
    try:
        requirements = [item.requirement for item in inputs.requirements]
        _validate(inputs, requirements, reg, out, snapshot)
        adopted, classes = _gate_and_classify(inputs, reg, out)
        if snapshot is not None:
            locators = _locators(adopted, snapshot, snapshot_id)
        if inputs.packages:
            from app.services.engine_runs.mixed import MIXED_TRACE_STOPPED, mixed_estimate_stage, mixed_trace  # mixed imports this module

            trace_error = MIXED_TRACE_STOPPED  # until the estimate exists
            estimate, role_mix = mixed_estimate_stage(inputs, requirements, adopted, classes, reg, plan,
                                                      catalog or load_catalog(), out, ai_catalog=ai_catalog,
                                                      risk_policy=risk_policy, compute_prices=compute_prices)
            trace, trace_error = mixed_trace(estimate, reg, classes, inputs.maturity.state, out["gate"]["adopted"],
                                             compute=out.get("internal", {}).get("compute"),
                                             exact=inputs.bidding_methodology == "story_points")
            cp_hours = _critical_path(inputs, estimate, out, {k: sorted(v) for k, v in estimate.dependencies.items()},
                                      set(estimate.line_order))
        else:
            estimate, role_mix = _estimate(inputs, requirements, adopted, classes, reg, plan, out)
            trace, trace_error = _trace(estimate, reg, classes, inputs.maturity.state, out["gate"]["adopted"])
            cp_hours = _critical_path(inputs, estimate, out)
        client_rows, internal_rows = _menu(inputs, estimate, role_mix, cp_hours, plan, out)
        chain_weeks = None
        if inputs.packages:
            from app.services.engine_runs.mixed import apply_schedule  # mixed imports this module

            try:
                chain_weeks = apply_schedule(inputs, estimate, client_rows, internal_rows, out)
            except DependencyError as exc:
                raise _Stop("needs_review", str(exc)) from exc
        target = _target(inputs, cp_hours, client_rows, chain_weeks)
        out["menu"] = {"rows": len(client_rows)}
        _assemble(inputs, out["critical_path"]["r_ids"], client_rows, internal_rows, out, estimate, target)
        if inputs.packages:
            from app.services.engine_runs.mixed import add_correlated_diagnostic, add_economics  # mixed imports this module

            add_economics(inputs, estimate, internal_rows, out, currency=economics_currency)
            add_correlated_diagnostic(estimate, reg, out)
    except _Stop as stop:
        return RunResult(stop.status, stop.reason, out, trace, locators, trace_error)
    except (EstimationError, SlidingRateError, ValueError) as exc:
        return RunResult("needs_review", str(exc), out, trace, locators, trace_error)
    return RunResult("complete", None, out, trace, locators, trace_error)
