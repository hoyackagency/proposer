"""Calculation trace (BOE-05): one node per arithmetic step of the estimate (spec 8.1), with evidence status (8.2).

The trace records the engine's own values; it never recomputes them. Each node names its formula, its typed inputs
(the constant, upstream node or assertion each came from), its full-precision output and, where the client sees a
rounded number, that displayed value. A node's evidence status is the weakest of its inputs' statuses
(measured > published > inferred > judgment), so a derived number never looks better supported than what it rests on.

Pure: no I/O, no database, no network, no LLM.
"""

from __future__ import annotations

from decimal import Decimal, getcontext
from typing import Any, Callable, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.estimation.engine.activities import ACTIVITIES, AI_ACTIVITIES, ratio_constant_ids
from app.estimation.engine.ai import HIGH_COMPLEXITY
from app.estimation.engine.estimate import ROLES, Estimate
from app.estimation.engine.schemas import ItemClassification
from app.estimation.engine.uncertainty import _state as state_key
from app.estimation.registry import Registry

Unit = Literal["sfp", "person_hour", "person_hour_per_sfp", "ratio", "fraction", "year", "policy",
               "ufp", "person_hour_per_ufp", "count", "person_hour_per_unit", "money", "money_per_unit"]
EvidenceStatus = Literal["measured", "published", "inferred", "judgment"]

EVIDENCE_ORDER: tuple[str, ...] = ("measured", "published", "inferred", "judgment")  # strongest first
PROVENANCE_EVIDENCE = {"STANDARD": "published", "RESEARCH": "published", "MEASURED": "measured",
                       "DERIVED": "inferred", "POLICY": "judgment"}
CONE_NOTE = "Hoyack model policy mapping of cone bounds to percentiles; not a calibrated forecast"
# The cone-to-percentile mapping is Hoyack policy (spec 6.4), not a registry constant: a synthetic input rated judgment
# keeps every multiplier and total P<p> honest without changing constants_sha256 (which would orphan legacy replays).
PERCENTILE_MAPPING = "split_lognormal_cone.v1"
PERCENTILE_MAPPING_ASSERTION = "policy.cone_percentile_mapping"
# AI reasons that come from the item's classification (the agent's identification), not from the PDR vintage guard.
CLASSIFICATION_REASONS = frozenset({"no_majority", "ai_component", "override", "complexity_high", "class_ineligible"})
P50_NOTE = "P50 carries no allowance"
ALLOCATION_NOTE = "base + (total - base_total) x cv x base / sum(cv x base); display by hierarchical largest remainder"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class NodeValue(_Frozen):
    value: str
    unit: Unit


class NodeInput(_Frozen):
    name: str
    value: str
    unit: Unit
    from_node: str | None = None
    constant_id: str | None = None
    assertion_id: str | None = None
    evidence_status: EvidenceStatus | None = Field(default=None, exclude_if=lambda value: value is None)


class CalculationNode(_Frozen):
    node_id: str
    formula_id: str
    inputs: list[NodeInput]
    output: NodeValue
    display: NodeValue | None = None
    evidence_status: EvidenceStatus
    use_status: Literal["committed", "scenario_only"] = "committed"
    calibration_status: Literal["not_validated"] = "not_validated"
    note: str | None = None


def weakest(statuses: Iterable[str | None]) -> str | None:
    """The weakest evidence status present, or None when no input carries one."""
    rated = [s for s in statuses if s is not None]
    return max(rated, key=EVIDENCE_ORDER.index) if rated else None


def _s(value: Decimal) -> str:
    """Full precision, no quantize; a zero is written "0" rather than "0E-26"."""
    return "0" if value == 0 else str(value)


class _Builder:
    def __init__(self, reg: Registry, identification: str, *, record_input_evidence: bool = False,
                 scenario_only: bool = False) -> None:
        self.reg = reg
        self.identification = identification
        self.record_input_evidence = record_input_evidence
        self.scenario_only = scenario_only
        self.nodes: list[CalculationNode] = []
        self.status: dict[str, str] = {}
        self.use: dict[str, str] = {}
        self.output: dict[str, str] = {}

    # inputs: (NodeInput, evidence status or None for a neutral literal)
    def const(self, name: str, constant_id: str, unit: str, *, identified: bool = False) -> tuple[NodeInput, str | None]:
        status = PROVENANCE_EVIDENCE[self.reg.constant(constant_id).provenance_class]
        assertion = self.identification if identified else None
        return (NodeInput(name=name, value=_s(self.reg[constant_id]), unit=unit, constant_id=constant_id, assertion_id=assertion),
                weakest([status, "inferred" if identified else None]))

    def node(self, name: str, node_id: str, unit: str, *, identified: bool = False) -> tuple[NodeInput, str | None]:
        assertion = self.identification if identified else None
        return (NodeInput(name=name, value=self.output[node_id], unit=unit, from_node=node_id, assertion_id=assertion),
                weakest([self.status[node_id], "inferred" if identified else None]))

    def literal(self, name: str, value: Decimal, unit: str, *, assertion: str | None = None,
                status: str | None = None) -> tuple[NodeInput, str | None]:
        return NodeInput(name=name, value=_s(value), unit=unit, assertion_id=assertion), status

    def add(self, node_id: str, formula_id: str, inputs: list[tuple[NodeInput, str | None]], value: Decimal, unit: str,
            *, display: Decimal | None = None, note: str | None = None,
            use_status: Literal["committed", "scenario_only"] = "committed") -> None:
        status = weakest(s for _, s in inputs) or "judgment"  # a number resting on nothing rated is a judgment
        inherited = any(self.use.get(i.from_node) == "scenario_only" for i, _ in inputs if i.from_node is not None)
        use = "scenario_only" if self.scenario_only or inherited or use_status == "scenario_only" else "committed"
        stored_inputs = [i.model_copy(update={"evidence_status": s})
                         if self.record_input_evidence and s is not None else i for i, s in inputs]
        node = CalculationNode(
            node_id=node_id, formula_id=formula_id, inputs=stored_inputs, output=NodeValue(value=_s(value), unit=unit),
            display=None if display is None else NodeValue(value=_s(display), unit=unit), evidence_status=status, note=note,
            use_status=use,
        )
        self.nodes.append(node)
        self.status[node_id] = status
        self.use[node_id] = use
        self.output[node_id] = node.output.value


def _pdr_node(b: _Builder, estimate: Estimate, node_id: str = "pdr.selected") -> str:
    """Inputs are the selected row's constants (spec: the selection's constant_ids); the size that picked the row is in
    size.total and the rule that matched is in the note."""
    selection = estimate.pdr
    inputs = []
    if selection.source == "hoyack_measured":
        for q in ("p25", "p50", "p75"):
            inputs.append(b.literal(q, getattr(selection, q), "person_hour_per_sfp", assertion="pdr.hoyack_measured", status="measured"))
    elif selection.constant_ids:
        inputs += [b.const(cid.rsplit(".", 1)[1], cid, "person_hour_per_sfp") for cid in selection.constant_ids]
    else:  # an override with no table row behind it
        inputs.append(b.literal("p50", selection.p50, "person_hour_per_sfp", assertion=f"pdr.{selection.source or 'override'}",
                                status="judgment"))
    note = "; ".join(selection.selection_log) or None
    b.add(node_id, "pdr.select.v1", inputs, selection.p50, "person_hour_per_sfp", note=note)
    return node_id


def _z_input(b: _Builder, percentile: int):
    if percentile == 50:
        return b.literal("z", Decimal(0), "ratio")
    if percentile in (70, 80, 90):
        return b.const("z", f"z.p{percentile}", "ratio")
    mirrored = 100 - percentile
    if mirrored in (70, 80, 90):
        inp, status = b.const("z", f"z.p{mirrored}", "ratio")
        return inp.model_copy(update={"name": "z (negated)", "value": _s(-b.reg[f"z.p{mirrored}"])}), status
    raise ValueError(f"no z value for P{percentile}")


def multiplier_node(b: _Builder, state: str, percentile: int, value: Decimal) -> str:
    """``uncertainty.multiplier.P<p>``: the cone of the priced maturity state, mapped to a percentile by policy."""
    key = state_key(state)
    inputs = [b.const("cone_high", f"cone.{key}.high", "ratio"), b.const("cone_low", f"cone.{key}.low", "ratio"),
              b.const("z90", "z.p90", "ratio"), _z_input(b, percentile),
              (NodeInput(name="percentile_mapping", value=PERCENTILE_MAPPING, unit="policy",
                         assertion_id=PERCENTILE_MAPPING_ASSERTION), "judgment")]
    note = CONE_NOTE + (". P50: z = 0 (the median), so the multiplier is 1" if percentile == 50 else "")
    node_id = f"uncertainty.multiplier.P{percentile}"
    b.add(node_id, "split_lognormal_cone.v1", inputs, value, "ratio", note=note)
    return node_id


def own_multiplier_node(b: _Builder, percentile: int, percent: Decimal, value: Decimal) -> str:
    """The same node where the firm's own method gives the allowance: 1 + its percent / 100."""
    node_id = f"uncertainty.multiplier.P{percentile}"
    b.add(node_id, "own_allowance.v1", [b.literal("allowance", percent / 100, "fraction", assertion="method.own_allowance", status="judgment")],
          value, "ratio", note="1 + the allowance of the firm's own method")
    return node_id


def build_trace(
    estimate: Estimate,
    reg: Registry,
    classifications: dict[str, ItemClassification],
    maturity_state: str,
    *,
    adopted: str = "majority",
    prefix: str = "",
    totals: bool = True,
) -> list[CalculationNode]:
    """The calculation nodes of one estimate, upstream first.

    ``adopted`` (keyword-only) labels the identification the function list and classifications came from:
    ``"majority"`` or ``"run-N"`` (the run outputs' ``gate.adopted`` with the space hyphenated). Inputs that came
    from that identification (item sizes, the classification behind AI reasons and role routing) carry
    ``assertion_id = "identification.<adopted>"`` and are rated ``inferred``.

    ``prefix`` is put in front of every node id (a package sub-trace, ``pkg.<WP>.``); ``totals=False`` leaves out
    the base total, the multipliers, the totals and the per-requirement percentiles (the caller traces them for the
    whole run). The defaults give the legacy trace."""
    b = _Builder(reg, f"identification.{adopted}")
    trace_estimate(b, estimate, classifications, maturity_state, prefix=prefix, totals=totals)
    return b.nodes


def _totals(b: _Builder, estimate: Estimate) -> None:
    """The base total, the uncertainty multipliers, the totals and the allocation to requirements (legacy runs)."""
    b.add("effort.base_total", "sum.v1",
          [b.node(r_id, f"effort.requirement.{r_id}.base", "person_hour") for r_id in estimate.base_by_requirement],
          estimate.base, "person_hour")
    for p in sorted(estimate.multipliers):
        multiplier_id = multiplier_node(b, estimate.state, p, estimate.multipliers[p])
        b.add(f"effort.total.P{p}", "effort.total.base_times_multiplier.v1",
              [b.node("base_total", "effort.base_total", "person_hour"), b.node("multiplier", multiplier_id, "ratio")],
              estimate.totals[p], "person_hour", display=estimate.displayed[p].total)
        for r_id in estimate.base_by_requirement:
            cv_class = estimate.cv_class_by_requirement[r_id]
            b.add(f"effort.requirement.{r_id}.P{p}", "allocation.cv_weighted.v1",
                  [b.node("requirement_base", f"effort.requirement.{r_id}.base", "person_hour"),
                   b.node("total", f"effort.total.P{p}", "person_hour"),
                   b.node("base_total", "effort.base_total", "person_hour"),
                   b.const("cv", f"cv.{cv_class}", "ratio")],
                  estimate.requirement_hours[p][r_id], "person_hour", display=estimate.displayed[p].requirements[r_id],
                  note=P50_NOTE if p == 50 else ALLOCATION_NOTE)


def trace_estimate(
    b: _Builder,
    estimate: Estimate,
    classifications: dict[str, ItemClassification],
    maturity_state: str,
    *,
    prefix: str = "",
    totals: bool = True,
    rate: Callable[[_Builder, Estimate], str] | None = None,
    phase3_ai: dict[tuple[str, str], dict] | None = None,
) -> None:
    """Add one estimate's nodes to ``b`` (see build_trace). ``rate`` adds the node the Level 1 effort reads its hours
    per SFP from and returns its id; by default the PDR selection, ``<prefix>pdr.selected``. A mixed run passes the
    normalized benchmark rate (``benchmark.rate_per_sfp``) instead. Phase 3 details replace only targeted AI leaves."""
    if state_key(maturity_state) != state_key(estimate.state):
        raise ValueError(f"maturity state {maturity_state!r} is not the estimate's {estimate.state!r}")
    reg = b.reg
    ratio_ids = ratio_constant_ids(estimate.development_type)
    P = prefix

    # size and PDR
    for item in estimate.items:
        if not item.weight_id:
            raise ValueError(f"item {item.item_id} has no SFP weight id")
        b.add(f"{P}size.item.{item.item_id}", "sfp.item_weight.v1", [b.const("weight", item.weight_id, "sfp", identified=True)],
              item.sfp, "sfp")
    b.add(f"{P}size.total", "sfp.sum.v1", [b.node(i.item_id, f"{P}size.item.{i.item_id}", "sfp") for i in estimate.items], estimate.size, "sfp")
    rate_id = rate(b, estimate) if rate is not None else _pdr_node(b, estimate, f"{P}pdr.selected")

    # per item: Level 1, activity split, AI reduction, item base
    ratio_sum = sum((reg[cid] for cid in ratio_ids.values()), Decimal(0))
    ratio_sum_status = weakest(PROVENANCE_EVIDENCE[reg.constant(cid).provenance_class] for cid in ratio_ids.values())
    for item in estimate.items:
        item_prefix = f"{P}effort.item.{item.item_id}"
        b.add(f"{item_prefix}.level1", "effort.level1.size_times_pdr.v1",
              [b.node("size", f"{P}size.item.{item.item_id}", "sfp"), b.node("pdr_p50", rate_id, "person_hour_per_sfp")],
              item.level1, "person_hour")
        for a in ACTIVITIES:
            inputs = [b.node("level1", f"{item_prefix}.level1", "person_hour"), b.const("ratio", ratio_ids[a], "ratio"),
                      b.literal("ratio_sum", ratio_sum, "ratio", status=ratio_sum_status)]
            if a in estimate.activities:
                b.add(f"{item_prefix}.{a}", "activity_split.ratio.v1", inputs, item.activity_hours[a], "person_hour")
            else:
                b.add(f"{item_prefix}.{a}", "activity_split.ratio.v1", inputs, Decimal(0), "person_hour", note="excluded")
        for a in AI_ACTIVITIES:
            baseline = item.activity_hours[a] if a in estimate.activities else Decimal(0)
            if a in item.phase3_ai:
                detail = (phase3_ai or {})[(item.item_id, a)]
                metadata = item.phase3_ai[a]
                adjusted_id = f"{P}ai.item.{item.item_id}.{a}.adjusted"
                b.add(adjusted_id, metadata.formula,
                      [b.node("eligible_hours", f"{item_prefix}.{a}", "person_hour"),
                       b.literal(detail["parameter_type"], Decimal(detail["effect"]), "ratio",
                                 assertion=metadata.assertion, status=detail["evidence_status"])],
                      item.base_activity_hours[a], "person_hour", use_status=detail["use_status"],
                      note=f"{detail['assumption_id']} {detail['assumption_version']}; {detail['original_metric']}")
                b.add(f"{P}ai.item.{item.item_id}.{a}", "ai.reduction.baseline_minus_adjusted.v1",
                      [b.node("baseline_hours", f"{item_prefix}.{a}", "person_hour"),
                       b.node("adjusted_hours", adjusted_id, "person_hour")],
                      metadata.reduction, "person_hour")
                continue
            if item.ai_reason == "eligible":
                r_input = b.const("r", "ai.r.anchor", "fraction", identified=True)
            elif item.ai_reason == "vintage_guard":  # the PDR row is AI-inclusive (or too recent): r = 0 rests on it
                r_input = b.literal("r", Decimal(0), "fraction", status=b.status[rate_id])
                cutoff = b.const("vintage_cutoff_year", "ai.vintage_cutoff_year", "year")  # the POLICY behind r = 0
            else:
                r_input = b.literal("r", Decimal(0), "fraction",
                                    assertion=b.identification if item.ai_reason in CLASSIFICATION_REASONS else None,
                                    status="inferred" if item.ai_reason in CLASSIFICATION_REASONS else None)
            ai_inputs = [b.node("baseline_hours", f"{item_prefix}.{a}", "person_hour"), r_input]
            if item.ai_reason == "vintage_guard":
                ai_inputs.append(cutoff)
            b.add(f"{P}ai.item.{item.item_id}.{a}", "ai.reduce_by_r.v1", ai_inputs,
                  baseline * item.ai_r, "person_hour", note=None if item.ai_reason == "eligible" else item.ai_reason)
        base_inputs = []
        for a in ACTIVITIES:
            base_inputs.append(b.node(a, f"{item_prefix}.{a}", "person_hour"))
            if a in AI_ACTIVITIES:
                base_inputs.append(b.node(f"{a}.ai_reduction", f"{P}ai.item.{item.item_id}.{a}", "person_hour"))
        b.add(f"{item_prefix}.base", "effort.item_base.sum_minus_ai.v1", base_inputs, item.base, "person_hour",
              note="sum of the activity hours less each AI reduction")

    # requirement bases and the base total
    for r_id, base in estimate.base_by_requirement.items():
        b.add(f"{P}effort.requirement.{r_id}.base", "sum.v1",
              [b.node(i.item_id, f"{P}effort.item.{i.item_id}.base", "person_hour") for i in estimate.items if i.primary_r_id == r_id],
              base, "person_hour")
    if totals:
        _totals(b, estimate)

    # roles (K-ROLE-MAP over adjusted P50 activity hours)
    role_inputs: dict[str, list] = {role: [] for role in ROLES}

    def adjusted(role: str, item_id: str, activity: str, identified: bool = False) -> None:
        role_inputs[role].append(b.node(f"{item_id}.{activity}", f"{P}effort.item.{item_id}.{activity}", "person_hour", identified=identified))
        if activity in AI_ACTIVITIES:
            role_inputs[role].append(b.node(f"{item_id}.{activity}.ai_reduction", f"{P}ai.item.{item_id}.{activity}", "person_hour",
                                            identified=identified))

    for item in estimate.items:
        cls = classifications[item.item_id]
        adjusted("project_management", item.item_id, "plan")
        adjusted("senior", item.item_id, "specify")
        adjusted("senior", item.item_id, "design")
        if cls.build_role == "cloud_infra_cicd":
            build_role = "devops"
        elif cls.complexity in HIGH_COMPLEXITY:
            build_role = "senior"
        else:
            build_role = "engineer_qa"
        adjusted(build_role, item.item_id, "build", identified=True)  # routed by the item's classification
        adjusted("engineer_qa", item.item_id, "test")
        adjusted("devops", item.item_id, "implement")
    for role in ROLES:
        b.add(f"{P}roles.{role}", "roles.k_role_map.v1", role_inputs[role], estimate.role_hours[role], "person_hour",
              note="K-ROLE-MAP: plan -> PM; specify, design -> senior; build -> engineer (senior at CPLX High+, DevOps for "
                   "cloud/infra/CI-CD); test -> engineer/QA; implement -> DevOps; AI reductions subtracted")


# --- reconciliation ---------------------------------------------------------------------------------------------

def _close(a: Decimal, b: Decimal, terms: int) -> bool:
    """Equal within the rounding of a ``terms``-term sum at the context precision (one unit in the last place each)."""
    nonzero = [x for x in (a, b) if x]
    magnitude = max(x.adjusted() for x in nonzero) if nonzero else 0
    return abs(a - b) <= Decimal(max(terms, 1)).scaleb(magnitude - getcontext().prec + 1)


def reconcile(nodes: Iterable[CalculationNode | dict[str, Any]], outputs: dict) -> list[str]:
    """Differences between the trace and the run outputs; empty when they agree.

    Full-precision sums are compared within the summation's own rounding (n ulps at the Decimal context precision):
    the engine sums the same Decimals in requirement order, so an exact match is not guaranteed in the last digit.
    Displayed (rounded) values must match exactly."""
    if (outputs.get("estimate") or {}).get("method") == "mixed":
        from app.estimation.methods.trace_mixed import reconcile_mixed  # the mixed module builds on this one

        return reconcile_mixed(
            nodes, outputs, exact=outputs.get("client", {}).get("bidding_methodology") == "story_points"
        )
    found = trace_nodes(nodes)
    return reconcile_core(found, outputs, base_prefix="effort.item.", alloc_prefix="effort.requirement.",
                          noun="requirement", role_terms=lambda roles, base_parts: roles + base_parts)


def trace_nodes(nodes: Iterable[CalculationNode | dict[str, Any]]) -> dict[str, CalculationNode]:
    """Stored or built nodes by id, validated against the node contract."""
    return {n.node_id: n for n in (x if isinstance(x, CalculationNode) else CalculationNode.model_validate(x) for x in nodes)}


def reconcile_core(found: dict[str, CalculationNode], outputs: dict, *, base_prefix: str, alloc_prefix: str, noun: str,
                   role_terms: Callable[[int, int], int], empty_base: str | None = None) -> list[str]:
    """The checks shared by legacy and mixed runs: the base total is the sum of the ``<base_prefix>*.base`` nodes and
    equals ``outputs.estimate.base_hours``; per percentile the ``<alloc_prefix>*.P<p>`` nodes sum to ``effort.total.P<p>``
    and their displays to ``outputs.estimate.hours``; the ``roles.*`` nodes sum to the base total within
    ``role_terms(roles, base parts)`` ulps. ``empty_base`` is reported when no base part exists."""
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
    parts = [Decimal(n.output.value) for nid, n in found.items() if nid.startswith(base_prefix) and nid.endswith(".base")]
    if not parts and empty_base is not None:
        problems.append(empty_base)
    check_sum(f"sum of {base_prefix}*.base", "effort.base_total", parts, base_total)
    if base_total is not None and "base_hours" in estimate and base_total != Decimal(estimate["base_hours"]):
        problems.append(f"effort.base_total: {base_total} but outputs estimate.base_hours = {estimate['base_hours']}")
    for label, shown in estimate.get("hours", {}).items():
        total_id = f"effort.total.{label}"
        total = value(total_id)
        allocated = [n for nid, n in found.items() if nid.startswith(alloc_prefix) and nid.endswith(f".{label}")]
        check_sum(f"sum of {alloc_prefix}*.{label}", total_id, [Decimal(n.output.value) for n in allocated], total)
        displays = [Decimal(n.display.value) if n.display else None for n in allocated]
        if None in displays:
            problems.append(f"{total_id}: a {noun} {label} node has no display value")
            continue
        shown_sum = sum(displays, Decimal(0))
        if shown_sum != Decimal(shown):
            problems.append(f"{total_id}: sum of {noun} {label} display = {shown_sum} but outputs estimate.hours.{label} = {shown}")
        node = found.get(total_id)
        if node is not None and (node.display is None or Decimal(node.display.value) != Decimal(shown)):
            problems.append(f"{total_id}: display = {node.display.value if node.display else None} but outputs estimate.hours.{label} = {shown}")
    roles = [Decimal(n.output.value) for nid, n in found.items() if nid.startswith("roles.")]
    if not roles:
        problems.append("roles.*: no role nodes")
    # each role is itself a sum over every item, so its rounding is bounded by items + roles terms, not roles alone
    check_sum("sum of roles.*", "effort.base_total", roles, base_total, terms=role_terms(len(roles), len(parts)))
    return problems
