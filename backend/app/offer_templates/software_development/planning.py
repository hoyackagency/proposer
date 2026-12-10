"""Planning fee engine: a Decimal port of the legacy planning calculator, driven by the catalog configuration.

The catalog items, the quantity rules and the tier rules come from `PlanningCatalog`; nothing here names an item.
"""
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Literal

from app.offer_templates.shared import RuleError
from app.offer_templates.shared.rounding import OUT_OF_RANGE, divide, round_money
from app.offer_templates.software_development.config import (
    BillingMode,
    EngagementKind,
    Once,
    PerDriver,
    PlanningCatalog,
    PlanningItem,
    PlanningTier,
)

Scope = dict[str, Decimal]  # driver key -> known value; flags are 0 or 1
CENT = Decimal("0.01")


@dataclass(frozen=True)
class PlanningLine:
    key: str
    label: str
    group: str
    quantity: Decimal
    unit: str
    hours: Decimal


@dataclass(frozen=True)
class PlanningPrice:
    lines: list[PlanningLine]
    subtotal_hours: Decimal
    review_hours: Decimal
    raw_hours: Decimal
    tier: PlanningTier
    tier_source: Literal["requested", "calculator"]
    billed_hours: int
    fee: Decimal
    sprints: Decimal
    timeline_weeks: int
    outside_historical_band: bool


def item_drivers(item: PlanningItem, values: Scope, kind: EngagementKind,
                 tier: PlanningTier | None) -> tuple[set[str], set[str]]:
    """(drivers the item uses that are known, drivers it needs that are unknown). Not applicable: two empty sets.
    With the tier left to the calculator, an item omitted at some tier is still treated as applicable."""
    if kind not in item.kinds or (tier is not None and tier in item.omit_tiers):
        return set(), set()
    used = {f for f in item.when if f in values}
    missing = {f for f in item.when if f not in values}
    if any(values[f] != Decimal(1) for f in used):
        return used, set()  # a flag switched the item off: it needs nothing else
    if missing or isinstance(item.quantity, Once):
        return used, missing
    driver = item.quantity.driver
    return (used | {driver}, set()) if driver in values else (used, {driver})


def assessment_plan(config, values: Scope, kind: EngagementKind) -> tuple[list[str], set[str]]:
    """The assessment items an assessment-first quote prices, and the drivers they use: the configured assessment items
    at the assessment tier, dropping any whose driver is unknown. The quote and its workload both take this list."""
    keys: list[str] = []
    used: set[str] = set()
    for item in config.planning.items:
        if item.key in config.assessment.items:
            item_used, missing = item_drivers(item, values, kind, config.assessment.tier)
            if not missing:
                keys.append(item.key)
                used |= item_used
    return keys, used


def _round2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _ceil(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def _driver(scope: Scope, key: str) -> Decimal:
    if key not in scope:
        raise RuleError("quantity_unknown", f"The scope has no value for {key}.")
    return scope[key]


def item_quantity(item: PlanningItem, scope: Scope, kind: EngagementKind, tier: PlanningTier) -> Decimal | None:
    """The driving count for an item, or None when the item does not apply."""
    if kind not in item.kinds or tier in item.omit_tiers:
        return None
    if any(_driver(scope, flag) != 1 for flag in item.when):
        return None
    rule = item.quantity
    if isinstance(rule, Once):
        return Decimal(1)
    value = _driver(scope, rule.driver)
    if isinstance(rule, PerDriver):
        if value == 0 and rule.omit_when_zero:
            return None
        return divide(value, rule.divisor)
    return Decimal(_ceil(divide(max(Decimal(0), value - rule.threshold), rule.block_size)))


def _validate(scope: Scope, kind: EngagementKind) -> None:
    for key, value in scope.items():
        if not value.is_finite():
            raise RuleError("number_out_of_range", OUT_OF_RANGE)
        if value < 0:
            raise RuleError("scope_incoherent", f"{key} must not be negative.")

    def has(key: str) -> bool:
        return key in scope

    def on(key: str) -> bool:
        return scope.get(key, Decimal(0)) != 0

    if has("functional_areas") and scope["functional_areas"] < 1:
        raise RuleError("scope_incoherent", "functional_areas must be at least 1.")
    if on("prototype") and has("ux_views") and scope["ux_views"] < 1:
        raise RuleError("scope_incoherent", "A prototype needs at least one UX view.")
    if has("ux_views") and scope["ux_views"] > 0 and has("has_ux") and not on("has_ux"):
        raise RuleError("scope_incoherent", "UX views need has_ux.")
    if kind == "audit":
        if has("repos_or_locations") and scope["repos_or_locations"] < 1:
            raise RuleError("scope_incoherent", "An audit needs at least one repository or location.")
        if on("ux_views") or on("prototype"):
            raise RuleError("scope_incoherent", "An audit carries no UX views and no prototype.")


def _ceil_to(value: Decimal, step: int) -> int:
    return _ceil(divide(value, Decimal(step))) * step


def _billed_hours(catalog: PlanningCatalog, tier: PlanningTier, raw: Decimal, billing: BillingMode) -> int:
    rules = catalog.rules
    if billing == "actual_hours":
        return max(1, _ceil(raw))
    if tier == "poc":
        return max(rules.poc_floor_hours, _ceil_to(raw, rules.day_hours))
    if tier == "sprint":
        return rules.sprint_hours if raw <= rules.sprint_hours else _ceil_to(raw, rules.sprint_hours // 2)
    return max(rules.sprint_hours, _ceil_to(raw, rules.sprint_hours))


def _lines(items: list[PlanningItem], scope: Scope, kind: EngagementKind, tier: PlanningTier, scale: Decimal) -> list[PlanningLine]:
    lines = []
    for item in items:
        quantity = item_quantity(item, scope, kind, tier)
        if quantity is not None:
            hours = _round2((item.fixed_hours + item.unit_hours * quantity) * scale)
            lines.append(PlanningLine(item.key, item.label, item.group, quantity, item.unit, hours))
    return lines


def _totals(lines: list[PlanningLine], review_pct: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    subtotal = _round2(sum((line.hours for line in lines), Decimal(0)))
    review = _round2(subtotal * review_pct)
    return subtotal, review, _round2(subtotal + review)


def price_planning(
    catalog: PlanningCatalog, scope: Scope, *, kind: EngagementKind, tier: PlanningTier | None,
    billing: BillingMode, rate: Decimal, only_items: list[str] | None = None,
) -> PlanningPrice:
    """Turn counts into billed hours and a fixed fee. Refuses (RuleError) rather than guess."""
    rules = catalog.rules
    if not rate.is_finite() or rate <= 0:
        raise RuleError("number_out_of_range", "The planning rate must be above zero.")
    _validate(scope, kind)
    items = [i for i in catalog.items if only_items is None or i.key in only_items]
    scale = divide(rules.calibration_efficiency_factor, rules.efficiency_factor)

    # An explicit tier wins. Otherwise decide from the hours that do not depend on the tier.
    _, _, base_raw = _totals(_lines(items, scope, kind, "poc", scale), rules.review_iteration_pct)
    if tier is not None:
        chosen, source = tier, "requested"
    elif kind == "audit":
        chosen, source = ("sprint" if base_raw >= rules.audit_sprint_threshold_hours else "poc"), "calculator"
    else:
        chosen, source = "sprint", "calculator"

    lines = _lines(items, scope, kind, chosen, scale)
    subtotal, review, raw = _totals(lines, rules.review_iteration_pct)
    if source == "calculator" and chosen == "sprint" and raw > rules.program_threshold_hours:
        chosen = "program"

    billed = _billed_hours(catalog, chosen, raw, billing)
    if billed > rules.max_hours:
        raise RuleError("planning_over_ceiling", "The planning scope is above the hour ceiling; a plan that large is scoped by a person.")
    fee = round_money(Decimal(billed) * rate)
    half_sprint = Decimal(rules.sprint_hours) / 2
    weeks = _ceil(Decimal(billed) / half_sprint)
    timeline_weeks = max(1, weeks) if billing == "actual_hours" else (1 if chosen == "poc" else weeks)
    low, high = rules.historical_fee_band_low, rules.historical_fee_band_high
    outside = (low is not None and fee < low) or (high is not None and fee > high)
    return PlanningPrice(
        lines=lines, subtotal_hours=subtotal, review_hours=review, raw_hours=raw, tier=chosen, tier_source=source,
        billed_hours=billed, fee=fee, sprints=_round2(divide(Decimal(billed), Decimal(rules.sprint_hours))),
        timeline_weeks=timeline_weeks, outside_historical_band=outside)
