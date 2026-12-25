"""The estimate (stage 11): frozen function list and classification in, hours out (6.1-6.9)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Iterable

from app.estimation.engine.activities import AI_ACTIVITIES, ACTIVITIES, activities_in_scope, activity_split, phase_ratios
from app.estimation.engine.ai import HIGH_COMPLEXITY, AiDecision, item_ai_r
from app.estimation.engine.errors import EstimationError
from app.estimation.engine.milestones import (
    PlanLine, PlanMilestoneSpec, PlanRuleSpec, ResolvedMilestone, epic_order, group_milestones, milestone_ids, resolve_plan,
    rounding_order,
)
from app.estimation.engine.pdr import MeasuredPdr, PdrSelection, select_pdr
from app.estimation.engine.rounding import DisplayedHours, hierarchical_round
from app.estimation.engine.schemas import FunctionList, ItemClassification, Requirement
from app.estimation.engine.sizing import base_function_list, item_sfp, item_weight_id, sfp
from app.estimation.engine.uncertainty import allocate, flag_class, mean_multiplier, multiplier
from app.estimation.registry import Registry

ROLES = ("project_management", "senior", "engineer_qa", "devops")


@dataclass(frozen=True)
class EstimateOptions:
    development_type: str = "new_development"
    activities_excluded: tuple[str, ...] = ()
    resources: int = 1
    priced_state: str = "rc"
    percentiles: tuple[int, ...] = (50, 70, 80)
    include_optional: tuple[str, ...] = ()       # option R-ids added on top of the base (9.2)
    strike: tuple[str, ...] = ()                  # derived R-ids struck by the client (9.2)
    milestone_groups: tuple[tuple[str, ...], ...] | None = None  # owner grouping instead of the rule
    milestone_plan: tuple[PlanMilestoneSpec | PlanRuleSpec, ...] | None = None  # WS6: owner plan with activity carve-outs
    dependencies: dict[str, set[str]] | None = None
    measured: MeasuredPdr | None = None
    legacy_ai: bool = True
    scope_multiplier: Decimal = Decimal(1)
    pdr_multiplier: Decimal = Decimal(1)
    package_hours_multipliers: dict[str, Decimal] = field(default_factory=dict)
    delivery_block_cap_hours: Decimal | None = None
    story_points: bool = False
    own_allowance: Decimal | None = None  # percent on top of the expected hours, in place of the cone's


@dataclass(frozen=True)
class Phase3ActivityAi:
    reduction: Decimal
    formula: str
    assertion: str


@dataclass(frozen=True)
class ItemEstimate:
    item_id: str
    primary_r_id: str
    sfp: Decimal
    level1: Decimal
    activity_hours: dict[str, Decimal]  # Level-1 split, before the AI adjustment
    ai_r: Decimal
    ai_reason: str
    ai_hours: Decimal
    base: Decimal                       # in-scope hours minus the AI adjustment (T_i)
    base_activity_hours: dict[str, Decimal]
    weight_id: str = ""                 # the registry id of the item's SFP weight (for the calculation trace)
    build_role: str = ""
    phase3_ai: dict[str, Phase3ActivityAi] = field(default_factory=dict)


@dataclass(frozen=True)
class Estimate:
    size: Decimal
    pdr: PdrSelection
    level1: Decimal
    in_scope: Decimal
    ai_hours: Decimal
    base: Decimal
    items: list[ItemEstimate]
    base_by_requirement: dict[str, Decimal]
    cv_by_requirement: dict[str, Decimal]
    state: str
    multipliers: dict[int, Decimal]
    mean_multiplier: Decimal
    totals: dict[int, Decimal]
    mean_hours: Decimal
    requirement_hours: dict[int, dict[str, Decimal]]
    item_hours: dict[int, dict[str, Decimal]]  # T_i + the item's share of its requirement's allowance (6.7.4)
    milestone_groups: list[list[str]]
    milestone_ids: list[str]
    displayed: dict[int, DisplayedHours]
    role_hours: dict[str, Decimal]
    activities: tuple[str, ...]
    flags: tuple[str, ...] = field(default_factory=tuple)
    plan: tuple[ResolvedMilestone, ...] | None = None        # WS6: the resolved owner milestone plan
    plan_displayed: dict[int, DisplayedHours] | None = None  # its hours, rounded milestone -> line
    development_type: str = "new_development"                # read by the calculation trace (activity ratio ids)
    cv_class_by_requirement: dict[str, str] = field(default_factory=dict)  # K-FLAGMAP class behind each CV
    rounding_quantum: Decimal = Decimal("0.1")

    def displayed_milestone_requirements(self, percentile: int) -> list[tuple[str, list[tuple[str, Decimal]]]]:
        """(milestone id, [(R-id or plan line key, displayed hours)]) in the order pricing reads them."""
        if self.plan is not None:
            require_percentile(percentile, self.plan_displayed)
            shown = self.plan_displayed[percentile]
            return [(m.milestone_id, [(line.key, shown.requirements[line.key]) for line in rounding_order(m.lines)]) for m in self.plan]
        require_percentile(percentile, self.displayed)
        shown = self.displayed[percentile]
        return [
            (mid, [(r, shown.requirements[r]) for r in group])
            for mid, group in zip(self.milestone_ids, self.milestone_groups)
        ]


def require_percentile(percentile: int, computed: Iterable[int]) -> None:
    """A percentile outside EstimateOptions.percentiles has no hours: refuse it by name."""
    computed = sorted(computed)
    if percentile not in computed:
        raise EstimationError(f"P{percentile} was not computed; the estimate has " + ", ".join(f"P{p}" for p in computed))


def _live(by_id: dict[str, Requirement], r_id: str, action: str) -> Requirement:
    """The requirement an option or strike names. An unknown or withdrawn R-id is refused:
    it carries no base-scope items, so it would price as a silent 0.0 h delta (9.2)."""
    requirement = by_id.get(r_id)
    if requirement is None:
        raise EstimationError(f"cannot {action} {r_id}: no such requirement")
    if requirement.withdrawn:
        raise EstimationError(f"cannot {action} {r_id}: the requirement is withdrawn")
    return requirement


def _scope(requirements: list[Requirement], options: EstimateOptions) -> list[Requirement]:
    by_id = {r.r_id: r for r in requirements}
    for r_id in options.strike:
        if _live(by_id, r_id, "strike").provenance != "derived":
            raise EstimationError(f"only derived requirements can be struck: {r_id}")
    for r_id in options.include_optional:
        if _live(by_id, r_id, "add the option").provenance != "optional":
            raise EstimationError(f"{r_id} is not an optional requirement")
    scoped = []
    for r in requirements:
        if r.r_id in options.strike:
            continue
        if r.r_id in options.include_optional:
            r = r.model_copy(update={"provenance": "client_stated"})
        scoped.append(r)
    return scoped


def item_build_role(cls: ItemClassification) -> str:
    if cls.build_role == "cloud_infra_cicd":
        return "devops"
    if cls.complexity in HIGH_COMPLEXITY:
        return "senior"
    return "engineer_qa"


def role_hours(items: list[ItemEstimate], classes: dict[str, ItemClassification] | None = None) -> dict[str, Decimal]:
    """K-ROLE-MAP over base (P50) activity hours: Plan -> PM; Specify, Design -> senior;
    Build -> engineer, senior when CPLX High or above, DevOps when cloud/infra/CI-CD;
    Test -> engineer/QA; Implement -> DevOps."""
    out = {role: Decimal(0) for role in ROLES}
    for item in items:
        h = item.base_activity_hours
        build_role = item_build_role(classes[item.item_id]) if classes is not None else item.build_role
        if build_role not in ROLES:
            raise ValueError(f"item {item.item_id} has no frozen build role")
        out["project_management"] += h["plan"]
        out["senior"] += h["specify"] + h["design"]
        out[build_role] += h["build"]
        out["engineer_qa"] += h["test"]
        out["devops"] += h["implement"]
    return out


def positive_multiplier(value: Decimal, label: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise EstimationError(f"{label} must be finite and greater than zero", status="needs_review")
    return value


def scale_pdr(selection: PdrSelection, factor: Decimal) -> PdrSelection:
    factor = positive_multiplier(factor, "PDR multiplier")
    if factor == 1:
        return selection
    return replace(
        selection,
        p25=None if selection.p25 is None else selection.p25 * factor,
        p50=None if selection.p50 is None else selection.p50 * factor,
        p75=None if selection.p75 is None else selection.p75 * factor,
        reference_hours=None if selection.reference_hours is None else selection.reference_hours * factor,
        selection_log=(*selection.selection_log, f"scenario-only PDR multiplier: {factor}"),
    )


def plan_line_hours(items: list[ItemEstimate], hours: dict[str, Decimal], line: PlanLine) -> Decimal:
    """A plan line's hours at one percentile: each item of the line's requirement contributes its percentile hours
    in proportion to the line's share of its base activity hours (v1's carve-out method, WS6 spec A1)."""
    total = Decimal(0)
    for item in items:
        if item.primary_r_id != line.r_id or item.base <= 0:
            continue
        share = sum((item.base_activity_hours[a] for a in line.activities), Decimal(0))
        total += hours[item.item_id] * share / item.base
    return total


def build_estimate(
    requirements: list[Requirement],
    function_list: FunctionList,
    classifications: list[ItemClassification],
    reg: Registry,
    options: EstimateOptions = EstimateOptions(),
    pdr_override: PdrSelection | None = None,
) -> Estimate:
    """Deterministic hours from frozen inputs. Raises EstimationError (with the run status)
    when the size is outside every table (owner judgment or needs_review)."""
    scoped = _scope(requirements, options)
    base_list = base_function_list(function_list, scoped)
    scope_multiplier = positive_multiplier(options.scope_multiplier, "scope multiplier")
    size = sfp(base_list, reg) * scope_multiplier
    selection = pdr_override or select_pdr(size, options.development_type, options.resources, reg, options.measured)
    selection = scale_pdr(selection, options.pdr_multiplier)
    if selection.status != "table":
        raise EstimationError(selection.reason, status=selection.status)
    in_scope_acts = activities_in_scope(options.activities_excluded)
    ratios = phase_ratios(options.development_type, reg)
    classes = {c.item_id: c for c in classifications}
    items: list[ItemEstimate] = []
    for item in base_list.items():
        cls = classes.get(item.item_id)
        if cls is None:
            raise EstimationError(f"item {item.item_id} has no frozen classification", status="needs_review")
        size_i = item_sfp(item, reg) * scope_multiplier
        level1 = size_i * selection.p50
        split = activity_split(level1, ratios)
        decision = item_ai_r(cls, selection.ai_applicable, reg) if options.legacy_ai else AiDecision(Decimal(0), "phase3")
        base_acts = {a: (split[a] if a in in_scope_acts else Decimal(0)) for a in ACTIVITIES}
        ai_hours = Decimal(0)
        for a in AI_ACTIVITIES:
            cut = base_acts[a] * decision.r
            ai_hours += cut
            base_acts[a] -= cut
        base_i = sum(base_acts.values(), Decimal(0))
        items.append(ItemEstimate(item.item_id, item.primary_r_id, size_i, level1, split, decision.r, decision.reason, ai_hours, base_i, base_acts,
                                  item_weight_id(item), item_build_role(cls)))
    r_order = [r.r_id for r in scoped if any(i.primary_r_id == r.r_id for i in items)]
    base_by_r = {r: sum((i.base for i in items if i.primary_r_id == r), Decimal(0)) for r in r_order}
    req_by_id = {r.r_id: r for r in scoped}
    cv_class_by_r = {r: flag_class(req_by_id[r].flags.count()) for r in r_order}
    cv_by_r = {r: reg[f"cv.{cv_class_by_r[r]}"] for r in r_order}
    base_total = sum(base_by_r.values(), Decimal(0))
    level1_total = sum((i.level1 for i in items), Decimal(0))
    ai_total = sum((i.ai_hours for i in items), Decimal(0))
    mults = {p: multiplier(options.priced_state, p, reg) for p in options.percentiles}
    totals = {p: base_total * m for p, m in mults.items()}
    requirement_hours = {}
    for p in options.percentiles:
        shares = allocate(base_by_r, cv_by_r, totals[p] - base_total) if p != 50 else {r: Decimal(0) for r in r_order}
        requirement_hours[p] = {r: base_by_r[r] + shares[r] for r in r_order}
    item_hours = {
        p: {
            i.item_id: i.base + (requirement_hours[p][i.primary_r_id] - base_by_r[i.primary_r_id]) * i.base / base_by_r[i.primary_r_id]
            for i in items
        }
        for p in options.percentiles
    }
    if options.milestone_plan is not None and options.milestone_groups is not None:
        raise EstimationError("use either milestone_groups or milestone_plan, not both", status="needs_review")
    cap = options.delivery_block_cap_hours
    milestone_cap = cap or reg["milestone.cut_hours"]
    if options.milestone_groups is not None:
        groups = [list(g) for g in options.milestone_groups]
        if not all(groups):
            raise EstimationError("owner milestone grouping has an empty milestone (it would be a 0.0 h, $0 milestone)", status="needs_review")
        if sorted(r for g in groups for r in g) != sorted(r_order):
            raise EstimationError("owner milestone grouping must cover every priced R-id exactly once", status="needs_review")
    else:
        groups = group_milestones(epic_order(r_order, options.dependencies), base_by_r, milestone_cap)
    ids = milestone_ids(groups)
    if cap is not None:
        oversized = [r for r in r_order if base_by_r[r] > cap]
        if oversized:
            raise EstimationError(
                f"requirements exceed the {cap}-hour delivery-block cap; decompose them explicitly: "
                + ", ".join(oversized),
                status="needs_review",
            )
        for milestone_id, group in zip(ids, groups, strict=True):
            hours = sum((base_by_r[r] for r in group), Decimal(0))
            if hours > cap:
                raise EstimationError(
                    f"{milestone_id} has {hours} hours, exceeding the {cap}-hour delivery-block cap; "
                    "decompose it explicitly",
                    status="needs_review",
                )
    quantum = reg["rounding.hours_quantum"]
    # Inside a milestone, requirements are rounded in R-id order: ties go to the lower R-id (6.9).
    displayed = {
        p: hierarchical_round([(mid, [(r, requirement_hours[p][r]) for r in sorted(g)]) for mid, g in zip(ids, groups)], quantum)
        for p in options.percentiles
    }
    plan, plan_displayed = None, None
    if options.milestone_plan is not None:
        p50_activities = {r: {a: Decimal(0) for a in ACTIVITIES} for r in r_order}
        for item in items:
            for a in ACTIVITIES:
                p50_activities[item.primary_r_id][a] += item.base_activity_hours[a]
        plan = tuple(resolve_plan(options.milestone_plan, {r.r_id: r.withdrawn for r in requirements}, r_order, in_scope_acts,
                                  p50_activities, options.dependencies, milestone_cap))
        if cap is not None:
            for milestone in plan:
                hours = sum(
                    (plan_line_hours(items, item_hours[50], line) for line in milestone.lines),
                    Decimal(0),
                )
                if hours > cap:
                    raise EstimationError(
                        f"{milestone.milestone_id} has {hours} hours, exceeding the {cap}-hour delivery-block cap; "
                        "decompose it explicitly",
                        status="needs_review",
                    )
        plan_displayed = {}
        for p in options.percentiles:
            shown = hierarchical_round(
                [(m.milestone_id, [(line.key, plan_line_hours(items, item_hours[p], line)) for line in rounding_order(m.lines)])
                 for m in plan],
                quantum,
            )
            if shown.total != displayed[p].total:
                raise EstimationError("the milestone plan's hours do not reconcile with the estimate total", status="needs_review")
            plan_displayed[p] = shown
    mean_m = mean_multiplier(options.priced_state, reg)
    return Estimate(
        size=size,
        pdr=selection,
        level1=level1_total,
        in_scope=level1_total * sum(ratios[a] for a in in_scope_acts) / sum(ratios.values()),
        ai_hours=ai_total,
        base=base_total,
        items=items,
        base_by_requirement=base_by_r,
        cv_by_requirement=cv_by_r,
        state=options.priced_state,
        multipliers=mults,
        mean_multiplier=mean_m,
        totals=totals,
        mean_hours=base_total * mean_m,
        requirement_hours=requirement_hours,
        item_hours=item_hours,
        milestone_groups=groups,
        milestone_ids=ids,
        displayed=displayed,
        role_hours=role_hours(items, classes),
        activities=in_scope_acts,
        flags=selection.flags,
        plan=plan,
        plan_displayed=plan_displayed,
        development_type=options.development_type,
        cv_class_by_requirement=cv_class_by_r,
        rounding_quantum=quantum,
    )
