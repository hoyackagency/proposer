# backend/app/services/engine_runs/critical_path.py
"""The critical-path floor from requirement dependencies (WS3a decision 2): the heaviest dependency chain."""

from decimal import Decimal


class DependencyError(ValueError):
    pass


def longest_chain(hours: dict[str, Decimal], depends_on: dict[str, list[str]], known: set[str]) -> tuple[Decimal, list[str]]:
    """Heaviest chain through ``depends_on`` weighted by ``hours``.

    ``hours`` holds the priced requirements; a known R-id without hours (withdrawn, struck, or with no items)
    is skipped. An R-id that is not a requirement at all, or a cycle, raises DependencyError."""
    for r_id, deps in depends_on.items():
        for name in (r_id, *deps):
            if name not in known:
                raise DependencyError(f"unknown requirement {name} in dependencies")
    memo: dict[str, tuple[Decimal, list[str]]] = {}
    visiting: set[str] = set()

    def best(r_id: str) -> tuple[Decimal, list[str]]:
        if r_id in memo:
            return memo[r_id]
        if r_id in visiting:
            raise DependencyError(f"dependency cycle through {r_id}")
        visiting.add(r_id)
        before: tuple[Decimal, list[str]] = (Decimal(0), [])
        for dep in sorted(depends_on.get(r_id, ())):
            if dep in hours:
                candidate = best(dep)
                if candidate[0] > before[0]:
                    before = candidate
        visiting.discard(r_id)
        memo[r_id] = (before[0] + hours[r_id], [*before[1], r_id])
        return memo[r_id]

    result: tuple[Decimal, list[str]] = (Decimal(0), [])
    for r_id in sorted(hours):
        candidate = best(r_id)
        if candidate[0] > result[0]:
            result = candidate
    return result
