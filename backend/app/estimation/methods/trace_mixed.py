# backend/app/estimation/methods/trace_mixed.py
"""Calculation trace and reconciliation for Phase 2 and Phase 3 mixed runs (BOE-05).

The SFP package's own nodes are the legacy sub-trace under ``pkg.<WP>.`` (no totals inside the prefix), reading the
normalized benchmark rate ``benchmark.rate_per_sfp``. Bottom-up lines, analogy comparables and judgment values are
``package.<WP>.*`` nodes whose inputs are assertions rated by their stated basis. The run level adds one line node
per priced line (``effort.line.<key>.*``), base hours, totals and roles. Phase 3 adds AI formulas and signed reductions;
Monte Carlo runs replace cone allocation with model assertions, summary quantiles and variance-contribution weights.

Pure: no I/O. Trace construction records the engine's values; reconciliation independently checks their leaf arithmetic."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable, Iterable

from app.estimation.engine.estimate import ROLES, Estimate
from app.estimation.engine.schemas import ItemClassification
from app.estimation.methods.aggregate import SFP_METHOD, MixedEstimate
from app.estimation.methods.calculators import PackageEstimate
from app.estimation.registry import Registry
from app.estimation.trace import (
    ALLOCATION_NOTE, P50_NOTE, CalculationNode, NodeInput, _Builder, _close, multiplier_node, reconcile_core,
    trace_estimate, trace_nodes, weakest,
)

RATE_NODE = "benchmark.rate_per_sfp"
NORMALIZATION_NODE = "benchmark.normalization"
PACKAGE_CV_POLICY = "package_cv_class.v1"
PACKAGE_CV_ASSERTION = "policy.package_cv_class"
PACKAGE_CV_NOTE = ("; the cv class is policy package_cv_class.v1: the highest flag class among the package's linked "
                   "requirements, low when it links none")


def _factor_input(b: _Builder, mixed: MixedEstimate):
    """The conversion factor from SFP to the benchmark's size unit, rated the weaker of its constant and the
    catalog's conversion record."""
    norm = mixed.benchmark.normalization
    if norm.factor_constant is None:  # the identity: same unit
        return b.literal("factor", norm.factor, "ratio", status=norm.evidence_status)
    inp, status = b.const("factor", norm.factor_constant, "ratio")
    return inp, weakest([status, norm.evidence_status])


def _benchmark_rate(mixed: MixedEstimate, sfp_prefix: str) -> Callable[[_Builder, Estimate], str]:
    def step(b: _Builder, estimate: Estimate) -> str:
        norm, selection = mixed.benchmark.normalization, mixed.benchmark.selection
        if len(selection.constant_ids) != 3:
            raise ValueError(f"benchmark {mixed.benchmark.selected} has no table row behind its rate")
        b.add(NORMALIZATION_NODE, "unit_conversion.factor.v1",
              [b.node("size", f"{sfp_prefix}size.total", "sfp"), _factor_input(b, mixed)],
              estimate.size * norm.factor, norm.to_unit,
              note=f"benchmark {mixed.benchmark.selected}: size in SFP converted to {norm.to_unit}")
        per_unit = f"person_hour_per_{norm.to_unit}"
        b.add(RATE_NODE, "unit_conversion.rate_per_size.v1",
              [b.const("pdr_p50", selection.constant_ids[1], per_unit), _factor_input(b, mixed)],
              selection.p50, "person_hour_per_sfp",
              note="; ".join([*selection.selection_log, f"hours per SFP = hours per {norm.to_unit} x factor"]))
        return RATE_NODE
    return step


def _bottom_up(b: _Builder, pid: str, est: PackageEstimate,
               ai_details: dict[int, dict] | None = None) -> tuple[str, dict[str, str]]:
    by_role: dict[str, list] = {}
    for ln in est.lines:
        lid = f"{pid}.line.{ln.index}"
        detail = (ai_details or {}).get(ln.index)
        quantity = b.literal("quantity", ln.quantity, "count", assertion=f"{lid}.quantity", status=ln.evidence_status)
        rate = b.literal("hours_per_unit", ln.hours_per_unit, "person_hour_per_unit", assertion=f"{lid}.rate",
                         status=ln.evidence_status)
        note = f"{ln.coverage_key} ({ln.role}): quantity in {ln.unit} x hours per {ln.unit}"
        if detail is None:
            b.add(lid, "bottom_up.quantity_times_rate.v1", [quantity, rate], ln.hours, "person_hour", note=note)
        else:
            unadjusted_id = f"{lid}.unadjusted"
            b.add(unadjusted_id, "bottom_up.quantity_times_rate.v1", [quantity, rate],
                  ln.quantity * ln.hours_per_unit, "person_hour", note=note)
            adjusted_id = f"{lid}.ai"
            b.add(adjusted_id, detail["formula"],
                  [b.node("eligible_hours", unadjusted_id, "person_hour"),
                   b.literal(detail["parameter_type"], Decimal(detail["effect"]), "ratio",
                             assertion=detail["assertion"], status=detail["evidence_status"])],
                  ln.hours, "person_hour", use_status=detail["use_status"],
                  note=f"{detail['assumption_id']} {detail['assumption_version']}; {detail['original_metric']}")
            reduction_id = f"{lid}.ai_reduction"
            b.add(reduction_id, "ai.reduction.baseline_minus_adjusted.v1",
                  [b.node("baseline_hours", unadjusted_id, "person_hour"),
                   b.node("adjusted_hours", adjusted_id, "person_hour")],
                  Decimal(detail["savings"]), "person_hour")
            b.add(lid, "bottom_up.apply_ai_adjustment.v1",
                  [b.node("unadjusted_hours", unadjusted_id, "person_hour"),
                   b.node("signed_reduction", reduction_id, "person_hour")],
                  ln.hours, "person_hour")
        by_role.setdefault(ln.role, []).append(b.node(f"line.{ln.index}", lid, "person_hour"))
    base_id = f"{pid}.base"
    b.add(base_id, "sum.v1", [b.node(f"line.{ln.index}", f"{pid}.line.{ln.index}", "person_hour") for ln in est.lines],
          est.base_hours, "person_hour")
    roles = {}
    for role in ROLES:
        if role in by_role:
            roles[role] = f"{pid}.roles.{role}"
            b.add(roles[role], "sum.v1", by_role[role], est.role_hours[role], "person_hour")
    return base_id, roles


def _analogy(b: _Builder, pid: str, est: PackageEstimate) -> str:
    comparables = []
    for n, comp in enumerate(est.comparables):
        cid = f"{pid}.comparable.{n}"
        inputs = [b.literal("actual_hours", comp.actual_hours, "person_hour", assertion=f"{cid}.actual",
                            status="measured" if comp.actuals_status == "reviewed" else "inferred")]
        inputs += [b.literal(f"adjustment.{m}", adj.delta_hours, "person_hour", assertion=f"{cid}.adjustment.{m}",
                             status=adj.evidence_status) for m, adj in enumerate(comp.adjustments)]
        b.add(cid, "analogy.actual_plus_adjustments.v1", inputs, comp.adjusted_hours, "person_hour",
              note=f"comparable {comp.project_ref} {comp.version}, actuals {comp.actuals_status}")
        comparables.append(b.node(f"comparable.{n}", cid, "person_hour"))
    base_id = f"{pid}.base"
    b.add(base_id, "analogy.mean_adjusted.v1",
          [*comparables, b.literal("count", Decimal(len(est.comparables)), "count")],
          est.base_hours, "person_hour", note="mean of the adjusted comparable hours")
    return base_id


def _judgment(b: _Builder, pid: str, est: PackageEstimate) -> str:
    base_id = f"{pid}.base"
    b.add(base_id, "judgment.likely.v1",
          [b.literal("likely_hours", est.judgment_range[1], "person_hour", assertion=f"{pid}.judgment.likely",
                     status="judgment")],
          est.base_hours, "person_hour", note="the estimator's likely value; the low and high values are in the package")
    return base_id


def _split_roles(b: _Builder, pid: str, base_id: str, est: PackageEstimate) -> dict[str, str]:
    roles = {}
    for role in ROLES:
        if role in (est.role_split or {}):
            roles[role] = f"{pid}.roles.{role}"
            b.add(roles[role], "allocation.role_split.v1",
                  [b.node("base", base_id, "person_hour"),
                   b.literal("share", est.role_split[role], "fraction", assertion=f"{pid}.role_split.{role}",
                             status="judgment")],
                  est.role_hours[role], "person_hour")
    return roles


def _package(b: _Builder, est: PackageEstimate,
             ai_details: dict[int, dict] | None = None) -> tuple[str, dict[str, str]]:
    """A non-SFP package's nodes: its base node id and its role node ids."""
    pid = f"package.{est.package_id}"
    if est.method == "bottom_up":
        return _bottom_up(b, pid, est, ai_details)
    base_id = _analogy(b, pid, est) if est.method == "analogy" else _judgment(b, pid, est)
    return base_id, _split_roles(b, pid, base_id, est)


def _policy_input(name: str, value: str, assertion: str, status: str = "judgment"):
    return NodeInput(name=name, value=value, unit="policy", assertion_id=assertion), status


def _risk_trace(b: _Builder, mixed: MixedEstimate) -> None:
    """Persist model parameters and simulation summaries, never the per-trial samples."""
    simulation = mixed.simulation
    model = mixed.risk_model
    assert simulation is not None and model is not None
    parameters = []
    for entry in model.packages:
        node_id = f"risk.package.{entry.package_id}.distribution"
        inputs = [b.literal("p50", entry.p50, "ratio", assertion=f"{node_id}.p50", status=entry.basis.status)]
        if entry.distribution == "split_lognormal":
            inputs += [
                b.literal("p10", entry.p10, "ratio", assertion=f"{node_id}.p10", status=entry.basis.status),
                b.literal("p90", entry.p90, "ratio", assertion=f"{node_id}.p90", status=entry.basis.status),
                b.literal("loading", entry.loading, "ratio", assertion=f"{node_id}.loading", status=entry.basis.status),
            ]
            if entry.driver_id is not None:
                inputs.append(_policy_input("shared_driver", entry.driver_id, f"risk.driver.{entry.driver_id}",
                                            entry.basis.status))
        b.add(node_id, f"risk.{entry.distribution}.parameters.v1", inputs, entry.p50, "ratio", note=entry.rationale)
        parameters.append(b.node("distribution", node_id, "ratio"))
    for event in model.events:
        node_id = f"risk.event.{event.risk_id}.impact"
        inputs = [
            b.literal("probability", event.probability, "fraction", assertion=f"{node_id}.probability",
                      status=event.impact_basis.status),
            b.literal("low_hours", event.low_hours, "person_hour", assertion=f"{node_id}.low",
                      status=event.impact_basis.status),
            b.literal("mode_hours", event.mode_hours, "person_hour", assertion=f"{node_id}.mode",
                      status=event.impact_basis.status),
            b.literal("high_hours", event.high_hours, "person_hour", assertion=f"{node_id}.high",
                      status=event.impact_basis.status),
        ]
        inputs += [b.literal(f"share.{a.package_id}", a.share, "fraction", assertion=f"{node_id}.share.{a.package_id}",
                             status=event.impact_basis.status) for a in event.allocations]
        b.add(node_id, "risk.triangular.parameters.v1", inputs, event.mode_hours, "person_hour",
              note=f"{event.treatment}; overlap={event.overlap}")
        parameters.append(b.node("event", node_id, "person_hour"))
    for index, allowance in enumerate(model.allowances):
        node_id = f"risk.allowance.{index}"
        inputs = [b.literal("hours", allowance.hours, "person_hour", assertion=f"{node_id}.hours",
                            status=allowance.basis.status)]
        inputs += [b.literal(f"share.{a.package_id}", a.share, "fraction", assertion=f"{node_id}.share.{a.package_id}",
                             status=allowance.basis.status) for a in allowance.allocations]
        b.add(node_id, "risk.deterministic_allowance.v1", inputs, allowance.hours, "person_hour")
        parameters.append(b.node("allowance", node_id, "person_hour"))
    b.add("risk.simulation", "monte_carlo.splitmix64_acklam.summary.v1",
          [b.node("adjusted_base", "effort.base_total", "person_hour"), *parameters,
           b.literal("seed", Decimal(simulation.seed), "count", assertion="risk.seed", status="judgment"),
           b.literal("trials", Decimal(simulation.trials), "count", assertion="risk.trials", status="judgment"),
           _policy_input("algorithm", simulation.algorithm, "risk.policy.algorithm")],
          mixed.base, "person_hour", use_status=simulation.use_status,
          note=f"{simulation.trials} trials; seed {simulation.seed}; no per-trial nodes persisted")
    for percentile, total in simulation.totals.items():
        quantile_id = f"risk.quantile.P{percentile}"
        b.add(quantile_id, "simulation.quantile.sorted_linear.v1",
              [b.node("simulation", "risk.simulation", "person_hour"),
               b.literal("percentile", Decimal(percentile), "count", assertion="risk.quantile_rule", status="judgment")],
              total, "person_hour", note="modeled aggregate quantile; measured coverage not assessed")
        statistics = simulation.batch_statistics[percentile]
        b.add(f"risk.convergence.P{percentile}", "simulation.ten_batch_relative_spread.v1",
              [b.node("quantile", quantile_id, "person_hour")], statistics["relative_spread"], "fraction",
              note=f"converged={simulation.converged}")
    for line, weight in simulation.allocation_weights.items():
        b.add(f"risk.allocation.{line}", "simulation.variance_contribution.v1",
              [b.node("simulation", "risk.simulation", "person_hour"),
               b.node("line_base", f"effort.line.{line}.base", "person_hour")],
              weight, "ratio", note="Cov(line, total) / Var(total); weights sum to one")


def build_mixed_trace(mixed: MixedEstimate, reg: Registry, classes: dict[str, ItemClassification], state: str,
                      adopted: str) -> list[CalculationNode]:
    """The calculation nodes of a mixed estimate, upstream first. ``adopted`` is as in build_trace."""
    b = _Builder(reg, f"identification.{adopted}")
    line_source: dict[str, str] = {}
    role_sources: dict[str, list[str]] = {role: [] for role in ROLES}
    sfp_lines: set[str] = set()
    sfp_ai = {(d["item_id"], d["target"]["coverage_key"].removeprefix("functional.")): d
              for d in mixed.ai_adjustments if "item_id" in d}
    bottom_up_ai: dict[str, dict[int, dict]] = {}
    for detail in mixed.ai_adjustments:
        if "line_index" in detail:
            bottom_up_ai.setdefault(detail["target"]["package_id"], {})[detail["line_index"]] = detail
    for est in mixed.packages:
        if est.method == SFP_METHOD:
            prefix = f"pkg.{est.package_id}."
            trace_estimate(b, mixed.sfp, classes, state, prefix=prefix, totals=False, rate=_benchmark_rate(mixed, prefix),
                           phase3_ai=sfp_ai)
            sfp_lines = set(mixed.sfp.base_by_requirement)
            line_source.update({r: f"{prefix}effort.requirement.{r}.base" for r in sfp_lines})
            for role in ROLES:
                role_sources[role].append(f"{prefix}roles.{role}")
        else:
            line_source[est.package_id], roles = _package(b, est, bottom_up_ai.get(est.package_id))
            for role, node_id in roles.items():
                role_sources[role].append(node_id)

    for key in mixed.line_order:
        b.add(f"effort.line.{key}.base", "sum.v1", [b.node(key, line_source[key], "person_hour")],
              mixed.base_by_line[key], "person_hour")
    b.add("effort.base_total", "sum.v1", [b.node(k, f"effort.line.{k}.base", "person_hour") for k in mixed.line_order],
          mixed.base, "person_hour")
    if mixed.simulation is not None:
        _risk_trace(b, mixed)
    for p in sorted(mixed.multipliers):
        if mixed.simulation is None:
            multiplier_id = multiplier_node(b, mixed.state, p, mixed.multipliers[p])
            b.add(f"effort.total.P{p}", "effort.total.base_times_multiplier.v1",
                  [b.node("base_total", "effort.base_total", "person_hour"), b.node("multiplier", multiplier_id, "ratio")],
                  mixed.totals[p], "person_hour", display=mixed.displayed[p].total)
        else:
            b.add(f"effort.total.P{p}", "simulation.aggregate_quantile.v1",
                  [b.node("aggregate_quantile", f"risk.quantile.P{p}", "person_hour")],
                  mixed.totals[p], "person_hour", display=mixed.displayed[p].total)
        for key in mixed.line_order:
            if mixed.simulation is not None:
                b.add(f"effort.line.{key}.P{p}", "simulation.allocate_aggregate_quantile.v1",
                      [b.node("line_base", f"effort.line.{key}.base", "person_hour"),
                       b.node("total", f"effort.total.P{p}", "person_hour"),
                       b.node("base_total", "effort.base_total", "person_hour"),
                       b.node("allocation_weight", f"risk.allocation.{key}", "ratio")],
                      mixed.line_hours[p][key], "person_hour", display=mixed.displayed[p].requirements[key],
                      note="base + weight x (aggregate quantile - base total)")
                continue
            inputs = [b.node("line_base", f"effort.line.{key}.base", "person_hour"),
                      b.node("total", f"effort.total.P{p}", "person_hour"),
                      b.node("base_total", "effort.base_total", "person_hour"),
                      b.const("cv", f"cv.{mixed.cv_class_by_line[key]}", "ratio")]
            package_line = key not in sfp_lines
            if package_line:
                inputs.append((NodeInput(name="cv_class_policy", value=PACKAGE_CV_POLICY, unit="policy",
                                         assertion_id=PACKAGE_CV_ASSERTION), "judgment"))
            note = P50_NOTE if p == 50 else ALLOCATION_NOTE
            b.add(f"effort.line.{key}.P{p}", "allocation.cv_weighted.v1", inputs, mixed.line_hours[p][key], "person_hour",
                  display=mixed.displayed[p].requirements[key], note=note + (PACKAGE_CV_NOTE if package_line else ""))
    for role in ROLES:
        b.add(f"roles.{role}", "sum.v1", [b.node(node_id, node_id, "person_hour") for node_id in role_sources[role]],
              mixed.role_hours[role], "person_hour")
    return b.nodes


def _reconcile_leaves(found: dict[str, CalculationNode], outputs: dict) -> list[str]:
    problems: list[str] = []

    def check(node: CalculationNode, calculated: Decimal) -> None:
        expected = Decimal(node.output.value)
        if not _close(calculated, expected, max(len(node.inputs), 1)):
            problems.append(f"{node.node_id}: leaf arithmetic = {calculated} but node = {expected}")

    def external(node_id: str, value, label: str) -> None:
        node = found.get(node_id)
        if node is None:
            problems.append(f"{node_id}: node missing")
        elif Decimal(node.output.value) != Decimal(value):
            problems.append(f"{node_id}: {node.output.value} but {label} = {value}")

    for node in found.values():
        values: dict[str, Decimal] = {}
        linked: list[Decimal] = []
        for item in node.inputs:
            if item.from_node is None:
                try:
                    values[item.name] = Decimal(item.value)
                except (ArithmeticError, ValueError):
                    pass
                continue
            parent = found.get(item.from_node)
            if parent is None:
                problems.append(f"{node.node_id}: parent {item.from_node} is missing")
                continue
            value = Decimal(parent.output.value)
            values[item.name] = value
            linked.append(value)
            if Decimal(item.value) != value:
                problems.append(f"{node.node_id}: input {item.name} = {item.value} but {item.from_node} = {value}")
            if parent.use_status == "scenario_only" and node.use_status != "scenario_only":
                problems.append(f"{node.node_id}: scenario-only parent {item.from_node} did not propagate")
        formula = node.formula_id
        if formula == "sum.v1":
            check(node, sum(linked, Decimal(0)))
        elif formula in ("effort.item_base.sum_minus_ai.v1", "roles.k_role_map.v1"):
            terms = [(-value if item.name.endswith(".ai_reduction") else value)
                     for item, value in zip((i for i in node.inputs if i.from_node), linked)]
            calculated = sum(terms, Decimal(0))
            check(node, calculated)
        elif formula == "bottom_up.quantity_times_rate.v1":
            check(node, values["quantity"] * values["hours_per_unit"])
        elif formula == "ai.reduction.baseline_minus_adjusted.v1":
            first, second = linked
            check(node, first - second)
        elif formula in ("eligible_hours.divide_throughput_multiplier.v1", "eligible_hours.multiply_time_ratio.v1"):
            parameter = "throughput_multiplier" if formula.startswith("eligible_hours.divide") else "time_ratio"
            eligible, factor = values["eligible_hours"], values[parameter]
            check(node, eligible / factor if parameter == "throughput_multiplier" else eligible * factor)
        elif formula == "allocation.role_split.v1":
            check(node, values["base"] * values["share"])
        elif formula == "simulation.aggregate_quantile.v1":
            check(node, linked[0])
        elif formula == "simulation.allocate_aggregate_quantile.v1":
            check(node, values["line_base"] + values["allocation_weight"] * (values["total"] - values["base_total"]))

    for package in outputs.get("packages", []):
        package_id = package["package_id"]
        if package.get("method") == "bottom_up":
            for line in package.get("lines", []):
                external(f"package.{package_id}.line.{line['index']}", line["hours"],
                         f"outputs package {package_id} line {line['index']} hours")
            external(f"package.{package_id}.base", package["base_hours"], f"outputs package {package_id} base_hours")
        elif package.get("method") == SFP_METHOD:
            bases = [Decimal(node.output.value) for node_id, node in found.items()
                     if node_id.startswith(f"pkg.{package_id}.effort.requirement.") and node_id.endswith(".base")]
            expected = sum(bases, Decimal(0))
            if expected != Decimal(package["base_hours"]):
                problems.append(f"pkg.{package_id}.effort.requirement.*.base: {expected} but outputs package "
                                f"{package_id} base_hours = {package['base_hours']}")
        for role, hours in package.get("role_hours", {}).items():
            prefix = "pkg" if package.get("method") == SFP_METHOD else "package"
            node_id = f"{prefix}.{package_id}.roles.{role}"
            if node_id in found:
                external(node_id, hours, f"outputs package {package_id} role {role}")
    for role, hours in outputs.get("estimate", {}).get("role_hours", {}).items():
        external(f"roles.{role}", hours, f"outputs estimate role {role}")

    ai = outputs.get("ai")
    if ai is not None:
        for detail in ai.get("adjustments", []):
            target = detail["target"]
            activity = target["coverage_key"].removeprefix("functional.")
            if "item_id" in detail:
                stem = f"pkg.{target['package_id']}.ai.item.{detail['item_id']}.{activity}"
                adjusted_id, reduction_id = f"{stem}.adjusted", stem
            else:
                stem = f"package.{target['package_id']}.line.{detail['line_index']}"
                adjusted_id, reduction_id = f"{stem}.ai", f"{stem}.ai_reduction"
            external(adjusted_id, detail["adjusted_eligible"], "outputs AI adjusted_eligible")
            external(reduction_id, detail["savings"], "outputs AI signed savings")
            node = found.get(adjusted_id)
            if node is not None and (node.evidence_status != detail["evidence_status"]
                                     or node.use_status != detail["use_status"]):
                problems.append(f"{adjusted_id}: evidence/use status does not match outputs AI adjustment")

    risk = outputs.get("risk")
    if risk is not None and risk.get("method") == "monte_carlo":
        for label, value in risk["totals"].items():
            external(f"risk.quantile.{label}", value, f"outputs risk totals {label}")
            external(f"effort.total.{label}", value, f"outputs risk totals {label}")
            spread = risk["convergence"]["batches"][label]["relative_spread"]
            external(f"risk.convergence.{label}", spread, f"outputs risk convergence {label}")
        weights = []
        for line, value in risk["allocation_weights"].items():
            external(f"risk.allocation.{line}", value, f"outputs risk allocation {line}")
            weights.append(Decimal(value))
        if not _close(sum(weights, Decimal(0)), Decimal(1), len(weights)):
            problems.append("risk.allocation.*: weights do not sum to one")
        summary = found.get("risk.simulation")
        if summary is None:
            problems.append("risk.simulation: node missing")
        else:
            inputs = {item.name: item.value for item in summary.inputs}
            if inputs.get("seed") != str(risk["seed"]) or inputs.get("trials") != str(risk["trials"]):
                problems.append("risk.simulation: seed/trials do not match outputs risk")
    estimate = outputs.get("estimate", {})
    use_status = estimate.get("use_status")
    total_id = f"effort.total.P{estimate.get('quote_percentile', 70)}"
    if use_status is not None and total_id in found and found[total_id].use_status != use_status:
        problems.append(f"{total_id}: use_status does not match outputs estimate")
    return problems


def reconcile_mixed(nodes: Iterable[CalculationNode | dict[str, Any]], outputs: dict) -> list[str]:
    """Differences between a mixed trace and the run outputs; empty when they agree (rules as in reconcile)."""
    found = trace_nodes(nodes)
    # each role sums package role nodes, which sum item activity hours or lines: bound the rounding by all those terms
    leaves = sum(1 for nid in found if (nid.startswith("pkg.") and nid.endswith(".base")) or ".roles." in nid)
    problems = reconcile_core(found, outputs, base_prefix="effort.line.", alloc_prefix="effort.line.", noun="line",
                              role_terms=lambda roles, lines: roles + lines + leaves,
                              empty_base="effort.line.*: no line nodes")
    return problems + _reconcile_leaves(found, outputs)
