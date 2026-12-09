"""Managed Services risk scenarios (design record 5.4): what a changed workload, quantity or discount does to the margin.

`evaluate_risk` never raises. A scenario that cannot be priced is an Issue on that scenario. Issue messages name fields,
never a cost, margin or other figure.
"""

from decimal import Decimal, InvalidOperation, Overflow

from app.offer_templates.contracts import (
    CostSnapshot,
    Issue,
    QuoteRequest,
    QuoteResult,
    RiskResult,
    Scenario,
    ScenarioResult,
)
from app.offer_templates.managed_services.config import ManagedServicesConfig
from app.offer_templates.managed_services.quote import calculate_quote
from app.offer_templates.managed_services.validation import _issue
from app.offer_templates.shared import RuleError
from app.offer_templates.shared.margins import margin_of
from app.offer_templates.shared.rounding import CALC_CONTEXT, OUT_OF_RANGE, divide, round_money
from app.services.pricing.money import _plain

RISK_ISSUE_CODES = ("invalid_scenario", "margin_below_floor", "scenario_loss", "scenario_not_configured")

_ZERO = Decimal(0)


def _labor(quote: QuoteResult) -> tuple[Decimal | None, Decimal]:
    """Monthly labor cost (None when a line has no cost) and hours, over the workload lines whose covering line is quoted."""
    quoted = {line.key for line in quote.lines}
    covered = [line for line in quote.workload.lines if line.cadence == "monthly" and line.covered_by in quoted]
    hours = _plain(sum((line.hours for line in covered), _ZERO))
    if any(line.cost is None for line in covered):
        return None, hours
    return _plain(sum((line.cost for line in covered), _ZERO)), hours  # type: ignore[arg-type]


def _quote_for(quote: QuoteResult, request: QuoteRequest, config: ManagedServicesConfig, costs: CostSnapshot, scenario: Scenario) -> QuoteResult:
    if not scenario.quantities and scenario.discount_percent is None:
        return quote
    update: dict = {}
    if scenario.quantities:
        update["quantities"] = {**request.quantities, **scenario.quantities}
    if scenario.discount_percent is not None:
        update["discount_percent"] = scenario.discount_percent
    return calculate_quote(request.model_copy(update=update), config, costs)


def _scenario(index: int, scenario: Scenario, quote: QuoteResult, request: QuoteRequest, config: ManagedServicesConfig,
              costs: CostSnapshot) -> ScenarioResult:
    path = f"scenarios/{index}"
    used = _quote_for(quote, request, config, costs, scenario)
    if used.state in ("invalid", "needs_input"):  # no lines were priced: carry the quote's issues, never a silent zero
        return ScenarioResult(name=scenario.name, recurring_monthly_revenue=_ZERO, recurring_monthly_cost=_ZERO,
                              blended_margin=None, issues=list(used.issues))
    issues: list[Issue] = []
    if used is not quote:  # the rerun's approvals (a discount above the maximum, a floor it cannot check) stay visible
        issues += [i for i in used.issues if i.severity == "approval_required" and i.code != "margin_below_floor"]
    labor, hours = _labor(used)
    hours_in, multiplier = scenario.monthly_labor_hours, scenario.labor_hours_multiplier
    problem = ""
    if hours_in is not None and multiplier is not None:
        problem = "Set either monthly_labor_hours or labor_hours_multiplier, not both."
    elif (hours_in is not None and hours_in < 0) or (multiplier is not None and multiplier < 0):
        problem = "A labor change cannot be negative."
    elif hours_in is not None and (hours == 0 or labor is None):
        problem = "The quote has no known monthly labor cost to scale to these hours."
    elif multiplier is not None and labor is None:
        problem = "The quote has no known monthly labor cost to scale."
    if problem:
        issues.append(_issue(path, "invalid_scenario", problem, "Correct the scenario's labor inputs."))
    revenue = _plain(CALC_CONTEXT.add(used.totals.recurring_monthly, used.totals.usage_estimate_monthly))
    cost = used.internal.recurring_monthly_cost
    unknown = any(line.cost is None for line in used.lines if line.billing != "one_time")
    if unknown:  # a cost is not known: the figures are the quote's own and no margin test can be made
        return ScenarioResult(name=scenario.name, recurring_monthly_revenue=revenue, recurring_monthly_cost=cost,
                              blended_margin=None, issues=issues)
    if not problem and labor is not None and (hours_in is not None or multiplier is not None):
        if hours_in is not None:
            new_labor = round_money(divide(_plain(CALC_CONTEXT.multiply(hours_in, labor)), hours))
        else:
            new_labor = round_money(_plain(CALC_CONTEXT.multiply(labor, multiplier)))  # type: ignore[arg-type]
        cost = _plain(CALC_CONTEXT.add(CALC_CONTEXT.subtract(cost, labor), new_labor))
    margin = margin_of(revenue, cost)
    floor = config.policies.margin_floor
    if margin is not None and floor is not None and margin < floor:
        issues.append(_issue(path, "margin_below_floor", "The blended margin in this scenario is below the offering's margin floor.",
                             "Lower the labor, raise the price, or have the scenario approved.", "approval_required"))
    if cost > revenue:
        issues.append(_issue(path, "scenario_loss", "This scenario costs more than it earns each month.",
                             "Raise the price or reduce the labor.", "warning"))
    return ScenarioResult(name=scenario.name, recurring_monthly_revenue=revenue, recurring_monthly_cost=cost,
                          blended_margin=margin, issues=issues)


def evaluate_risk(quote: QuoteResult, request: QuoteRequest, config: ManagedServicesConfig, costs: CostSnapshot,
                  scenarios: list[Scenario]) -> RiskResult:
    results: list[ScenarioResult] = []
    unset: set[int] = set()
    if not scenarios:  # a request that sends none runs the offering's own defaults
        scenarios = [Scenario(name=d.name, labor_hours_multiplier=d.labor_hours_multiplier) for d in config.policies.default_scenarios]
        unset = {i for i, d in enumerate(config.policies.default_scenarios) if d.labor_hours_multiplier is None}
    for index, scenario in enumerate(scenarios):
        if index in unset:
            results.append(ScenarioResult(
                name=scenario.name, recurring_monthly_revenue=_ZERO, recurring_monthly_cost=_ZERO, blended_margin=None,
                issues=[_issue(f"scenarios/{index}", "scenario_not_configured",
                               "This default scenario has no labor hours multiplier set.",
                               "Set the default scenario's labor hours multiplier in the offering's policies.", "warning")]))
            continue
        try:
            results.append(_scenario(index, scenario, quote, request, config, costs))
        except (RuleError, InvalidOperation, Overflow):
            results.append(ScenarioResult(
                name=scenario.name, recurring_monthly_revenue=_ZERO, recurring_monthly_cost=_ZERO, blended_margin=None,
                issues=[_issue(f"scenarios/{index}", "number_out_of_range", OUT_OF_RANGE, "Reduce the scenario's numbers.")]))
    return RiskResult(scenarios=results, break_even_monthly_labor_hours=quote.internal.break_even_monthly_labor_hours, issues=[])
