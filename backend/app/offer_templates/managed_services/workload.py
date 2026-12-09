"""Managed Services workload estimate (design record 5.4): labor hours and labor cost per activity."""
from decimal import Decimal, InvalidOperation, Overflow

from app.offer_templates.contracts import CostSnapshot, QuoteRequest, WorkloadLine, WorkloadResult
from app.offer_templates.managed_services.config import (
    AllocatedFte,
    FixedHours,
    LaborActivity,
    ManagedServicesConfig,
    PerUnit,
    Scheduled,
    TicketRate,
)
from app.offer_templates.shared import RuleError
from app.offer_templates.shared.quantities import UnknownQuantity, resolve_quantity
from app.offer_templates.shared.rounding import CALC_CONTEXT, divide, round_money
from app.services.pricing.money import _plain

_MINUTES_PER_HOUR = Decimal(60)


def _times(*factors: Decimal) -> Decimal:
    total = factors[0]
    for factor in factors[1:]:
        total = CALC_CONTEXT.multiply(total, factor)
    return _plain(total)


def _hours(activity: LaborActivity, request: QuoteRequest) -> Decimal | None:
    """Unrounded hours, or None when a method number is missing. Raises UnknownQuantity or RuleError."""
    method = activity.method
    if isinstance(method, FixedHours):
        return method.hours
    if isinstance(method, Scheduled):
        return None if method.occurrences is None or method.hours_each is None else _times(method.occurrences, method.hours_each)
    if isinstance(method, AllocatedFte):
        return None if method.fte is None or method.hours_per_fte is None else _times(method.fte, method.hours_per_fte)
    if isinstance(method, PerUnit):
        if method.hours_per_unit is None:
            return None
        return _times(resolve_quantity(method.driver, request.quantities), method.hours_per_unit)
    if isinstance(method, TicketRate):
        if method.tickets_per_unit is None or method.minutes_per_ticket is None:
            return None
        quantity = resolve_quantity(method.driver, request.quantities)
        return divide(_times(quantity, method.tickets_per_unit, method.minutes_per_ticket), _MINUTES_PER_HOUR)
    return None


def _complexity_map(request: QuoteRequest, config: ManagedServicesConfig) -> dict[str, list[Decimal]]:
    """Built once per quote: activity key -> the multipliers of the chosen factors that name it."""
    chosen = set(request.complexity)
    out: dict[str, list[Decimal]] = {}
    for f in config.complexity_factors:
        if f.key in chosen and f.multiplier is not None:  # None: the quote has already refused it (complexity_not_configured)
            for key in set(f.activities):
                out.setdefault(key, []).append(f.multiplier)
    return out


def _complexity(factors: list[Decimal], config: ManagedServicesConfig) -> Decimal:
    """The product of the factors, held to the cap (a cap below one is ignored here; validation reports it)."""
    if not factors:
        return Decimal(1)
    product = _times(*factors)
    cap = config.policies.max_complexity_multiplier
    return min(product, cap) if cap is not None and cap >= 1 else product


def _plus(totals: dict[str, Decimal], key: str, hours: Decimal) -> Decimal:
    return _plain(CALC_CONTEXT.add(totals.get(key, Decimal(0)), hours))


def estimate_workload(request: QuoteRequest, config: ManagedServicesConfig, costs: CostSnapshot) -> WorkloadResult:
    """Never raises: an activity with an unknown or refused quantity, or an unset number, has no line."""
    quoted = {component.key for component in config.in_quote(request.selected_optional)}
    lines: list[WorkloadLine] = []
    monthly = Decimal(0)
    one_time = Decimal(0)
    by_role: dict[str, Decimal] = {}
    by_category: dict[str, Decimal] = {}
    by_activity = _complexity_map(request, config)
    for activity in config.activities:
        if activity.requires_component is not None and activity.requires_component not in quoted:
            continue
        if activity.covered_by != "package" and activity.covered_by not in quoted:
            continue
        try:
            hours = _hours(activity, request)
            if hours is None:
                continue
            multiplier = _complexity(by_activity.get(activity.key, []), config)
            if multiplier != 1:
                hours = _times(hours, multiplier)
            # the running totals are worked out before anything is kept: a total the context cannot hold drops the
            # activity (the quote reports it as number_out_of_range) instead of raising
            if activity.cadence == "monthly":
                monthly_next, one_time_next = _plain(CALC_CONTEXT.add(monthly, hours)), one_time
            else:
                monthly_next, one_time_next = monthly, _plain(CALC_CONTEXT.add(one_time, hours))
            role_next = _plus(by_role, activity.role_key, hours)
            category_next = _plus(by_category, activity.category, hours)
        except (UnknownQuantity, RuleError, InvalidOperation, Overflow):
            continue
        entry = costs.entries.get(f"role:{activity.role_key}")
        hourly = None if entry is None else entry.unit_cost
        cost = None
        if hourly is not None:
            try:
                cost = round_money(_times(hours, hourly))
            except (RuleError, InvalidOperation, Overflow):
                cost = None
        lines.append(
            WorkloadLine(
                activity_key=activity.key, role_key=activity.role_key, category=activity.category,
                cadence=activity.cadence, hours=hours, hourly_cost=hourly, cost=cost, covered_by=activity.covered_by,
                complexity_multiplier=multiplier,
            )
        )
        monthly, one_time = monthly_next, one_time_next
        by_role[activity.role_key], by_category[activity.category] = role_next, category_next
    return WorkloadResult(
        lines=lines, monthly_hours=monthly, one_time_hours=one_time, hours_by_role=by_role, hours_by_category=by_category
    )
