"""Hierarchical largest-remainder rounding (planning-suite spec 6.9)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal


def round_half_up(value: Decimal, quantum: Decimal) -> Decimal:
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def largest_remainder(parts: list[tuple[str, Decimal]], total: Decimal, quantum: Decimal) -> dict[str, Decimal]:
    """Round ``parts`` to ``quantum`` so they sum exactly to ``total``.

    ``parts`` must be in tie-break order (lower Hoyack Ref, then lower R-id first):
    equal remainders award the extra quantum to the earlier part. If the floors
    already exceed ``total`` (possible when the parent was itself adjusted), quanta
    are removed from the smallest remainders, ties from the later part, never
    taking a part below zero. Raises ``ValueError`` rather than return parts that
    miss ``total``: when ``total`` is off the quantum grid, when reaching it would
    add more than one quantum to a part, or when it would take a part below zero.
    """
    if total != total.quantize(quantum):
        raise ValueError("total is not a multiple of the quantum")
    floors = {key: value.quantize(quantum, rounding=ROUND_FLOOR) for key, value in parts}
    remainders = [(value - floors[key], index, key) for index, (key, value) in enumerate(parts)]
    steps = int((total - sum(floors.values(), Decimal(0))) / quantum)
    if steps > len(parts):
        raise ValueError("cannot round parts up to the total with at most one quantum per part")
    if steps >= 0:
        for _, _, key in sorted(remainders, key=lambda r: (-r[0], r[1]))[:steps]:
            floors[key] += quantum
    else:
        candidates = [r for r in sorted(remainders, key=lambda r: (r[0], -r[1])) if floors[r[2]] >= quantum]
        if len(candidates) < -steps:
            raise ValueError("cannot round parts down to the total without a negative part")
        for _, _, key in candidates[:-steps]:
            floors[key] -= quantum
    return floors


@dataclass(frozen=True)
class DisplayedHours:
    total: Decimal
    milestones: dict[str, Decimal]
    requirements: dict[str, Decimal]


def hierarchical_round(
    milestones: list[tuple[str, list[tuple[str, Decimal]]]],
    quantum: Decimal,
) -> DisplayedHours:
    """Total half-up, then milestones by largest remainder to the total, then requirements
    within each displayed milestone. Input order is the tie-break order at every level."""
    exact_total = sum((h for _, reqs in milestones for _, h in reqs), Decimal(0))
    total = round_half_up(exact_total, quantum)
    milestone_parts = [(mid, sum((h for _, h in reqs), Decimal(0))) for mid, reqs in milestones]
    shown_milestones = largest_remainder(milestone_parts, total, quantum)
    shown_requirements: dict[str, Decimal] = {}
    for mid, reqs in milestones:
        shown_requirements.update(largest_remainder(reqs, shown_milestones[mid], quantum))
    return DisplayedHours(total, shown_milestones, shown_requirements)
