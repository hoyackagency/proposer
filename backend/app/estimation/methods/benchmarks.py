"""Benchmark applicability and size-unit normalization (MET-02, MET-03).

A cohort is eligible only when it is selectable, matches the development type, a conversion from SFP
to its size unit exists and the normalized size lies inside its valid range. Every cohort is
assessed and listed with its reasons, so the run shows why an alternative was excluded. For the
cohorts select_pdr knows, the decision equals select_pdr at a conversion factor of 1.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from app.estimation.engine.errors import EstimationError
from app.estimation.engine.pdr import PdrSelection, _vintage_ok
from app.estimation.methods.catalog_loader import Cohort, Conversion, MethodCatalog
from app.estimation.registry import Registry

SOURCE_UNIT = "sfp"


@dataclass(frozen=True)
class Normalization:
    from_unit: str
    to_unit: str
    factor: Decimal
    factor_constant: str | None      # None for the identity (same unit)
    evidence_status: str             # an identity carries no judgment, so it is "measured"


@dataclass(frozen=True)
class CohortAssessment:
    cohort_id: str
    eligible: bool
    reasons: tuple[str, ...]
    size_unit: str
    normalized_size: Decimal | None  # None only when no conversion exists


@dataclass(frozen=True)
class BenchmarkDecision:
    status: Literal["table", "owner_judgment", "needs_review"]
    selected: str | None
    selection: PdrSelection | None
    normalization: Normalization | None
    assessments: tuple[CohortAssessment, ...]
    reason: str


def _conversion(catalog: MethodCatalog, from_unit: str, to_unit: str) -> Conversion | None:
    return catalog.conversions.get((from_unit, to_unit))


def normalize(size: Decimal, from_unit: str, to_unit: str, catalog: MethodCatalog, reg: Registry) -> Normalization:
    """The explicit conversion record for ``from_unit`` to ``to_unit`` (``size`` is not rescaled here)."""
    if from_unit == to_unit:
        return Normalization(from_unit, to_unit, Decimal(1), None, "measured")
    conversion = _conversion(catalog, from_unit, to_unit)
    if conversion is None:
        raise EstimationError(f"no approved conversion from {from_unit} to {to_unit}", status="needs_review")
    return Normalization(from_unit, to_unit, reg[conversion.factor_constant],
                         conversion.factor_constant, conversion.evidence_status)


def _assess(size: Decimal, development_type: str, cohort: Cohort, catalog: MethodCatalog,
            reg: Registry) -> tuple[CohortAssessment, Normalization | None]:
    reasons: list[str] = []
    if not cohort.selectable:
        reasons.append(cohort.not_selectable_reason or "not selectable")
    if cohort.development_type != development_type:
        reasons.append(f"development type {development_type} does not match the cohort's {cohort.development_type}")
    normalization: Normalization | None = None
    normalized: Decimal | None = None
    try:
        normalization = normalize(size, SOURCE_UNIT, cohort.size_unit, catalog, reg)
        normalized = size * normalization.factor
    except EstimationError as exc:
        reasons.append(str(exc))
    if normalized is not None:
        low, high = reg[cohort.min_constant], reg[cohort.max_constant]
        below = normalized < low if cohort.min_inclusive else normalized <= low
        above = normalized > high if cohort.max_inclusive else normalized >= high
        if below or above:
            reasons.append(
                f"size {normalized} {cohort.size_unit} is outside the valid range "
                f"{low} to {high} {cohort.size_unit}"
            )
    return CohortAssessment(cohort.cohort_id, not reasons, tuple(reasons), cohort.size_unit, normalized), normalization


def _selection(cohort: Cohort, normalization: Normalization, resources: int, reg: Registry) -> PdrSelection:
    """Table rates are hours per size unit; after normalization they are hours per SFP."""
    assert cohort.constants_prefix is not None  # a selectable cohort has a table
    ids = tuple(f"{cohort.constants_prefix}.{q}" for q in ("p25", "p50", "p75"))
    vintage = reg.constant(ids[1]).extra.get("vintage_end")
    flags = ("team_over_4",) if resources > int(reg["pdr.team_class_max"]) else ()
    factor = normalization.factor
    return PdrSelection(
        status="table",
        source=cohort.source,
        p25=reg[ids[0]] * factor,
        p50=reg[ids[1]] * factor,
        p75=reg[ids[2]] * factor,
        vintage_end=vintage,
        ai_applicable=_vintage_ok(vintage, reg),
        constant_ids=ids,
        flags=flags,
        selection_log=(f"benchmark {cohort.cohort_id}: {cohort.source}, priority {cohort.priority}",),
    )


def assess_benchmarks(
    size_sfp: Decimal,
    development_type: str,
    resources: int,
    catalog: MethodCatalog,
    reg: Registry,
    requested: str | None = None,
) -> BenchmarkDecision:
    assessed = [(c, *_assess(size_sfp, development_type, c, catalog, reg)) for c in catalog.cohorts]
    assessments = tuple(a for _, a, _ in assessed)
    by_id = {c.cohort_id: (c, a, n) for c, a, n in assessed}

    def decide(cohort: Cohort, normalization: Normalization) -> BenchmarkDecision:
        return BenchmarkDecision(
            status="table", selected=cohort.cohort_id,
            selection=_selection(cohort, normalization, resources, reg),
            normalization=normalization, assessments=assessments,
            reason=f"{cohort.cohort_id} applies to {size_sfp} SFP ({development_type})",
        )

    def refuse(reason: str) -> BenchmarkDecision:
        return BenchmarkDecision("needs_review", None, None, None, assessments, reason)

    if requested is not None:
        if requested not in by_id:
            return refuse(f"benchmark {requested} is not applicable: it is not in the catalog")
        cohort, assessment, normalization = by_id[requested]
        if not assessment.eligible:
            return refuse(f"benchmark {requested} is not applicable: {'; '.join(assessment.reasons)}")
        assert normalization is not None
        return decide(cohort, normalization)
    if size_sfp > reg["pdr.t7.valid_max"]:
        return refuse("S above 4,200 SFP: split the scope into releases")
    eligible = [(c, n) for c, a, n in assessed if a.eligible]
    if eligible:
        cohort, normalization = min(eligible, key=lambda pair: pair[0].priority)
        assert normalization is not None
        return decide(cohort, normalization)
    return BenchmarkDecision(
        "owner_judgment", None, None, None, assessments,
        f"no applicable benchmark covers {size_sfp} SFP ({development_type}); estimate this scope with a "
        "bottom_up, analogy or expert_judgment package (MET-04)",
    )
