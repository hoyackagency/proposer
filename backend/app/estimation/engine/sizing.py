"""Simple Function Points, IFPUG validation rules and the HLFPA subtype-mix check (6.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher
from itertools import combinations

from app.estimation.engine.schemas import ElementaryProcess, FunctionList, Item, LogicalFile, Requirement
from app.estimation.registry import Registry


@dataclass(frozen=True)
class ValidationIssue:
    rule: str
    item_id: str
    message: str
    blocking: bool = True


def item_weight_id(item: Item) -> str:
    """The registry id of the item's SFP weight."""
    return "sfp.weight.ep" if isinstance(item, ElementaryProcess) else "sfp.weight.lf"


def item_sfp(item: Item, reg: Registry) -> Decimal:
    return reg[item_weight_id(item)]


def sfp(function_list: FunctionList, reg: Registry) -> Decimal:
    """SFP = 4.6 x #EP + 7.0 x #LF."""
    return (
        reg["sfp.weight.ep"] * len(function_list.elementary_processes)
        + reg["sfp.weight.lf"] * len(function_list.logical_files)
    )


def base_function_list(function_list: FunctionList, requirements: list[Requirement]) -> FunctionList:
    """Items whose primary R-id is in the base scope: not optional, not withdrawn."""
    base_ids = {r.r_id for r in requirements if r.provenance != "optional" and not r.withdrawn}
    return FunctionList(
        logical_files=[lf for lf in function_list.logical_files if lf.primary_r_id in base_ids],
        elementary_processes=[ep for ep in function_list.elementary_processes if ep.primary_r_id in base_ids],
    )


def normalise_name(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", name.lower()).split())


def _matched_characters(left: str, right: str) -> int:
    return sum(block.size for block in SequenceMatcher(None, left, right).get_matching_blocks())


def name_similarity(a: str, b: str) -> Decimal:
    """The normalised-name similarity ratio 2M/T (6.3.2, 6.3.4), exact in Decimal and symmetric.

    T is the total length of the two normalised names and M the characters difflib's SequenceMatcher
    matches between them. The matcher is greedy, so M can depend on the argument order: ``view views
    item sync`` against ``views view item sync`` matches 19 characters one way and 15 the other. The
    larger count is used, so ``name_similarity(a, b) == name_similarity(b, a)`` and whether two items
    match never depends on which run or position lists one first. Each count is a common subsequence,
    so the result never exceeds the longest-common-subsequence ratio.
    """
    left, right = normalise_name(a), normalise_name(b)
    total = len(left) + len(right)
    if total == 0:
        return Decimal(1)
    matched = max(_matched_characters(left, right), _matched_characters(right, left))
    return Decimal(2 * matched) / Decimal(total)


def _normalise_ws(text: str) -> str:
    return " ".join(text.split())


def _quote_found(quote: str, normalised_snapshot: str) -> bool:
    """An empty normalised quote is a substring of every snapshot, so it counts as not found."""
    normalised = _normalise_ws(quote)
    return bool(normalised) and normalised in normalised_snapshot


def validate_function_list(
    function_list: FunctionList,
    requirements: list[Requirement],
    reg: Registry,
    snapshot: str | None = None,
) -> list[ValidationIssue]:
    """IFPUG-derived rules of 6.3.2. Any blocking issue fails the identification run."""
    issues: list[ValidationIssue] = []
    files: dict[str, LogicalFile] = {}
    seen: set[str] = set()
    for item in function_list.items():
        if item.item_id in seen:
            issues.append(ValidationIssue("duplicate_id", item.item_id, f"id {item.item_id} is used twice"))
        seen.add(item.item_id)
    for lf in function_list.logical_files:
        files[lf.lf_id] = lf
    req_by_id = {r.r_id: r for r in requirements}
    normalised_snapshot = _normalise_ws(snapshot) if snapshot is not None else ""
    for item in function_list.items():
        primary = req_by_id.get(item.primary_r_id)
        if primary is None or primary.withdrawn:
            issues.append(ValidationIssue("primary_rid", item.item_id, f"primary R-id {item.primary_r_id} is missing or withdrawn"))
        if snapshot is not None:
            quotes = [item.quote, *(item.flag_quotes.values() if isinstance(item, ElementaryProcess) else ())]
            if not all(_quote_found(q, normalised_snapshot) for q in quotes):
                issues.append(ValidationIssue("quote_not_in_snapshot", item.item_id, "a quote is not a substring of the source snapshot"))
    maintained: set[str] = set()
    read: set[str] = set()
    for ep in function_list.elementary_processes:
        unknown = [lf_id for lf_id in [*ep.reads, *ep.maintains] if lf_id not in files]
        if unknown:
            issues.append(ValidationIssue("unknown_lf", ep.ep_id, f"references unknown logical files {unknown}"))
        maintained.update(ep.maintains)
        read.update(ep.reads)
        maintains_ilf = any(files.get(lf_id) is not None and files[lf_id].kind == "ILF" for lf_id in ep.maintains)
        if ep.subtype == "EI" and not ep.is_control_input and not maintains_ilf:
            issues.append(ValidationIssue("ei_maintains_ilf", ep.ep_id, "an EI must maintain an ILF unless it is a control input"))
        if ep.subtype == "EQ" and (not ep.reads or ep.maintains or ep.derives_data or ep.alters_behaviour):
            issues.append(ValidationIssue("eq_shape", ep.ep_id, "an EQ reads at least one LF, maintains none, derives no data and alters no behaviour"))
        if ep.subtype == "EO" and not (ep.derives_data or ep.alters_behaviour or maintains_ilf):
            issues.append(ValidationIssue("eo_shape", ep.ep_id, "an EO derives data, alters behaviour or maintains an ILF; a retrieval-only output is an EQ"))
    for lf in function_list.logical_files:
        if lf.kind == "ILF" and lf.lf_id not in maintained:
            issues.append(ValidationIssue("ilf_maintained", lf.lf_id, "an ILF must be maintained by at least one EP"))
        if lf.kind == "EIF" and (lf.lf_id in maintained or lf.lf_id not in read):
            issues.append(ValidationIssue("eif_read_only", lf.lf_id, "an EIF must be read and never maintained"))
    threshold = reg["repeat.name_similarity"]
    for a, b in combinations(function_list.elementary_processes, 2):
        if (
            a.subtype == b.subtype
            and set(a.reads) == set(b.reads)
            and set(a.maintains) == set(b.maintains)
            and name_similarity(a.name, b.name) >= threshold
        ):
            issues.append(ValidationIssue("possible_duplicate", b.ep_id, f"looks like a duplicate of {a.ep_id}", blocking=False))
    return issues


@dataclass(frozen=True)
class HlfpaCheck:
    hlfpa: Decimal
    corrected: Decimal
    ratio: Decimal
    flagged: bool


def hlfpa_check(function_list: FunctionList, size: Decimal, reg: Registry, development_type: str) -> HlfpaCheck | None:
    """6.3.5: re-weight the same items by subtype. Review flag only; never priced."""
    if development_type == "enhancement":
        return None
    count = {"ILF": 0, "EIF": 0, "EI": 0, "EO": 0, "EQ": 0}
    for lf in function_list.logical_files:
        count[lf.kind] += 1
    for ep in function_list.elementary_processes:
        count[ep.subtype] += 1
    hlfpa = sum((reg[f"hlfpa.weight.{key.lower()}"] * n for key, n in count.items()), Decimal(0))
    corrected = hlfpa * reg["hlfpa.correction"]
    if corrected == 0:
        return HlfpaCheck(hlfpa, corrected, Decimal(0), False)
    ratio = size / corrected
    outside = not (reg["hlfpa.band.low"] <= ratio <= reg["hlfpa.band.high"])
    return HlfpaCheck(hlfpa, corrected, ratio, outside and size >= reg["hlfpa.flag_min_sfp"])
