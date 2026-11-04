"""Activity split and activities in scope (planning-suite spec 6.4.3)."""

from __future__ import annotations

from decimal import Decimal
from typing import Iterable

from app.estimation.engine.errors import EstimationError
from app.estimation.registry import Registry

ACTIVITIES = ("plan", "specify", "design", "build", "test", "implement")
AI_ACTIVITIES = ("specify", "design", "build")
EXCLUDABLE = frozenset({"implement"})


def ratio_constant_ids(development_type: str) -> dict[str, str]:
    """activity -> the registry id of its phase ratio (activity.<prefix>.<activity>)."""
    prefix = {"new_development": "new", "enhancement": "enh"}.get(development_type)
    if prefix is None:
        raise EstimationError(f"unknown development type {development_type!r}")
    return {a: f"activity.{prefix}.{a}" for a in ACTIVITIES}


def phase_ratios(development_type: str, reg: Registry) -> dict[str, Decimal]:
    return {a: reg[cid] for a, cid in ratio_constant_ids(development_type).items()}


def activities_in_scope(excluded: Iterable[str]) -> tuple[str, ...]:
    """All six unless removed; only Implement may be excluded (client installs, trains, supports)."""
    excluded = set(excluded)
    bad = excluded - EXCLUDABLE
    if bad:
        raise EstimationError(f"activities {sorted(bad)} cannot be excluded; only implement can")
    return tuple(a for a in ACTIVITIES if a not in excluded)


def activity_split(level1_hours: Decimal, ratios: dict[str, Decimal]) -> dict[str, Decimal]:
    """hours_a = Level-1 x r_a / sum(r): normalised by the printed sum (100.1 for new development)."""
    total = sum(ratios.values(), Decimal(0))
    return {a: level1_hours * ratios[a] / total for a in ACTIVITIES}
