"""Project Delivery Rate selection, valid ranges, small work and banded interpolation (6.4.1-6.4.2, 6.4.6)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, get_args

from app.estimation.engine.errors import EstimationError
from app.estimation.engine.schemas import DevelopmentType
from app.estimation.registry import Registry

BANDS = ("s", "m1", "m2", "l")
BANDED_TABLES = ("java2021", "dotnet2021")
DEVELOPMENT_TYPES: tuple[str, ...] = get_args(DevelopmentType)


@dataclass(frozen=True)
class MeasuredPdr:
    """Hoyack's own normalised Level-1 PDR (13.3); rule 1 once n >= 10 comparable releases exist."""

    p25: Decimal
    p50: Decimal
    p75: Decimal
    n: int
    size_min: Decimal
    size_max: Decimal
    development_type: str
    ai_tooling: bool


@dataclass(frozen=True)
class PdrSelection:
    """The selected PDR row, or why none applies.

    ``constant_ids`` lists the PDR table ids only: the registry ids of the P25/P50/P75 row that was
    selected, empty for a Hoyack-measured rate and for owner_judgment / needs_review. It is not the
    set of constants the selection read (valid ranges, team class, vintage cutoff are not listed).
    """

    status: Literal["table", "owner_judgment", "needs_review"]
    source: str
    p25: Decimal | None = None
    p50: Decimal | None = None
    p75: Decimal | None = None
    vintage_end: int | None = None
    ai_applicable: bool = False
    constant_ids: tuple[str, ...] = ()       # PDR table ids only (see the class docstring)
    flags: tuple[str, ...] = ()
    reference_hours: Decimal | None = None
    reason: str = ""
    selection_log: tuple[str, ...] = field(default_factory=tuple)


def _vintage_ok(vintage_end: int | None, reg: Registry) -> bool:
    return vintage_end is not None and Decimal(vintage_end) < reg["ai.vintage_cutoff_year"]


def _table(reg: Registry, prefix: str, source: str, flags: tuple[str, ...], log: list[str]) -> PdrSelection:
    ids = tuple(f"{prefix}.{q}" for q in ("p25", "p50", "p75"))
    vintage = reg.constant(ids[1]).extra.get("vintage_end")
    return PdrSelection(
        status="table",
        source=source,
        p25=reg[ids[0]],
        p50=reg[ids[1]],
        p75=reg[ids[2]],
        vintage_end=vintage,
        ai_applicable=_vintage_ok(vintage, reg),
        constant_ids=ids,
        flags=flags,
        selection_log=tuple(log),
    )


def select_pdr(
    size: Decimal,
    development_type: str,
    resources: int,
    reg: Registry,
    measured: MeasuredPdr | None = None,
    ai_tooling: bool = True,
) -> PdrSelection:
    """First match wins: Hoyack measured, then the ISBSG published tables (rule 2 needs a data licence).
    An unknown development type raises EstimationError at any size, before any rule is tried."""
    if development_type not in DEVELOPMENT_TYPES:
        raise EstimationError(f"unknown development type {development_type!r}; expected one of {DEVELOPMENT_TYPES}")
    flags = ("team_over_4",) if resources > int(reg["pdr.team_class_max"]) else ()
    log: list[str] = []
    if measured is not None:
        if (
            measured.n >= int(reg["pdr.n_min"])
            and measured.development_type == development_type
            and measured.ai_tooling == ai_tooling
            and measured.size_min <= size <= measured.size_max
        ):
            log.append(f"rule 1: Hoyack measured, n={measured.n}")
            return PdrSelection(
                status="table", source="hoyack_measured", p25=measured.p25, p50=measured.p50, p75=measured.p75,
                ai_applicable=False, flags=flags, selection_log=tuple(log),
            )
        log.append("rule 1 skipped: measured set not comparable or size outside its range")
    reference = size * reg["pdr.t7.team_1_4.p50"]
    if size > reg["pdr.t7.valid_max"]:
        return PdrSelection(status="needs_review", source="", flags=flags, reason="S above 4,200 SFP: split the scope into releases", selection_log=tuple(log))
    if development_type == "new_development":
        if size >= reg["pdr.t7.valid_min"]:
            log.append("rule 3: ISBSG SAR 2010 Table 7, team 1-4 (row held at 1-4, K-TEAM)")
            return _table(reg, "pdr.t7.team_1_4", "isbsg_sar2010_t7", flags, log)
        return PdrSelection(status="owner_judgment", source="", flags=flags, reference_hours=reference,
                            reason="S below 25 SFP: no published table covers it (6.4.6)", selection_log=tuple(log))
    # enhancement (the only other type, validated above)
    if reg["pdr.enh2022.valid_min"] <= size < reg["pdr.enh2022.valid_max"]:
        log.append("rule 3: ISBSG short paper 2022-07, Java enhancement")
        return _table(reg, "pdr.enh2022", "isbsg_enh2022", flags, log)
    if size >= reg["pdr.enh2022.valid_max"]:
        log.append("rule 3: ISBSG presentation 2021-06-01, Java enhancement")
        return _table(reg, "pdr.enh2021", "isbsg_enh2021", flags, log)
    return PdrSelection(status="owner_judgment", source="", flags=flags, reference_hours=reference,
                        reason="enhancement below 10 SFP: no published table covers it (6.4.6)", selection_log=tuple(log))


def banded_pdr(table: str, size: Decimal, reg: Registry) -> Decimal:
    """ln PDR linear in ln S between the geometric midpoints of adjacent ISBSG bands,
    held flat outside the outermost midpoints (K-INTERP)."""
    if table not in BANDED_TABLES:
        raise ValueError(f"unknown banded table {table!r}")
    points = [
        ((reg[f"band.{b}.low"].ln() + reg[f"band.{b}.high"].ln()) / 2, reg[f"pdr.{table}.{b}.p50"].ln())
        for b in BANDS
    ]
    ln_size = size.ln()
    if ln_size <= points[0][0]:
        return points[0][1].exp()
    if ln_size >= points[-1][0]:
        return points[-1][1].exp()
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= ln_size <= x1:
            t = (ln_size - x0) / (x1 - x0)
            return (y0 * (1 - t) + y1 * t).exp()
    raise AssertionError("unreachable: size lies between the outermost midpoints")
