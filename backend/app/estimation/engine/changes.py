"""Options, strikes and change-order hours (planning-suite spec 9.2-9.3)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from app.estimation.engine.activities import AI_ACTIVITIES, activities_in_scope, phase_ratios
from app.estimation.engine.estimate import Estimate, EstimateOptions, build_estimate, require_percentile
from app.estimation.engine.pdr import select_pdr
from app.estimation.engine.schemas import FunctionList, ItemClassification, Requirement
from app.estimation.engine.uncertainty import multiplier
from app.estimation.registry import Registry


@dataclass(frozen=True)
class ScopeVariant:
    base: Estimate
    variant: Estimate
    delta_hours: Decimal          # displayed priced-percentile hours, variant minus base
    crosses_table_range: bool     # the variant's size would select a different table or fall outside it


def _extend(accepted: tuple[str, ...], requested: tuple[str, ...]) -> tuple[str, ...]:
    """The base's accepted R-ids followed by the requested ones, each once, in first-seen order."""
    return tuple(dict.fromkeys((*accepted, *requested)))


def scope_variant(
    requirements: list[Requirement],
    function_list: FunctionList,
    classifications: list[ItemClassification],
    reg: Registry,
    options: EstimateOptions,
    percentile: int,
    include_optional: tuple[str, ...] = (),
    strike: tuple[str, ...] = (),
) -> ScopeVariant:
    """Price an option or a strike by re-running 6.4-6.9 with the item set changed.

    The base is built from ``options`` as given, including options it has already accepted and
    requirements it has already struck; the variant adds ``include_optional`` and ``strike`` to
    those. The PDR selection is held at the base scope's (9.2: "S and the PDR selection use base
    scope only"), so the variant's hours use the base's PDR even when its own size would select
    another table or none (``crosses_table_range``). ``variant.size`` is the variant's own S, not
    the base's; it is reported, never used to select the PDR. ``percentile`` must be one of
    ``options.percentiles``; an unknown or withdrawn R-id raises EstimationError.

    An owner milestone grouping (9.1) covers the base's priced R-ids, so it cannot cover the
    variant's changed set: the variant is built with the rule's grouping (milestone_groups=None).
    An owner milestone plan (WS6) is dropped for the same reason: it is resolved against the base's
    priced R-ids (milestone_plan=None). The delta is unaffected, because it uses only
    displayed[p].total, which is the exact total rounded half-up before any milestone split (6.9)
    and so does not depend on the grouping or the plan."""
    require_percentile(percentile, options.percentiles)
    base = build_estimate(requirements, function_list, classifications, reg, options)
    variant_options = replace(
        options,
        include_optional=_extend(options.include_optional, include_optional),
        strike=_extend(options.strike, strike),
        milestone_groups=None,
        milestone_plan=None,
    )
    variant = build_estimate(requirements, function_list, classifications, reg, variant_options, pdr_override=base.pdr)
    natural = select_pdr(variant.size, options.development_type, options.resources, reg, options.measured)
    crosses = natural.status != "table" or natural.source != base.pdr.source
    delta = variant.displayed[percentile].total - base.displayed[percentile].total
    return ScopeVariant(base, variant, delta, crosses)


def change_order_hours(
    sfp_change: Decimal,
    pdr_frozen: Decimal,
    development_type: str,
    activities_excluded: tuple[str, ...],
    r_item: Decimal,
    state: str,
    percentile: int,
    reg: Registry,
) -> Decimal:
    """9.3 item 1: SFP_change x PDR x (sum_A r_a - r_item x sum_{A and SDB} r_a) / sum r x m, m = H_p / B."""
    ratios = phase_ratios(development_type, reg)
    in_scope = activities_in_scope(activities_excluded)
    kept = sum((ratios[a] for a in in_scope), Decimal(0))
    ai_part = sum((ratios[a] for a in in_scope if a in AI_ACTIVITIES), Decimal(0))
    total = sum(ratios.values(), Decimal(0))
    return sfp_change * pdr_frozen * (kept - r_item * ai_part) / total * multiplier(state, percentile, reg)
