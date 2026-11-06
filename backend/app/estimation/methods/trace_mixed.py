# backend/app/estimation/methods/trace_mixed.py
"""Calculation trace and reconciliation for a mixed run (BOE-05, Phase 2).

The SFP package's own nodes are the legacy sub-trace under ``pkg.<WP>.`` (no totals inside the prefix), reading the
normalized benchmark rate ``benchmark.rate_per_sfp``. Bottom-up lines, analogy comparables and judgment values are
``package.<WP>.*`` nodes whose inputs are assertions rated by their stated basis. The run level adds one line node
per priced line (``effort.line.<key>.*``), the base total, the cone multipliers, the totals and the roles.

Pure: no I/O. The trace records the engine's own values; it never recomputes them."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable, Iterable

from app.estimation.engine.estimate import ROLES, Estimate
from app.estimation.engine.schemas import ItemClassification
from app.estimation.methods.aggregate import SFP_METHOD, MixedEstimate
from app.estimation.methods.calculators import PackageEstimate
from app.estimation.registry import Registry
from app.estimation.trace import (
    ALLOCATION_NOTE, P50_NOTE, CalculationNode, NodeInput, _Builder, _close, multiplier_node, trace_estimate, weakest,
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


def _bottom_up(b: _Builder, pid: str, est: PackageEstimate) -> tuple[str, dict[str, str]]:
    by_role: dict[str, list] = {}
    for ln in est.lines:
        lid = f"{pid}.line.{ln.index}"
        b.add(lid, "bottom_up.quantity_times_rate.v1",
              [b.literal("quantity", ln.quantity, "count", assertion=f"{lid}.quantity", status=ln.evidence_status),
               b.literal("hours_per_unit", ln.hours_per_unit, "person_hour_per_unit", assertion=f"{lid}.rate",
                         status=ln.evidence_status)],
              ln.hours, "person_hour", note=f"{ln.coverage_key} ({ln.role}): quantity in {ln.unit} x hours per {ln.unit}")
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


def _package(b: _Builder, est: PackageEstimate) -> tuple[str, dict[str, str]]:
    """A non-SFP package's nodes: its base node id and its role node ids."""
    pid = f"package.{est.package_id}"
    if est.method == "bottom_up":
        return _bottom_up(b, pid, est)
    base_id = _analogy(b, pid, est) if est.method == "analogy" else _judgment(b, pid, est)
    return base_id, _split_roles(b, pid, base_id, est)


def build_mixed_trace(mixed: MixedEstimate, reg: Registry, classes: dict[str, ItemClassification], state: str,
                      adopted: str) -> list[CalculationNode]:
    """The calculation nodes of a mixed estimate, upstream first. ``adopted`` is as in build_trace."""
    b = _Builder(reg, f"identification.{adopted}")
    line_source: dict[str, str] = {}
    role_sources: dict[str, list[str]] = {role: [] for role in ROLES}
    sfp_lines: set[str] = set()
    for est in mixed.packages:
        if est.method == SFP_METHOD:
            prefix = f"pkg.{est.package_id}."
            trace_estimate(b, mixed.sfp, classes, state, prefix=prefix, totals=False, rate=_benchmark_rate(mixed, prefix))
            sfp_lines = set(mixed.sfp.base_by_requirement)
            line_source.update({r: f"{prefix}effort.requirement.{r}.base" for r in sfp_lines})
            for role in ROLES:
                role_sources[role].append(f"{prefix}roles.{role}")
        else:
            line_source[est.package_id], roles = _package(b, est)
            for role, node_id in roles.items():
                role_sources[role].append(node_id)

    for key in mixed.line_order:
        b.add(f"effort.line.{key}.base", "sum.v1", [b.node(key, line_source[key], "person_hour")],
              mixed.base_by_line[key], "person_hour")
    b.add("effort.base_total", "sum.v1", [b.node(k, f"effort.line.{k}.base", "person_hour") for k in mixed.line_order],
          mixed.base, "person_hour")
    for p in sorted(mixed.multipliers):
        multiplier_id = multiplier_node(b, mixed.state, p, mixed.multipliers[p])
        b.add(f"effort.total.P{p}", "effort.total.base_times_multiplier.v1",
              [b.node("base_total", "effort.base_total", "person_hour"), b.node("multiplier", multiplier_id, "ratio")],
              mixed.totals[p], "person_hour", display=mixed.displayed[p].total)
        for key in mixed.line_order:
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


def reconcile_mixed(nodes: Iterable[CalculationNode | dict[str, Any]], outputs: dict) -> list[str]:
    """Differences between a mixed trace and the run outputs; empty when they agree (rules as in reconcile)."""
    found = {n.node_id: n for n in (x if isinstance(x, CalculationNode) else CalculationNode.model_validate(x) for x in nodes)}
    problems: list[str] = []

    def value(node_id: str) -> Decimal | None:
        node = found.get(node_id)
        if node is None:
            problems.append(f"{node_id}: node missing")
            return None
        return Decimal(node.output.value)

    def check_sum(label: str, node_id: str, parts: list[Decimal], total: Decimal | None, terms: int | None = None) -> None:
        if total is None:
            return
        got = sum(parts, Decimal(0))
        if not _close(got, total, terms if terms is not None else len(parts)):
            problems.append(f"{node_id}: {label} = {got} but {node_id} = {total}")

    estimate = outputs.get("estimate", {})
    base_total = value("effort.base_total")
    lines = [Decimal(n.output.value) for nid, n in found.items() if nid.startswith("effort.line.") and nid.endswith(".base")]
    if not lines:
        problems.append("effort.line.*: no line nodes")
    check_sum("sum of effort.line.*.base", "effort.base_total", lines, base_total)
    if base_total is not None and "base_hours" in estimate and base_total != Decimal(estimate["base_hours"]):
        problems.append(f"effort.base_total: {base_total} but outputs estimate.base_hours = {estimate['base_hours']}")
    for label, shown in estimate.get("hours", {}).items():
        total_id = f"effort.total.{label}"
        total = value(total_id)
        parts = [n for nid, n in found.items() if nid.startswith("effort.line.") and nid.endswith(f".{label}")]
        check_sum(f"sum of effort.line.*.{label}", total_id, [Decimal(n.output.value) for n in parts], total)
        displays = [Decimal(n.display.value) if n.display else None for n in parts]
        if None in displays:
            problems.append(f"{total_id}: a line {label} node has no display value")
            continue
        shown_sum = sum(displays, Decimal(0))
        if shown_sum != Decimal(shown):
            problems.append(f"{total_id}: sum of line {label} display = {shown_sum} but outputs estimate.hours.{label} = {shown}")
        node = found.get(total_id)
        if node is not None and (node.display is None or Decimal(node.display.value) != Decimal(shown)):
            problems.append(f"{total_id}: display = {node.display.value if node.display else None} but outputs estimate.hours.{label} = {shown}")
    roles = [Decimal(n.output.value) for nid, n in found.items() if nid.startswith("roles.")]
    if not roles:
        problems.append("roles.*: no role nodes")
    # each role sums package role nodes, which sum item activity hours or lines: bound the rounding by all those terms
    leaves = sum(1 for nid in found if (nid.startswith("pkg.") and nid.endswith(".base")) or ".roles." in nid)
    check_sum("sum of roles.*", "effort.base_total", roles, base_total, terms=len(roles) + len(lines) + leaves)
    return problems
