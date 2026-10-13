"""Repeatability gate G2 and the majority list (planning-suite spec 6.3.4).

Pure functions over the outputs of k identification runs.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import combinations

from app.estimation.engine.errors import EstimationError
from app.estimation.engine.schemas import ElementaryProcess, FunctionList, Item, LogicalFile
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
    # adopted item id -> (run index, the item's id in that run): where each adopted item came from
    sources: dict[str, tuple[int, str]] = field(default_factory=dict)


def _match(
    runs: Sequence[Sequence[Item]], signature: Callable[[int, Item], tuple], needed: int, threshold: Decimal
) -> list[list[tuple[int, int]]]:
    """Best-match grouping over (run index, position) keys, run by run in list order.

    Each unmatched item takes, from every later run, the unmatched item with the same signature whose
    name is closest to its own, among those with name similarity >= ``threshold``: an equal normalised
    name first, then the highest similarity, then the earliest position. Taking the first such item
    instead would pair sibling LFs whose names are alike (``tier 1 pricing`` / ``tier 2 pricing``)
    crosswise when a later run lists them in another order. A group that reaches ``needed`` members
    consumes them; a smaller one releases its partners and stays as its first item alone.
    """
    groups: list[list[tuple[int, int]]] = []
    consumed: set[tuple[int, int]] = set()
    for run_index, items in enumerate(runs):
        for position, item in enumerate(items):
            key = (run_index, position)
            if key in consumed:
                continue
            consumed.add(key)
            wanted = signature(run_index, item)
            name = normalise_name(item.name)
            members = [key]
            for other_index in range(run_index + 1, len(runs)):
                best: tuple[tuple[bool, Decimal], tuple[int, int]] | None = None
                for other_position, other in enumerate(runs[other_index]):
                    other_key = (other_index, other_position)
                    if other_key in consumed or signature(other_index, other) != wanted:
                        continue
                    similarity = name_similarity(item.name, other.name)
                    if similarity < threshold:
                        continue
                    rank = (normalise_name(other.name) == name, similarity)
                    if best is None or rank > best[0]:  # strictly better, so the earliest position wins a tie
                        best = (rank, other_key)
                if best is not None:
                    members.append(best[1])
            if len(members) >= needed:
                consumed.update(members)
                groups.append(members)
            else:
                groups.append([key])
    return groups


def _unique_id(item_id: str, run_index: int, taken: set[str]) -> str:
    """The representative's own id, or a run-qualified one when an earlier adopted item holds it already."""
    candidate, n = item_id, 1
    while candidate in taken:
        candidate = f"{item_id}-run{run_index}" if n == 1 else f"{item_id}-run{run_index}-{n}"
        n += 1
    taken.add(candidate)
    return candidate


def majority_list(runs: list[FunctionList], reg: Registry) -> MajorityResult:
    """Items present in at least ``repeat.majority`` runs (planning-suite 6.3.4 item 2).

    LFs are matched first, by primary R-id, kind and name similarity >= ``repeat.name_similarity``; each
    item pairs with its best match in every later run (``_match``), so alike sibling names do not cross.
    LF ids are run-local, so EPs are then matched by primary R-id, subtype, name similarity and the
    sets of *matched* LFs they read and maintain. The representative of each adopted item is the
    first run's item; its LF references are rewritten through its own run's map onto the adopted
    LFs' ids. An adopted item keeps its representative's id unless an earlier adopted item (run
    first, then ``FunctionList.items()`` order) holds it; then the id is qualified by the run index.
    Minority items are reported as (run index, run-local item id) in that same order.

    The gate needs exactly ``repeat.runs`` runs (K-RUNS, k = 3). Any other count raises
    ``EstimationError`` with status ``needs_review``: one run would adopt nothing and still pass, two
    identical runs would claim the gate measured determinism, and a caller that dropped a run failing
    validation would turn that gate failure (6.3.2) into a pass.
    """
    k = int(reg["repeat.runs"])
    if len(runs) != k:
        raise EstimationError(f"the repeatability gate needs exactly {k} identification runs; got {len(runs)}", status="needs_review")
    needed = int(reg["repeat.majority"])
    threshold = reg["repeat.name_similarity"]
    lf_groups = _match(
        [run.logical_files for run in runs],
        lambda _run_index, lf: ("LF", lf.primary_r_id, lf.kind),
        needed,
        threshold,
    )
    lf_group_of: list[dict[str, int]] = [{} for _ in runs]  # per run: local lf_id -> LF group index
    for group_index, members in enumerate(lf_groups):
        for run_index, position in members:
            lf_group_of[run_index][runs[run_index].logical_files[position].lf_id] = group_index

    def matched_lfs(run_index: int, lf_ids: list[str]) -> frozenset:
        local = lf_group_of[run_index]
        return frozenset(("lf", local[i]) if i in local else ("unknown", i) for i in lf_ids)

    ep_groups = _match(
        [run.elementary_processes for run in runs],
        lambda run_index, ep: (
            "EP",
            ep.primary_r_id,
            ep.subtype,
            matched_lfs(run_index, ep.reads),
            matched_lfs(run_index, ep.maintains),
        ),
        needed,
        threshold,
    )

    def item_at(kind: str, run_index: int, position: int) -> Item:
        run = runs[run_index]
        return run.elementary_processes[position] if kind == "EP" else run.logical_files[position]

    def canonical(kind: str, run_index: int, position: int) -> tuple[int, int]:
        """Run first, then FunctionList.items() order within the run (EPs, then LFs)."""
        return (run_index, position + (len(runs[run_index].elementary_processes) if kind == "LF" else 0))

    groups = sorted(
        [("EP", index, members) for index, members in enumerate(ep_groups)]
        + [("LF", index, members) for index, members in enumerate(lf_groups)],
        key=lambda group: canonical(group[0], *group[2][0]),
    )
    taken: set[str] = set()
    adopted_id: dict[tuple[str, int], str] = {}
    minority: list[tuple[int, str]] = []
    for kind, index, members in groups:
        run_index, position = members[0]
        item_id = item_at(kind, run_index, position).item_id
        if len(members) >= needed:
            adopted_id[(kind, index)] = _unique_id(item_id, run_index, taken)
        else:
            minority.append((run_index, item_id))

    def remap(run_index: int, lf_ids: list[str]) -> list[str]:
        local = lf_group_of[run_index]
        return [adopted_id.get(("LF", local[i]), i) if i in local else i for i in lf_ids]

    kept_eps: list[ElementaryProcess] = []
    kept_lfs: list[LogicalFile] = []
    sources: dict[str, tuple[int, str]] = {}
    for kind, index, members in groups:
        if (kind, index) not in adopted_id:
            continue
        run_index, position = members[0]
        item = item_at(kind, run_index, position)
        sources[adopted_id[(kind, index)]] = (run_index, item.item_id)
        if isinstance(item, ElementaryProcess):
            update = {
                "ep_id": adopted_id[(kind, index)],
                "reads": remap(run_index, item.reads),
                "maintains": remap(run_index, item.maintains),
            }
        else:
            update = {"lf_id": adopted_id[(kind, index)]}
        changed = {field: value for field, value in update.items() if getattr(item, field) != value}
        kept = item.model_copy(update=changed) if changed else item
        (kept_eps if kind == "EP" else kept_lfs).append(kept)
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
        sources=sources,
    )
