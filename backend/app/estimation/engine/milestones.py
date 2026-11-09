"""Epic order and milestone grouping (planning-suite spec 9.1, K-MILESTONE), and owner milestone plans (WS6 spec A1)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.estimation.compute.budget import exact_sum
from app.estimation.engine.activities import ACTIVITIES
from app.estimation.engine.errors import EstimationError


def epic_order(r_ids: list[str], dependencies: dict[str, set[str]] | None = None) -> list[str]:
    """Topological order of the epic dependency graph, ties by R-id; R-id order when there is none."""
    remaining = {r: set((dependencies or {}).get(r, set())) & set(r_ids) for r in r_ids}
    order: list[str] = []
    while remaining:
        ready = sorted(r for r, deps in remaining.items() if not deps)
        if not ready:
            raise EstimationError("dependency cycle between epics", status="needs_review")
        nxt = ready[0]
        order.append(nxt)
        del remaining[nxt]
        for deps in remaining.values():
            deps.discard(nxt)
    return order


def group_milestones(
    order: list[str], p50_by_requirement: dict[str, Decimal], cut_hours: Decimal, *, exact: bool = False
) -> list[list[str]]:
    """Walk the order accumulating P50 hours; cut before an epic that would push the running
    total past ``cut_hours``. An epic larger than the cut is its own milestone."""
    groups: list[list[str]] = []
    current: list[str] = []
    running = Decimal(0)
    for r_id in order:
        hours = p50_by_requirement[r_id]
        candidate = exact_sum((running, hours)) if exact else running + hours
        if current and candidate > cut_hours:
            groups.append(current)
            current, running = [], Decimal(0)
            candidate = hours
        current.append(r_id)
        running = candidate
    if current:
        groups.append(current)
    return groups


def milestone_ids(groups: list[list[str]]) -> list[str]:
    return [f"M{i}" for i in range(1, len(groups) + 1)]


# --- Owner milestone plans with activity carve-outs (WS6 spec A1) ---------------------------------------------------


@dataclass(frozen=True)
class PlanLineSpec:
    """One line of an owner milestone: named R-ids (None means "rest") x activities (None means every in-scope one)."""

    r_ids: tuple[str, ...] | None
    activities: tuple[str, ...] | None


@dataclass(frozen=True)
class PlanMilestoneSpec:
    lines: tuple[PlanLineSpec, ...]
    label: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class PlanRuleSpec:
    """Groups every pair still unclaimed among ``activities`` with the K-MILESTONE rule; it expands in place."""

    activities: tuple[str, ...] | None


@dataclass(frozen=True)
class PlanLine:
    key: str
    r_id: str
    activities: tuple[str, ...]


@dataclass(frozen=True)
class ResolvedMilestone:
    milestone_id: str
    label: str | None
    note: str | None
    lines: tuple[PlanLine, ...]  # in resolution order: named lines, then rest lines, then rule lines


def _plan_error(message: str) -> EstimationError:
    return EstimationError(message, status="needs_review")


def line_key(r_id: str, activities: tuple[str, ...], in_scope: tuple[str, ...]) -> str:
    """"R-005" when the line covers every in-scope activity, else "R-005 plan+specify+design" (canonical order)."""
    if set(activities) == set(in_scope):
        return r_id
    return f"{r_id} " + "+".join(a for a in ACTIVITIES if a in activities)


def rounding_order(lines) -> list[PlanLine]:
    """Inside a milestone, lines round in R-id order, then canonical activity order (ties go to the lower R-id, 6.9)."""
    return sorted(lines, key=lambda line: (line.r_id, ACTIVITIES.index(line.activities[0])))


def resolve_plan(
    plan: tuple[PlanMilestoneSpec | PlanRuleSpec, ...],
    withdrawn: dict[str, bool],
    r_order: list[str],
    in_scope: tuple[str, ...],
    p50_activity_hours: dict[str, dict[str, Decimal]],
    dependencies: dict[str, set[str]] | None,
    cut_hours: Decimal,
) -> list[ResolvedMilestone]:
    """An owner milestone plan resolved into milestones of (requirement x activities) lines.

    Three passes over the entries in input order: named lines claim their pairs, then "rest" lines claim what is
    left of their activities for every priced requirement, then the one rule entry groups the remaining pairs of its
    activities with the K-MILESTONE rule and expands in place. Every (priced requirement, in-scope activity) pair
    must land exactly once; anything else is needs_review with a reason that names the problem.
    ``withdrawn`` maps every input R-id to its withdrawn flag; ``r_order`` lists the priced R-ids."""
    priced = set(r_order)

    def activities_of(spec: tuple[str, ...] | None) -> tuple[str, ...]:
        if spec is None:
            return in_scope
        if not spec:
            raise _plan_error("a milestone plan line has no activities")
        for activity in spec:
            if activity not in in_scope:
                raise _plan_error(f"milestone plan uses activity {activity}, which is not in scope")
        return tuple(a for a in ACTIVITIES if a in spec)

    def check_named(r_id: str) -> None:
        if r_id not in withdrawn:
            raise _plan_error(f"milestone plan names unknown requirement {r_id}")
        if withdrawn[r_id]:
            raise _plan_error(f"milestone plan names withdrawn requirement {r_id}")
        if r_id not in priced:
            raise _plan_error(f"milestone plan names {r_id}, which has no priced work")

    rules = [index for index, entry in enumerate(plan) if isinstance(entry, PlanRuleSpec)]
    if len(rules) > 1:
        raise _plan_error("the milestone plan has more than one rule entry")
    claimed: set[tuple[str, str]] = set()
    lines: dict[int, list[tuple[str, tuple[str, ...]]]] = {index: [] for index in range(len(plan))}

    for index, entry in enumerate(plan):  # pass 1: named lines claim first, whatever milestone they sit in
        if not isinstance(entry, PlanMilestoneSpec):
            continue
        for spec in entry.lines:
            if spec.r_ids is None:
                continue
            acts = activities_of(spec.activities)
            for r_id in spec.r_ids:
                check_named(r_id)
                for activity in acts:
                    if (r_id, activity) in claimed:
                        raise _plan_error(f"milestone plan claims {r_id} {activity} twice")
                    claimed.add((r_id, activity))
                lines[index].append((r_id, acts))

    rest_activities: set[str] = set()
    for index, entry in enumerate(plan):  # pass 2: rest lines take what is left of their activities
        if not isinstance(entry, PlanMilestoneSpec):
            continue
        for spec in entry.lines:
            if spec.r_ids is not None:
                continue
            acts = activities_of(spec.activities)
            for activity in acts:
                if activity in rest_activities:
                    raise _plan_error(f"two rest lines in the milestone plan both claim {activity}")
            rest_activities.update(acts)
            for r_id in r_order:
                free = tuple(a for a in acts if (r_id, a) not in claimed)
                if free:
                    claimed.update((r_id, a) for a in free)
                    lines[index].append((r_id, free))

    rule_groups: list[list[tuple[str, tuple[str, ...]]]] = []
    if rules:  # pass 3: the rule entry groups the remainder with the size rule
        acts = activities_of(plan[rules[0]].activities)
        free_by_r: dict[str, tuple[str, ...]] = {}
        for r_id in r_order:
            free = tuple(a for a in acts if (r_id, a) not in claimed)
            if free:
                free_by_r[r_id] = free
                claimed.update((r_id, a) for a in free)
        if not free_by_r:
            raise _plan_error("the milestone plan's rule entry has nothing left to group")
        candidates = list(free_by_r)
        p50 = {r: sum((p50_activity_hours[r][a] for a in free_by_r[r]), Decimal(0)) for r in candidates}
        groups = group_milestones(epic_order(candidates, dependencies), p50, cut_hours)
        rule_groups = [[(r, free_by_r[r]) for r in group] for group in groups]

    missing = [(r, a) for r in r_order for a in in_scope if (r, a) not in claimed]
    if missing:
        shown = ", ".join(f"{r} {a}" for r, a in missing[:5])
        raise _plan_error(f"the milestone plan leaves {len(missing)} pair(s) unassigned: {shown}")

    ordered: list[tuple[str | None, str | None, list[tuple[str, tuple[str, ...]]]]] = []
    for index, entry in enumerate(plan):
        if isinstance(entry, PlanRuleSpec):
            ordered.extend((None, None, group) for group in rule_groups)
            continue
        if not lines[index]:
            raise _plan_error(f"milestone plan entry {index + 1} has no work left after resolution")
        ordered.append((entry.label, entry.note, lines[index]))
    return [
        ResolvedMilestone(
            milestone_id=f"M{number}", label=label, note=note,
            lines=tuple(PlanLine(line_key(r_id, acts, in_scope), r_id, acts) for r_id, acts in group),
        )
        for number, (label, note, group) in enumerate(ordered, start=1)
    ]
