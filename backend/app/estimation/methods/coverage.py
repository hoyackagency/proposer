# backend/app/estimation/methods/coverage.py
"""Coverage ledger (Phase 2): who owns each coverage key at each scope, where owners collide, and what is
missing. Pure: no I/O. Duplicate ownership, an unowned or doubly owned requirement, a package requirement that is
out of scope, an SFP requirement with no identified functions, an unknown key and an exclusion that contradicts an
owner block the run; gaps warn (commitment enforcement comes in Phase 4)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from app.estimation.methods.catalog_loader import MethodCatalog
from app.estimation.methods.packages import Exclusion, WorkPackageInput

FUNCTIONAL_KEYS = tuple(f"functional.{a}" for a in ("plan", "specify", "design", "build", "test", "implement"))
GAP_NOTE = "a committed quote needs a package, an exclusion with a responsible party, or a documented judgment"
_SEVERITY_ORDER = {"block": 0, "warn": 1, "info": 2}

IssueCode = Literal["unknown_key", "duplicate_owner", "benchmark_overlap", "incremental_overlap",
                    "requirement_unowned", "requirement_double_owned", "requirement_out_of_scope",
                    "requirement_unsized", "excluded_and_owned", "gap", "excluded"]


@dataclass(frozen=True)
class CoverageCell:
    coverage_key: str
    scope: str  # an R-id or "*"
    owner: str  # package id
    source: Literal["package", "benchmark"]


@dataclass(frozen=True)
class CoverageIssue:
    code: IssueCode
    severity: Literal["block", "warn", "info"]
    coverage_key: str | None
    scope: str | None
    package_ids: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class CoverageLedger:
    lane: str
    cells: tuple[CoverageCell, ...]
    issues: tuple[CoverageIssue, ...]

    def blocking(self) -> list[CoverageIssue]:
        return [i for i in self.issues if i.severity == "block"]

    def as_json(self) -> dict:
        return {
            "lane": self.lane,
            "cells": [_listify(asdict(c)) for c in self.cells],
            "issues": [_listify(asdict(i)) for i in self.issues],
        }


def _listify(value):
    if isinstance(value, (tuple, list)):
        return [_listify(v) for v in value]
    if isinstance(value, dict):
        return {k: _listify(v) for k, v in value.items()}
    return value


def _overlap(a: str, b: str) -> bool:
    return a == b or a == "*" or b == "*"


def _cells(packages: list[WorkPackageInput], sfp_activities, benchmark_includes) -> list[CoverageCell]:
    cells: list[CoverageCell] = []
    for pkg in packages:
        if pkg.method == "sfp_parametric":
            for activity in sfp_activities:
                for r_id in pkg.r_ids:
                    cells.append(CoverageCell(f"functional.{activity}", r_id, pkg.package_id, "package"))
            for key in benchmark_includes:
                if not key.startswith("functional."):
                    cells.append(CoverageCell(key, "*", pkg.package_id, "benchmark"))
        else:
            for key in pkg.covers:
                for scope in (pkg.r_ids or ["*"]):
                    cells.append(CoverageCell(key, scope, pkg.package_id, "package"))
    return cells


def build_ledger(packages: list[WorkPackageInput], in_scope_r_ids: list[str], sfp_activities: tuple[str, ...],
                 benchmark_includes: tuple[str, ...], exclusions: list[Exclusion], lane: str,
                 catalog: MethodCatalog, *, out_of_scope_reasons: dict[str, str] | None = None,
                 unsized: dict[str, str] | None = None) -> CoverageLedger:
    """``out_of_scope_reasons`` says why an R-id is out of scope (struck, withdrawn, optional and not included);
    ``unsized`` maps an in-scope R-id of the SFP package that has no identified functions to that package."""
    if lane not in catalog.lanes:
        raise ValueError(f"unknown lane {lane!r}; known lanes: {', '.join(sorted(catalog.lanes))}")
    by_id = {p.package_id: p for p in packages}
    cells = _cells(packages, sfp_activities, benchmark_includes)
    issues: list[CoverageIssue] = []

    def add(code, severity, key, scope, ids, message):
        issues.append(CoverageIssue(code, severity, key, scope, tuple(ids), message))

    # unknown keys
    seen_unknown: set[tuple[str, tuple[str, ...]]] = set()
    refs = [(k, (p.package_id,)) for p in packages for k in [*p.covers, *(c.coverage_key for c in p.incremental_over)]]
    refs += [(x.coverage_key, ()) for x in exclusions]
    for key, ids in refs:
        if key not in catalog.keys and (key, ids) not in seen_unknown:
            seen_unknown.add((key, ids))
            who = f" in {ids[0]}" if ids else " in an exclusion"
            add("unknown_key", "block", key, None, ids, f"coverage key {key} is not in the catalog{who}")

    # overlapping owners, each (key, package pair) once
    reported: set[tuple[str, frozenset[str]]] = set()
    for i, a in enumerate(cells):
        for b in cells[i + 1:]:
            if a.coverage_key != b.coverage_key or a.owner == b.owner or not _overlap(a.scope, b.scope):
                continue
            pair = (a.coverage_key, frozenset((a.owner, b.owner)))
            if pair in reported:
                continue
            reported.add(pair)
            ids = tuple(sorted(pair[1]))
            scope = a.scope if a.scope != "*" else b.scope
            key = a.coverage_key
            if "benchmark" in (a.source, b.source):
                other = b if a.source == "benchmark" else a
                bench = a if a.source == "benchmark" else b
                claimed = {c.coverage_key for c in by_id[other.owner].incremental_over}
                if key in claimed:
                    add("incremental_overlap", "warn", key, scope, ids,
                        f"{other.owner} covers {key} as incremental work over the benchmark in {bench.owner}")
                else:
                    add("benchmark_overlap", "block", key, scope, ids,
                        f"{other.owner} covers {key}, which the benchmark in {bench.owner} already includes; "
                        "declare it incremental_over or drop it")
            else:
                add("duplicate_owner", "block", key, scope, ids,
                    f"{ids[0]} and {ids[1]} both own {key} at {scope}")

    # requirement ownership (functional packages)
    in_scope = list(dict.fromkeys(in_scope_r_ids))
    owners: dict[str, list[str]] = {r: [] for r in in_scope}
    for pkg in packages:
        if pkg.package_class == "functional":
            for r in pkg.r_ids:
                if r in owners and pkg.package_id not in owners[r]:
                    owners[r].append(pkg.package_id)
    for r, ids in owners.items():
        if not ids:
            add("requirement_unowned", "block", None, r, (), f"in-scope requirement {r} is owned by no functional package")
        elif len(ids) > 1:
            add("requirement_double_owned", "block", None, r, sorted(ids),
                f"requirement {r} is owned by {' and '.join(sorted(ids))}")
    # a package names a requirement outside the priced scope (a non-SFP package would still price it): one per pair
    in_scope_set = set(in_scope)
    why = out_of_scope_reasons or {}
    for pkg in packages:
        for r in dict.fromkeys(pkg.r_ids):
            if r not in in_scope_set:
                add("requirement_out_of_scope", "block", None, r, (pkg.package_id,),
                    f"requirement {r} in {pkg.package_id} is {why.get(r, 'not in scope')}")
    for r, pkg_id in (unsized or {}).items():
        add("requirement_unsized", "block", None, r, (pkg_id,),
            f"{r} is in the SFP package {pkg_id} but has no identified functions; size it or move it to another package")

    # exclusions
    excluded: set[tuple[str, str]] = set()
    for x in exclusions:
        for scope in (x.r_ids or ["*"]):
            excluded.add((x.coverage_key, scope))
            clash = sorted({c.owner for c in cells if c.coverage_key == x.coverage_key and _overlap(c.scope, scope)})
            if clash:
                add("excluded_and_owned", "block", x.coverage_key, scope, clash,
                    f"{x.coverage_key} is excluded at {scope} and also owned by {', '.join(clash)}")
            else:
                add("excluded", "info", x.coverage_key, scope, (),
                    f"{x.coverage_key} is excluded at {scope}; responsibility: {x.responsibility}. {x.reason}")

    def is_excluded(key: str, scope: str) -> bool:
        return (key, scope) in excluded or (key, "*") in excluded

    # gaps: a lane-required key is closed only by an owner or an exclusion over the whole scope ("*")
    for key in catalog.lanes[lane].required:
        if any(c.coverage_key == key and c.scope == "*" for c in cells) or (key, "*") in excluded:
            continue
        partial = sorted({c.scope for c in cells if c.coverage_key == key} | {s for k, s in excluded if k == key})
        if partial:
            add("gap", "warn", key, "*", (), f"lane {lane} requires {key} for the whole scope, but it is covered only "
                                            f"for {', '.join(partial)}: {GAP_NOTE}")
        else:
            add("gap", "warn", key, "*", (), f"lane {lane} requires {key}: {GAP_NOTE}")
    for r in in_scope:
        for key in FUNCTIONAL_KEYS:
            owned = any(c.coverage_key == key and c.scope in (r, "*") for c in cells)
            if not owned and not is_excluded(key, r):
                add("gap", "warn", key, r, (), f"{key} is not covered for {r}: {GAP_NOTE}")

    issues.sort(key=lambda i: (_SEVERITY_ORDER[i.severity], i.coverage_key or "", i.scope or "", i.code, i.package_ids))
    return CoverageLedger(lane, tuple(cells), tuple(issues))
