# backend/app/estimation/methods/trace_mixed.py
"""Calculation trace and reconciliation for Phase 2 and Phase 3 mixed runs (BOE-05).

The SFP package's own nodes are the legacy sub-trace under ``pkg.<WP>.`` (no totals inside the prefix), reading the
normalized benchmark rate ``benchmark.rate_per_sfp``. Bottom-up lines, analogy comparables and judgment values are
``package.<WP>.*`` nodes whose inputs are assertions rated by their stated basis. The run level adds one line node
per priced line (``effort.line.<key>.*``), base hours, totals and roles. Phase 3 adds AI formulas and signed reductions;
Monte Carlo runs replace cone allocation with model assertions, summary quantiles and variance-contribution weights.
Compute adds priced usage leaves, known subtotals, allowances and purpose totals without numeric unknown leaves.

Pure: no I/O. Trace construction records the engine's values; reconciliation independently checks their leaf arithmetic."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable, Iterable

from app.estimation.compute.budget import exact_product, exact_sum
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.estimate import ROLES, Estimate
from app.estimation.engine.schemas import ItemClassification
from app.estimation.methods.aggregate import SFP_METHOD, MixedEstimate
from app.estimation.methods.calculators import PackageEstimate
from app.estimation.registry import Registry
from app.estimation.risk.catalog_loader import RiskPolicy
from app.estimation.risk.schemas import RiskModelInput
from app.estimation.risk.simulation import simulate
from app.estimation.trace import (
    ALLOCATION_NOTE, EVIDENCE_ORDER, P50_NOTE, CalculationNode, NodeInput, _Builder, _close, multiplier_node, own_multiplier_node,
    reconcile_core, trace_estimate, trace_nodes, weakest,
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
               ai_details: dict[int, dict] | None = None, *, exact: bool = False) -> tuple[str, dict[str, str]]:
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
            unadjusted_hours = exact_product(ln.quantity, ln.hours_per_unit) if exact \
                else ln.quantity * ln.hours_per_unit
            b.add(unadjusted_id, "bottom_up.quantity_times_rate.v1", [quantity, rate],
                  unadjusted_hours, "person_hour", note=note)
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
             ai_details: dict[int, dict] | None = None, *, exact: bool = False) -> tuple[str, dict[str, str]]:
    """A non-SFP package's nodes: its base node id and its role node ids."""
    pid = f"package.{est.package_id}"
    if est.method == "bottom_up":
        return _bottom_up(b, pid, est, ai_details, exact=exact)
    base_id = _analogy(b, pid, est) if est.method == "analogy" else _judgment(b, pid, est)
    return base_id, _split_roles(b, pid, base_id, est)


def _policy_input(name: str, value: str, assertion: str, status: str = "judgment"):
    return NodeInput(name=name, value=value, unit="policy", assertion_id=assertion), status


def _basis_inputs(basis, prefix: str):
    inputs = [_policy_input("basis_note", basis.note, f"{prefix}.basis.note", basis.status)]
    for name in ("source_id", "locator"):
        value = getattr(basis, name)
        if value is not None:
            inputs.append(_policy_input(name, value, f"{prefix}.basis.{name}", basis.status))
    return inputs


def _risk_trace(b: _Builder, mixed: MixedEstimate) -> None:
    """Persist model parameters and simulation summaries, never the per-trial samples."""
    simulation = mixed.simulation
    model = mixed.risk_model
    policy = mixed.risk_policy
    assert simulation is not None and model is not None and policy is not None
    parameters = []
    for driver in model.drivers:
        node_id = f"risk.driver.{driver.driver_id}"
        b.add(node_id, "risk.shared_driver.v1",
              [_policy_input("driver_id", driver.driver_id, f"{node_id}.id"),
               _policy_input("title", driver.title, f"{node_id}.title")], Decimal(0), "ratio")
        parameters.append(b.node("driver", node_id, "ratio"))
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
        inputs += _basis_inputs(entry.basis, node_id)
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
            _policy_input("title", event.title, f"{node_id}.title", event.impact_basis.status),
            _policy_input("driver", event.driver, f"{node_id}.driver", event.impact_basis.status),
            _policy_input("owner", event.owner, f"{node_id}.owner", event.impact_basis.status),
            _policy_input("treatment", event.treatment, f"{node_id}.treatment", event.impact_basis.status),
            _policy_input("overlap", event.overlap, f"{node_id}.overlap", event.impact_basis.status),
        ]
        inputs += [b.literal(f"share.{a.package_id}", a.share, "fraction", assertion=f"{node_id}.share.{a.package_id}",
                             status=event.impact_basis.status) for a in event.allocations]
        inputs += _basis_inputs(event.impact_basis, node_id)
        b.add(node_id, "risk.triangular.parameters.v1", inputs, event.mode_hours, "person_hour",
              note=f"{event.treatment}; overlap={event.overlap}")
        parameters.append(b.node("event", node_id, "person_hour"))
    for index, allowance in enumerate(model.allowances):
        node_id = f"risk.allowance.{index}"
        inputs = [b.literal("hours", allowance.hours, "person_hour", assertion=f"{node_id}.hours",
                            status=allowance.basis.status)]
        inputs += [b.literal(f"share.{a.package_id}", a.share, "fraction", assertion=f"{node_id}.share.{a.package_id}",
                             status=allowance.basis.status) for a in allowance.allocations]
        inputs.append(_policy_input("covered_risks", ",".join(allowance.risk_ids), f"{node_id}.risk_ids",
                                    allowance.basis.status))
        inputs += _basis_inputs(allowance.basis, node_id)
        b.add(node_id, "risk.deterministic_allowance.v1", inputs, allowance.hours, "person_hour")
        parameters.append(b.node("allowance", node_id, "person_hour"))
    b.add("risk.simulation", "monte_carlo.splitmix64_acklam.summary.v1",
          [b.node("adjusted_base", "effort.base_total", "person_hour"), *parameters,
           b.literal("seed", Decimal(simulation.seed), "count", assertion="risk.seed", status="judgment"),
           b.literal("trials", Decimal(simulation.trials), "count", assertion="risk.trials", status="judgment"),
           _policy_input("algorithm", simulation.algorithm, "risk.policy.algorithm"),
           _policy_input("policy_version", policy.version, "risk.policy.version"),
           _policy_input("quantile_rule", policy.quantile_rule, "risk.policy.quantile_rule"),
           _policy_input("allocation_rule", policy.allocation_rule, "risk.policy.allocation_rule"),
           _policy_input("convergence_rule", policy.convergence_rule, "risk.policy.convergence_rule"),
           b.literal("convergence_threshold", policy.convergence_threshold, "fraction",
                     assertion="risk.policy.convergence_threshold", status="judgment"),
           b.literal("convergence_batches", Decimal(policy.convergence_batches), "count",
                     assertion="risk.policy.convergence_batches", status="judgment")],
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


COMPUTE_ATTRIBUTION_FIELDS = (
    "usage_id", "kind", "status", "reason", "quantity", "unit", "price_id", "price_version",
    "provider", "model", "price_per_unit", "currency", "effective_from", "effective_to",
    "price_basis", "billing_role", "bundle_id", "basis",
)


def _serialized(value) -> str:
    return "null" if value is None else str(value)


def _compute_attribution(line: dict, prefix: str):
    return [
        _policy_input(f"attribution.{line['usage_id']}.{field}", _serialized(line[field]),
                      f"{prefix}.attribution.{field}")
        for field in COMPUTE_ATTRIBUTION_FIELDS
    ]


def _compute_trace(b: _Builder, budgets: list[dict]) -> None:
    """Trace calculable compute leaves and purpose totals; unknowns remain assertions, never zero-valued leaves."""
    for budget in budgets:
        purpose = budget["purpose"]
        prefix = f"compute.{purpose}"
        known_lines = []
        unknown_inputs = []
        for line in budget["lines"]:
            node_id = f"{prefix}.usage.{line['usage_id']}"
            if line["status"] == "calculated":
                inputs = [
                    b.literal("quantity", Decimal(line["quantity"]), "count",
                              assertion=f"{node_id}.quantity", status="judgment"),
                    b.literal("price_per_unit", Decimal(line["price_per_unit"]), "money_per_unit",
                              assertion=f"{node_id}.price", status="judgment"),
                    *_compute_attribution(line, node_id),
                ]
                b.add(node_id, "compute.quantity_times_price.v1", inputs, Decimal(line["amount"]), "money",
                      display=Decimal(line["display_amount"]),
                      note=f"archived catalog {budget['catalog_version']}; {line['kind']}")
                known_lines.append(b.node(line["usage_id"], node_id, "money"))
            else:
                unknown_inputs.append(_policy_input(
                    f"unknown.{line['usage_id']}", line["reason"], f"{prefix}.usage.{line['usage_id']}.unknown",
                ))
                unknown_inputs.extend(_compute_attribution(line, node_id))
        subtotal_id = f"{prefix}.known_subtotal"
        purpose_inputs = [
            _policy_input("catalog_version", budget["catalog_version"], f"{subtotal_id}.catalog_version"),
            _policy_input("purpose_currency", _serialized(budget["currency"]), f"{subtotal_id}.currency"),
        ]
        b.add(subtotal_id, "compute.known_subtotal.v1", [*known_lines, *unknown_inputs, *purpose_inputs],
              Decimal(budget["known_subtotal"]), "money", display=Decimal(budget["display_known_subtotal"]),
              note="known full-precision usage charges only; unknown charges are not zero")
        allowance_id = f"{prefix}.allowance"
        b.add(allowance_id, "compute.forecast_allowance.v1", [
            b.literal("allowance", Decimal(budget["allowance"]), "money",
                      assertion=f"{allowance_id}.forecast", status="judgment"),
        ], Decimal(budget["allowance"]), "money", display=Decimal(budget["display_allowance"]))
        if budget["total"] is not None:
            b.add(f"{prefix}.total", "compute.total.known_subtotal_plus_allowance.v1", [
                b.node("known_subtotal", subtotal_id, "money"), b.node("allowance", allowance_id, "money"),
            ], Decimal(budget["total"]), "money", display=Decimal(budget["display_total"]))


def build_mixed_trace(mixed: MixedEstimate, reg: Registry, classes: dict[str, ItemClassification], state: str,
                      adopted: str, compute: list[dict] | None = None, *, exact: bool = False) -> list[CalculationNode]:
    """The calculation nodes of a mixed estimate, upstream first. ``adopted`` is as in build_trace."""
    b = _Builder(reg, f"identification.{adopted}", record_input_evidence=mixed.uncertainty_method is not None,
                 scenario_only=mixed.sensitivity)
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
            line_source[est.package_id], roles = _package(b, est, bottom_up_ai.get(est.package_id), exact=exact)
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
            own = mixed.own_allowance if p != 50 else None
            multiplier_id = multiplier_node(b, mixed.state, p, mixed.multipliers[p]) if own is None \
                else own_multiplier_node(b, p, own, mixed.multipliers[p])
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
    if compute:
        _compute_trace(b, compute)
    return b.nodes


def _same_input(actual: str, expected) -> bool:
    if isinstance(expected, (Decimal, int)) and not isinstance(expected, bool):
        try:
            return Decimal(actual) == Decimal(expected)
        except (ArithmeticError, ValueError):
            return False
    return actual == expected


def _expected_basis(basis) -> dict:
    expected = {"basis_note": basis.note}
    for name in ("source_id", "locator"):
        value = getattr(basis, name)
        if value is not None:
            expected[name] = value
    return expected


def _check_risk_node(problems: list[str], found: dict[str, CalculationNode], node_id: str, formula: str,
                     inputs: dict, *, output: Decimal | None = None, evidence: str | None = None,
                     note: str | None = None, check_note: bool = False) -> None:
    node = found.get(node_id)
    if node is None:
        problems.append(f"{node_id}: node missing")
        return
    if node.formula_id != formula:
        problems.append(f"{node_id}: formula {node.formula_id} does not match outputs risk model {formula}")
    actual = {item.name: item.value for item in node.inputs}
    if set(actual) != set(inputs):
        problems.append(f"{node_id}: input names {sorted(actual)} do not match outputs risk model {sorted(inputs)}")
    for name, expected in inputs.items():
        if name in actual and not _same_input(actual[name], expected):
            problems.append(f"{node_id}: input {name} = {actual[name]} does not match outputs risk model {expected}")
    if output is not None and Decimal(node.output.value) != output:
        problems.append(f"{node_id}: output {node.output.value} does not match outputs risk model {output}")
    if evidence is not None and node.evidence_status != evidence:
        problems.append(f"{node_id}: evidence {node.evidence_status} does not match outputs risk model {evidence}")
    if (check_note or note is not None) and node.note != note:
        problems.append(f"{node_id}: note does not match outputs risk model")


def _check_risk_model_trace(found: dict[str, CalculationNode], model: RiskModelInput, risk: dict) -> list[str]:
    problems: list[str] = []
    for driver in model.drivers:
        _check_risk_node(problems, found, f"risk.driver.{driver.driver_id}", "risk.shared_driver.v1",
                         {"driver_id": driver.driver_id, "title": driver.title}, output=Decimal(0))
    for entry in model.packages:
        inputs = {"p50": entry.p50, **_expected_basis(entry.basis)}
        if entry.distribution == "split_lognormal":
            inputs.update(p10=entry.p10, p90=entry.p90, loading=entry.loading)
            if entry.driver_id is not None:
                inputs["shared_driver"] = entry.driver_id
        _check_risk_node(problems, found, f"risk.package.{entry.package_id}.distribution",
                         f"risk.{entry.distribution}.parameters.v1", inputs, output=entry.p50,
                         evidence=entry.basis.status, note=entry.rationale, check_note=True)
    for event in model.events:
        node_id = f"risk.event.{event.risk_id}.impact"
        inputs = {
            "probability": event.probability, "low_hours": event.low_hours, "mode_hours": event.mode_hours,
            "high_hours": event.high_hours, "title": event.title, "driver": event.driver, "owner": event.owner,
            "treatment": event.treatment, "overlap": event.overlap, **_expected_basis(event.impact_basis),
            **{f"share.{a.package_id}": a.share for a in event.allocations},
        }
        _check_risk_node(problems, found, node_id, "risk.triangular.parameters.v1", inputs,
                         output=event.mode_hours, evidence=event.impact_basis.status,
                         note=f"{event.treatment}; overlap={event.overlap}")
    for index, allowance in enumerate(model.allowances):
        inputs = {
            "hours": allowance.hours, "covered_risks": ",".join(allowance.risk_ids),
            **_expected_basis(allowance.basis),
            **{f"share.{a.package_id}": a.share for a in allowance.allocations},
        }
        _check_risk_node(problems, found, f"risk.allowance.{index}", "risk.deterministic_allowance.v1", inputs,
                         output=allowance.hours, evidence=allowance.basis.status)
    summary = found.get("risk.simulation")
    if summary is not None:
        inputs = {item.name: item.value for item in summary.inputs}
        batches = risk["convergence"]["batches"]["P50"]["batch_quantiles"]
        expected = {
            "algorithm": risk["algorithm"], "seed": risk["seed"], "trials": risk["trials"],
            "quantile_rule": risk["quantile_rule"], "allocation_rule": risk["allocation_rule"],
            "convergence_rule": risk["convergence"]["rule"],
            "convergence_threshold": Decimal(risk["convergence"]["threshold"]),
            "convergence_batches": len(batches),
        }
        for name, value in expected.items():
            if name not in inputs or not _same_input(inputs[name], value):
                problems.append(f"risk.simulation: input {name} does not match outputs risk policy")
        if "policy_version" not in inputs:
            problems.append("risk.simulation: archived risk policy version is missing")
    quantile_formulas = {"sorted_linear.v1": "simulation.quantile.sorted_linear.v1"}
    allocation_formulas = {"variance_contribution.v1": "simulation.variance_contribution.v1"}
    convergence_formulas = {"ten_batch_relative_spread.v1": "simulation.ten_batch_relative_spread.v1"}
    for label in risk["totals"]:
        node = found.get(f"risk.quantile.{label}")
        if node is not None:
            expected_formula = quantile_formulas.get(risk["quantile_rule"])
            if node.formula_id != expected_formula:
                problems.append(f"risk.quantile.{label}: formula does not match outputs risk quantile_rule")
            percentile = next((item for item in node.inputs if item.name == "percentile"), None)
            if percentile is None or percentile.value != str(int(label[1:])):
                problems.append(f"risk.quantile.{label}: percentile input does not match its node ID")
        convergence = found.get(f"risk.convergence.{label}")
        if convergence is not None and convergence.formula_id != convergence_formulas.get(risk["convergence"]["rule"]):
            problems.append(f"risk.convergence.{label}: formula does not match outputs risk convergence rule")
    for line in risk["allocation_weights"]:
        node = found.get(f"risk.allocation.{line}")
        if node is not None and node.formula_id != allocation_formulas.get(risk["allocation_rule"]):
            problems.append(f"risk.allocation.{line}: formula does not match outputs risk allocation_rule")
    return problems


def _simulation_policy(risk: dict, outputs: dict) -> RiskPolicy:
    trials = int(risk["trials"])
    batches = len(risk["convergence"]["batches"]["P50"]["batch_quantiles"])
    uncertainty = outputs["uncertainty"]
    return RiskPolicy(
        version="stored-run-policy", algorithm=risk["algorithm"], default_trials=trials, max_trials=trials,
        quantile_rule=risk["quantile_rule"], convergence_batches=batches,
        convergence_rule=risk["convergence"]["rule"],
        convergence_threshold=Decimal(risk["convergence"]["threshold"]), allocation_rule=risk["allocation_rule"],
        quote_version=uncertainty["quote_policy"]["version"],
        default_quote_percentile=uncertainty["quote_policy"]["percentile"],
        uncertainty_display=uncertainty["label"],
    )


def _simulation_bases(found: dict[str, CalculationNode], outputs: dict) -> tuple[dict[str, Decimal], dict[str, str]]:
    prefix, suffix = "effort.line.", ".base"
    bases = {node_id[len(prefix):-len(suffix)]: Decimal(node.output.value)
             for node_id, node in found.items() if node_id.startswith(prefix) and node_id.endswith(suffix)}
    owners = {}
    for package in outputs.get("packages", []):
        package_id = package["package_id"]
        if package.get("method") == SFP_METHOD:
            for r_id in package.get("r_ids", []):
                if r_id in bases:
                    owners[r_id] = package_id
        elif package_id in bases:
            owners[package_id] = package_id
    return bases, owners


def _reconcile_simulation(found: dict[str, CalculationNode], outputs: dict, model: RiskModelInput) -> list[str]:
    risk = outputs["risk"]
    problems: list[str] = []
    bases, line_package = _simulation_bases(found, outputs)
    if set(bases) != set(line_package):
        return [f"risk.simulation: line-package mapping {sorted(line_package)} does not cover {sorted(bases)}"]
    try:
        expected = simulate(bases, line_package, model, _simulation_policy(risk, outputs))
    except (EstimationError, ArithmeticError, ValueError, TypeError) as exc:
        return [f"risk.simulation: deterministic recomputation failed: {type(exc).__name__}: {exc}"]

    def numeric(label: str, actual, wanted: Decimal) -> None:
        try:
            matches = Decimal(str(actual)) == wanted
        except (ArithmeticError, ValueError):
            matches = False
        if not matches:
            problems.append(f"{label}: {actual} does not match deterministic simulation {wanted}")

    if risk["algorithm"] != expected.algorithm:
        problems.append("outputs risk algorithm does not match deterministic simulation")
    numeric("risk.seed", risk["seed"], Decimal(expected.seed))
    numeric("risk.trials", risk["trials"], Decimal(expected.trials))
    for percentile, wanted in expected.totals.items():
        label = f"P{percentile}"
        numeric(f"outputs risk totals.{label}", risk["totals"].get(label), wanted)
        node = found.get(f"risk.quantile.{label}")
        if node is None:
            problems.append(f"risk.quantile.{label}: node missing")
        else:
            numeric(f"risk.quantile.{label}", node.output.value, wanted)
        statistics = expected.batch_statistics[percentile]
        recorded = risk["convergence"]["batches"].get(label, {})
        actual_batches = recorded.get("batch_quantiles", [])
        wanted_batches = statistics["batch_quantiles"]
        if len(actual_batches) != len(wanted_batches) or any(
            Decimal(str(actual)) != wanted for actual, wanted in zip(actual_batches, wanted_batches)
        ):
            problems.append(f"outputs risk convergence.{label}.batch_quantiles: deterministic simulation mismatch")
        numeric(f"outputs risk convergence.{label}.relative_spread", recorded.get("relative_spread"),
                statistics["relative_spread"])
        convergence = found.get(f"risk.convergence.{label}")
        if convergence is not None:
            numeric(f"risk.convergence.{label}", convergence.output.value, statistics["relative_spread"])
    if risk["converged"] != expected.converged or risk["convergence"]["converged"] != expected.converged:
        problems.append("outputs risk convergence: converged flag does not match deterministic simulation")
    expected_use = "scenario_only" if outputs.get("scenario", {}).get("use_status") == "scenario_only" \
        else expected.use_status
    if risk["use_status"] != expected_use or list(risk["warnings"]) != list(expected.warnings):
        problems.append("outputs risk use_status/warnings do not match deterministic simulation")
    if set(risk["allocation_weights"]) != set(expected.allocation_weights):
        problems.append("outputs risk allocation_weights: line keys do not match deterministic simulation")
    for line, wanted in expected.allocation_weights.items():
        numeric(f"outputs risk allocation_weights.{line}", risk["allocation_weights"].get(line), wanted)
        node = found.get(f"risk.allocation.{line}")
        if node is None:
            problems.append(f"risk.allocation.{line}: node missing")
        else:
            numeric(f"risk.allocation.{line}", node.output.value, wanted)
    return problems


def _ai_identity_problems(detail: dict, *, exact: bool = False) -> list[str]:
    eligible = Decimal(detail["baseline_eligible"])
    adjusted = Decimal(detail["adjusted_eligible"])
    unaffected = Decimal(detail["unaffected"])
    if exact:
        expected = {
            "baseline": exact_sum((eligible, unaffected)),
            "resultant": exact_sum((adjusted, unaffected)),
            "adjustment": exact_sum((adjusted, eligible.copy_negate())),
            "savings": exact_sum((eligible, adjusted.copy_negate())),
            "added": max(exact_sum((adjusted, eligible.copy_negate())), Decimal(0)),
        }
    else:
        expected = {
            "baseline": eligible + unaffected,
            "resultant": adjusted + unaffected,
            "adjustment": adjusted - eligible,
            "savings": eligible - adjusted,
            "added": max(adjusted - eligible, Decimal(0)),
        }
    problems = []
    for name, wanted in expected.items():
        actual = Decimal(detail[name])
        if actual != wanted:
            problems.append(f"outputs AI {name}: {actual} does not satisfy AI identity {wanted}")
    if Decimal(detail["savings"]) != -Decimal(detail["adjustment"]):
        problems.append("outputs AI savings/adjustment: signed identities contradict each other")
    return problems


def _reconcile_leaves(found: dict[str, CalculationNode], outputs: dict, *, exact: bool = False) -> list[str]:
    problems: list[str] = []
    phase3 = "uncertainty" in outputs

    def check(node: CalculationNode, calculated: Decimal, *, terms: int | None = None) -> None:
        expected = Decimal(node.output.value)
        tolerance = max(len(node.inputs), 1) if terms is None else terms
        if not _close(calculated, expected, tolerance):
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
        evidence: list[str] = []
        for item in node.inputs:
            if item.from_node is None:
                if item.evidence_status is not None:
                    evidence.append(item.evidence_status)
                try:
                    values[item.name] = Decimal(item.value)
                except (ArithmeticError, ValueError):
                    pass
                continue
            parent = found.get(item.from_node)
            if parent is None:
                problems.append(f"{node.node_id}: parent {item.from_node} is missing")
                continue
            evidence.append(item.evidence_status or parent.evidence_status)
            value = Decimal(parent.output.value)
            values[item.name] = value
            linked.append(value)
            if Decimal(item.value) != value:
                problems.append(f"{node.node_id}: input {item.name} = {item.value} but {item.from_node} = {value}")
            if parent.use_status == "scenario_only" and node.use_status != "scenario_only":
                problems.append(f"{node.node_id}: scenario-only parent {item.from_node} did not propagate")
        if phase3 or evidence:
            expected_evidence = weakest(evidence) or "judgment"
            if phase3 and node.evidence_status != expected_evidence:
                problems.append(f"{node.node_id}: evidence {node.evidence_status} does not match weakest input "
                                f"{expected_evidence}")
            elif EVIDENCE_ORDER.index(node.evidence_status) < EVIDENCE_ORDER.index(expected_evidence):
                problems.append(f"{node.node_id}: evidence {node.evidence_status} is stronger than parent evidence "
                                f"{expected_evidence}")
        formula = node.formula_id
        if formula in ("sum.v1", "sfp.sum.v1"):
            check(node, exact_sum(linked) if exact else sum(linked, Decimal(0)))
        elif formula == "sfp.item_weight.v1":
            check(node, values["weight"])
        elif formula == "effort.level1.size_times_pdr.v1":
            check(node, values["size"] * values["pdr_p50"])
        elif formula == "activity_split.ratio.v1":
            check(node, Decimal(0) if node.note == "excluded" else values["level1"] * values["ratio"] / values["ratio_sum"])
        elif formula == "unit_conversion.factor.v1":
            check(node, values["size"] * values["factor"])
        elif formula == "unit_conversion.rate_per_size.v1":
            check(node, values["pdr_p50"] * values["factor"])
        elif formula in ("effort.item_base.sum_minus_ai.v1", "roles.k_role_map.v1"):
            terms = [(-value if item.name.endswith(".ai_reduction") else value)
                     for item, value in zip((i for i in node.inputs if i.from_node), linked)]
            calculated = sum(terms, Decimal(0))
            check(node, calculated)
        elif formula == "bottom_up.quantity_times_rate.v1":
            calculated = exact_product(values["quantity"], values["hours_per_unit"]) if exact \
                else values["quantity"] * values["hours_per_unit"]
            check(node, calculated)
        elif formula == "bottom_up.apply_ai_adjustment.v1":
            calculated = exact_sum((values["unadjusted_hours"], values["signed_reduction"].copy_negate())) if exact \
                else values["unadjusted_hours"] - values["signed_reduction"]
            check(node, calculated, terms=4)
        elif formula == "ai.reduce_by_r.v1":
            check(node, values["baseline_hours"] * values["r"])
        elif formula == "ai.reduction.baseline_minus_adjusted.v1":
            first, second = linked
            check(node, exact_sum((first, second.copy_negate())) if exact else first - second)
        elif formula in ("eligible_hours.divide_throughput_multiplier.v1", "eligible_hours.multiply_time_ratio.v1"):
            parameter = "throughput_multiplier" if formula.startswith("eligible_hours.divide") else "time_ratio"
            eligible, factor = values["eligible_hours"], values[parameter]
            if factor == 1:
                calculated = eligible
            elif parameter == "throughput_multiplier":
                calculated = eligible / factor
            else:
                calculated = exact_product(eligible, factor) if exact else eligible * factor
            check(node, calculated)
        elif formula == "allocation.role_split.v1":
            check(node, values["base"] * values["share"])
        elif formula == "simulation.aggregate_quantile.v1":
            check(node, linked[0])
        elif formula == "simulation.allocate_aggregate_quantile.v1":
            check(node, values["line_base"] + values["allocation_weight"] * (values["total"] - values["base_total"]))
        elif formula == "compute.quantity_times_price.v1":
            check(node, exact_product(values["quantity"], values["price_per_unit"]))
        elif formula in ("compute.known_subtotal.v1", "compute.total.known_subtotal_plus_allowance.v1"):
            check(node, exact_sum(linked))
        elif formula == "compute.forecast_allowance.v1":
            check(node, values["allowance"])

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
            problems.extend(_ai_identity_problems(detail, exact=exact))
            target = detail["target"]
            activity = target["coverage_key"].removeprefix("functional.")
            if "item_id" in detail:
                stem = f"pkg.{target['package_id']}.ai.item.{detail['item_id']}.{activity}"
                adjusted_id, reduction_id = f"{stem}.adjusted", stem
                baseline_id = f"pkg.{target['package_id']}.effort.item.{detail['item_id']}.{activity}"
            else:
                stem = f"package.{target['package_id']}.line.{detail['line_index']}"
                adjusted_id, reduction_id = f"{stem}.ai", f"{stem}.ai_reduction"
                baseline_id = f"{stem}.unadjusted"
            external(baseline_id, detail["baseline_eligible"], "outputs AI baseline_eligible")
            external(adjusted_id, detail["adjusted_eligible"], "outputs AI adjusted_eligible")
            external(reduction_id, detail["savings"], "outputs AI signed savings")
            node = found.get(adjusted_id)
            if node is not None:
                if node.formula_id != detail["formula"]:
                    problems.append(f"{adjusted_id}: formula does not match outputs AI adjustment")
                expected_note = f"{detail['assumption_id']} {detail['assumption_version']}; {detail['original_metric']}"
                if node.note != expected_note:
                    problems.append(f"{adjusted_id}: assumption/version/metric does not match outputs AI adjustment")
                parameter = next((item for item in node.inputs if item.name == detail["parameter_type"]), None)
                if parameter is None or not _same_input(parameter.value, Decimal(detail["effect"])):
                    problems.append(f"{adjusted_id}: parameter/effect does not match outputs AI adjustment")
                elif parameter.assertion_id != detail["assertion"]:
                    problems.append(f"{adjusted_id}: application assertion does not match outputs AI adjustment")
                if (node.evidence_status != detail["evidence_status"]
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
        try:
            model = RiskModelInput.model_validate(risk["model"])
        except (ValueError, TypeError) as exc:
            problems.append(f"outputs risk model is invalid: {type(exc).__name__}: {exc}")
        else:
            problems.extend(_check_risk_model_trace(found, model, risk))
            problems.extend(_reconcile_simulation(found, outputs, model))

    for budget in outputs.get("internal", {}).get("compute", []):
        purpose = budget["purpose"]
        prefix = f"compute.{purpose}"
        subtotal = found.get(f"{prefix}.known_subtotal")
        subtotal_inputs = {} if subtotal is None else {item.name: item.value for item in subtotal.inputs}
        expected_reasons = [f"{line['usage_id']}: {line['reason']}" for line in budget["lines"]
                            if line["reason"] is not None]
        if list(budget["reasons"]) != expected_reasons:
            problems.append(f"outputs compute {purpose}: reason list does not match the exact line-derived reasons")
        expected_status = "not_calculated" if expected_reasons else "calculated"
        if budget["status"] != expected_status:
            problems.append(f"outputs compute {purpose}: status does not match the exact line-derived reasons")
        if subtotal_inputs.get("catalog_version") != budget["catalog_version"]:
            problems.append(f"{prefix}.known_subtotal: catalog_version does not match archived attribution")
        expected_currency = next((line["currency"] for line in budget["lines"] if line["amount"] is not None), None)
        if budget["currency"] != expected_currency:
            problems.append(f"outputs compute {purpose}: purpose currency does not match its priced lines")
        if subtotal_inputs.get("purpose_currency") != _serialized(budget["currency"]):
            problems.append(f"{prefix}.known_subtotal: purpose currency does not match outputs")
        for line in budget["lines"]:
            if line["amount"] is not None and line["currency"] != expected_currency:
                problems.append(f"{prefix}.usage.{line['usage_id']}: line currency contradicts purpose currency")
            node_id = f"{prefix}.usage.{line['usage_id']}"
            node = found.get(node_id)
            inputs = subtotal_inputs if node is None else {item.name: item.value for item in node.inputs}
            for field in COMPUTE_ATTRIBUTION_FIELDS:
                input_name = f"attribution.{line['usage_id']}.{field}"
                if inputs.get(input_name) != _serialized(line[field]):
                    problems.append(f"{node_id}: {field} does not match serialized archived attribution")
            if line["status"] == "calculated":
                if line["reason"] is not None or line["amount"] is None or line["display_amount"] is None:
                    problems.append(f"{node_id}: calculated status contradicts reason/charge fields")
                    continue
                external(node_id, line["amount"], f"outputs compute {purpose} usage {line['usage_id']}")
                if node is not None:
                    if node.display is None or Decimal(node.display.value) != Decimal(line["display_amount"]):
                        problems.append(f"{node_id}: display does not match outputs compute charge")
                    for name in ("quantity", "price_per_unit"):
                        try:
                            matches = name in inputs and _same_input(inputs[name], Decimal(line[name]))
                        except (ArithmeticError, ValueError, TypeError):
                            matches = False
                        if not matches:
                            problems.append(f"{node_id}: {name} does not match outputs compute usage/price")
            else:
                if node_id in found:
                    problems.append(f"{node_id}: unknown compute must not have a zero/numeric charge node")
                if line["amount"] is not None or line["display_amount"] is not None or line["reason"] is None:
                    problems.append(f"{node_id}: not_calculated status contradicts reason/charge fields")
                if subtotal_inputs.get(f"unknown.{line['usage_id']}") != line["reason"]:
                    problems.append(f"{prefix}.known_subtotal: unknown reason for {line['usage_id']} is missing or altered")
        external(f"{prefix}.known_subtotal", budget["known_subtotal"], f"outputs compute {purpose} known_subtotal")
        external(f"{prefix}.allowance", budget["allowance"], f"outputs compute {purpose} allowance")
        try:
            expected_subtotal = exact_sum(Decimal(line["amount"]) for line in budget["lines"]
                                          if line["amount"] is not None)
            if Decimal(budget["known_subtotal"]) != expected_subtotal:
                problems.append(f"outputs compute {purpose}: known_subtotal does not equal the exact line sum")
        except (ArithmeticError, ValueError, TypeError) as exc:
            problems.append(f"outputs compute {purpose}: exact line sum failed: {type(exc).__name__}")
        for suffix, field in (("known_subtotal", "display_known_subtotal"), ("allowance", "display_allowance")):
            node = found.get(f"{prefix}.{suffix}")
            if node is not None and (node.display is None or Decimal(node.display.value) != Decimal(budget[field])):
                problems.append(f"{prefix}.{suffix}: display does not match outputs compute {field}")
        total_id = f"{prefix}.total"
        if budget["total"] is None:
            if total_id in found:
                problems.append(f"{total_id}: an incomplete purpose must not have a numeric total")
            if not expected_reasons:
                problems.append(f"outputs compute {purpose}: complete lines are missing their numeric total")
        else:
            if expected_reasons:
                problems.append(f"outputs compute {purpose}: incomplete lines have a fabricated numeric total")
            external(total_id, budget["total"], f"outputs compute {purpose} total")
            total_node = found.get(total_id)
            if total_node is not None and (
                total_node.display is None or Decimal(total_node.display.value) != Decimal(budget["display_total"])
            ):
                problems.append(f"{total_id}: display does not match outputs compute display_total")
            try:
                expected_total = exact_sum((Decimal(budget["known_subtotal"]), Decimal(budget["allowance"])))
                if Decimal(budget["total"]) != expected_total:
                    problems.append(f"outputs compute {purpose}: total does not equal subtotal plus allowance")
            except (ArithmeticError, ValueError, TypeError) as exc:
                problems.append(f"outputs compute {purpose}: exact total check failed: {type(exc).__name__}")
        if purpose == "implementation":
            for row in outputs.get("internal", {}).get("economics", []):
                for field, expected in (("compute_total", budget["display_total"]),
                                        ("compute_currency", budget["currency"])):
                    if field not in row or row[field] != expected:
                        problems.append(f"economics {row['row_id']}: {field} is missing or does not match implementation")

    estimate = outputs.get("estimate", {})
    use_status = estimate.get("use_status")
    total_id = f"effort.total.P{estimate.get('quote_percentile', 70)}"
    if use_status is not None and total_id in found and found[total_id].use_status != use_status:
        problems.append(f"{total_id}: use_status does not match outputs estimate")
    return problems


def reconcile_mixed(
    nodes: Iterable[CalculationNode | dict[str, Any]], outputs: dict, *, exact: bool | None = None
) -> list[str]:
    """Differences between a mixed trace and the run outputs; empty when they agree (rules as in reconcile)."""
    if exact is None:
        exact = outputs.get("client", {}).get("bidding_methodology") == "story_points"
    found = trace_nodes(nodes)
    # each role sums package role nodes, which sum item activity hours or lines: bound the rounding by all those terms
    leaves = sum(1 for nid in found if (nid.startswith("pkg.") and nid.endswith(".base")) or ".roles." in nid)
    problems = reconcile_core(found, outputs, base_prefix="effort.line.", alloc_prefix="effort.line.", noun="line",
                              role_terms=lambda roles, lines: roles + lines + leaves,
                              empty_base="effort.line.*: no line nodes")
    return problems + _reconcile_leaves(found, outputs, exact=exact)
