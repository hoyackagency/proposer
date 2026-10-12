"""Repeatability gate G2 and the majority list (planning-suite spec 6.3.4).

Pure functions over the outputs of k identification runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations

from app.estimation.engine.schemas import ElementaryProcess, FunctionList, Item
from app.estimation.engine.sizing import name_similarity, normalise_name, sfp
from app.estimation.registry import Registry


def are(x: Decimal, y: Decimal) -> Decimal:
    """Absolute relative error |x - y| / ((x + y) / 2); 0 when both are 0."""
    if x + y == 0:
        return Decimal(0)
    return abs(x - y) / ((x + y) / 2)


def single_item_threshold(weight: Decimal, reg: Registry) -> Decimal:
    """Smaller SFP total below which one disagreeing item of ``weight`` fails the gate."""
    return weight / reg["repeat.are_max"] - weight / 2


@dataclass(frozen=True)
class MajorityResult:
    function_list: FunctionList
    minority: list[tuple[int, str]]  # (run index, item id) present in fewer than the majority of runs
    run_sfp: list[Decimal]
    max_are: Decimal
    passed: bool
    identical_runs: bool


def _signature(item: Item, names: dict[str, str]) -> tuple:
    if isinstance(item, ElementaryProcess):
        return (
            "EP",
            item.primary_r_id,
            item.subtype,
            frozenset(names.get(i, i) for i in item.reads),
            frozenset(names.get(i, i) for i in item.maintains),
        )
    return ("LF", item.primary_r_id, item.kind)


def majority_list(runs: list[FunctionList], reg: Registry) -> MajorityResult:
    """Items present in at least ``repeat.majority`` runs, matched by primary R-id, subtype or kind,
    read/maintain sets (compared by normalised LF name, since LF ids are run-local) and
    name similarity >= ``repeat.name_similarity``. The representative is the first run's item."""
    needed = int(reg["repeat.majority"])
    threshold = reg["repeat.name_similarity"]
    names = [{lf.lf_id: normalise_name(lf.name) for lf in run.logical_files} for run in runs]
    consumed: set[tuple[int, str]] = set()
    kept_eps: list = []
    kept_lfs: list = []
    minority: list[tuple[int, str]] = []
    for run_index, run in enumerate(runs):
        for item in run.items():
            key = (run_index, item.item_id)
            if key in consumed:
                continue
            consumed.add(key)
            signature = _signature(item, names[run_index])
            matches = [key]
            for other_index in range(run_index + 1, len(runs)):
                for other in runs[other_index].items():
                    other_key = (other_index, other.item_id)
                    if other_key in consumed:
                        continue
                    if _signature(other, names[other_index]) == signature and name_similarity(item.name, other.name) >= threshold:
                        matches.append(other_key)
                        break
            if len(matches) >= needed:
                consumed.update(matches)
                (kept_eps if isinstance(item, ElementaryProcess) else kept_lfs).append(item)
            else:
                minority.append(key)
    totals = [sfp(run, reg) for run in runs]
    max_are = max((are(x, y) for x, y in combinations(totals, 2)), default=Decimal(0))
    dumps = {run.model_dump_json() for run in runs}
    return MajorityResult(
        function_list=FunctionList(logical_files=kept_lfs, elementary_processes=kept_eps),
        minority=minority,
        run_sfp=totals,
        max_are=max_are,
        passed=max_are <= reg["repeat.are_max"],
        identical_runs=len(dumps) == 1,
    )
