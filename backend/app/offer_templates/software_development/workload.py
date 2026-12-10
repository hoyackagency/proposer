"""Software development workload estimate and cost keys: labor hours and labor cost per activity (design record 5.4)."""
from decimal import Decimal, InvalidOperation, Overflow

from app.offer_templates.contracts import (
    CostRef,
    CostSnapshot,
    QuoteRequest,
    WorkloadLine,
    WorkloadResult,
)
from app.offer_templates.shared import RuleError
from app.offer_templates.shared.quantities import UnknownQuantity, resolve_quantity
from app.offer_templates.shared.rounding import CALC_CONTEXT, round_money
from app.offer_templates.software_development.choices import resolve_choices
from app.offer_templates.software_development.config import SoftwareDevelopmentConfig
from app.offer_templates.software_development.evidence import assessment_first
from app.offer_templates.software_development.planning import (
    assessment_plan,
    price_planning,
)
from app.services.pricing.money import _plain

# Planning hours do not depend on the rate; price_planning only needs a positive one to run. Only hours are read from
# its result, so this placeholder never reaches a price.
_HOURS_ONLY_RATE = Decimal(1)
_ZERO = Decimal(0)


class _Incomplete(Exception):
    """The quote cannot be sized yet (an unknown required quantity, or an invalid input); its workload is empty."""


def cost_keys(config: SoftwareDevelopmentConfig) -> list[CostRef]:
    """One labor-role cost per distinct labor role the rate role, capacity blocks and time and materials use."""
    labor = {r.key: r.labor_role for r in config.roles}
    used = {labor[config.planning.rate_role]}
    used.update(labor[b.role] for b in config.capacity_blocks)
    used.update(labor[t.role] for t in config.time_and_materials)
    return [CostRef(f"role:{role}", "labor_role", role) for role in sorted(used)]


def _add(left: Decimal, right: Decimal) -> Decimal:
    return _plain(CALC_CONTEXT.add(left, right))


def _scope(request: QuoteRequest, config: SoftwareDevelopmentConfig) -> dict[str, Decimal]:
    """Known driver values. An unknown driver is left out (planning then refuses what needs it); a flag must be 0 or 1."""
    scope: dict[str, Decimal] = {}
    for driver in config.drivers:
        try:
            value = resolve_quantity(driver.key, request.quantities)
        except UnknownQuantity:
            continue
        except RuleError as error:
            raise _Incomplete from error
        if driver.kind == "flag" and value not in (_ZERO, Decimal(1)):
            raise _Incomplete
        scope[driver.key] = value
    return scope


def _driver_hours(scope: dict[str, Decimal], config: SoftwareDevelopmentConfig, key: str) -> Decimal | None:
    """The hours a selected line's driver gives, or None when it is unknown and optional. Unknown and required: incomplete."""
    if key in scope:
        return scope[key]
    if next(d for d in config.drivers if d.key == key).required:
        raise _Incomplete
    return None


def _empty() -> WorkloadResult:
    return WorkloadResult(lines=[], monthly_hours=_ZERO, one_time_hours=_ZERO, hours_by_role={}, hours_by_category={})


def estimate_workload(request: QuoteRequest, config: SoftwareDevelopmentConfig, costs: CostSnapshot) -> WorkloadResult:
    """Never raises: a quote that is incomplete or has an invalid choice has no workload."""
    choices = resolve_choices(request, config)
    if not choices.ok:
        return _empty()
    labor = {r.key: r.labor_role for r in config.roles}
    rows: list[tuple[str, str, str, str, Decimal]] = []  # activity key, labor role, category, cadence, hours
    try:
        scope = _scope(request, config)
        first_only = assessment_first(config, choices.kind, request.quantities)
        # the same items the quote priced: an assessment item whose driver is unknown is dropped from both
        only_items = assessment_plan(config, scope, choices.kind)[0] if first_only else None
        price = price_planning(
            config.planning, scope, kind=choices.kind, tier=config.assessment.tier if first_only else choices.tier,
            billing=choices.billing, rate=_HOURS_ONLY_RATE, only_items=only_items)
        rate_role = labor[config.planning.rate_role]
        rows += [(f"planning:{line.key}", rate_role, line.group, "one_time", line.hours) for line in price.lines]
        if price.review_hours:
            rows.append(("planning:review", rate_role, "review", "one_time", price.review_hours))
        if not first_only:  # an assessment-first quote carries assessment items only: no blocks, no time and materials
            selected = set(request.selected_optional)
            for block in config.capacity_blocks:
                if block.key not in selected:
                    continue
                hours = block.included_hours or _ZERO
                if block.expected_hours_driver is not None:
                    expected = _driver_hours(scope, config, block.expected_hours_driver)
                    if expected is not None and expected > hours:
                        hours = expected
                rows.append((f"block:{block.key}", labor[block.role], "capacity", "monthly", hours))
            for tm in config.time_and_materials:
                if tm.key in selected:
                    hours = _driver_hours(scope, config, tm.hours_driver)
                    if hours is not None:
                        rows.append((f"tm:{tm.key}", labor[tm.role], "time_and_materials", "monthly", hours))
    except (_Incomplete, RuleError, InvalidOperation, Overflow):
        return _empty()

    lines: list[WorkloadLine] = []
    monthly = one_time = _ZERO
    by_role: dict[str, Decimal] = {}
    by_category: dict[str, Decimal] = {}
    for key, role, category, cadence, hours in rows:
        entry = costs.entries.get(f"role:{role}")
        hourly = None if entry is None else entry.unit_cost
        cost = None
        if hourly is not None:
            try:
                cost = round_money(_plain(CALC_CONTEXT.multiply(hours, hourly)))
            except (RuleError, InvalidOperation, Overflow):
                cost = None
        lines.append(WorkloadLine(activity_key=key, role_key=role, category=category, cadence=cadence, hours=hours,
                                  hourly_cost=hourly, cost=cost, covered_by="package"))
        if cadence == "monthly":
            monthly = _add(monthly, hours)
        else:
            one_time = _add(one_time, hours)
        by_role[role] = _add(by_role.get(role, _ZERO), hours)
        by_category[category] = _add(by_category.get(category, _ZERO), hours)
    return WorkloadResult(lines=lines, monthly_hours=monthly, one_time_hours=one_time, hours_by_role=by_role, hours_by_category=by_category)
