"""Epic order and milestone grouping (planning-suite spec 9.1, K-MILESTONE)."""

from __future__ import annotations

from decimal import Decimal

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


def group_milestones(order: list[str], p50_by_requirement: dict[str, Decimal], cut_hours: Decimal) -> list[list[str]]:
    """Walk the order accumulating P50 hours; cut before an epic that would push the running
    total past ``cut_hours``. An epic larger than the cut is its own milestone."""
    groups: list[list[str]] = []
    current: list[str] = []
    running = Decimal(0)
    for r_id in order:
        hours = p50_by_requirement[r_id]
        if current and running + hours > cut_hours:
            groups.append(current)
            current, running = [], Decimal(0)
        current.append(r_id)
        running += hours
    if current:
        groups.append(current)
    return groups


def milestone_ids(groups: list[list[str]]) -> list[str]:
    return [f"M{i}" for i in range(1, len(groups) + 1)]
