"""Software development risk scenarios (design record 5.4): what a changed workload, quantity or discount does to the margin.

`evaluate_risk` never raises. A scenario that cannot be priced is an Issue on that scenario. Prices are fixed under a
labor change; only costs move. Issue messages name fields, never a cost, margin or other figure.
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
from app.offer_templates.managed_services.validation import _issue
from app.offer_templates.shared import RuleError
from app.offer_templates.shared.margins import blended_margin
from app.offer_templates.shared.rounding import (
    CALC_CONTEXT,
    OUT_OF_RANGE,
    divide,
    round_money,
)
from app.offer_templates.software_development.config import SoftwareDevelopmentConfig
from app.offer_templates.software_development.quote import calculate_quote
from app.services.pricing.money import _plain

RISK_ISSUE_CODES = ("invalid_scenario", "margin_below_floor", "scenario_loss")

_ZERO = Decimal(0)


def _quote_for(quote: QuoteResult, request: QuoteRequest, config: SoftwareDevelopmentConfig, costs: CostSnapshot,
               scenario: Scenario) -> QuoteResult:
    if not scenario.quantities and scenario.discount_percent is None:
        return quote
    update: dict = {}
    if scenario.quantities:
        update["quantities"] = {**request.quantities, **scenario.quantities}
    if scenario.discount_percent is not None:
        update["discount_percent"] = scenario.discount_percent
    return calculate_quote(request.model_copy(update=update), config, costs)


def _scaled(cost: Decimal, factor: Decimal) -> Decimal:
    return round_money(_plain(CALC_CONTEXT.multiply(cost, factor)))


def _scenario(index: int, scenario: Scenario, quote: QuoteResult, request: QuoteRequest, config: SoftwareDevelopmentConfig,
              costs: CostSnapshot) -> ScenarioResult:
    path = f"scenarios/{index}"
    used = _quote_for(quote, request, config, costs, scenario)
    if used.state in ("invalid", "needs_input"):  # nothing was priced: carry the quote's issues, never a silent zero
        return ScenarioResult(name=scenario.name, recurring_monthly_revenue=_ZERO, recurring_monthly_cost=_ZERO,
                              blended_margin=None, issues=list(used.issues))
    issues: list[Issue] = []
    if used is not quote:  # the rerun's approvals stay visible; the floor is judged on the scenario's own margin below
        issues += [i for i in used.issues if i.severity == "approval_required" and i.code != "margin_below_floor"]
    priced = [line for line in used.lines if line.included_in is None]
    blocks = [line for line in priced if line.key.startswith("block:")]
    block_hours = _plain(sum((w.hours for w in used.workload.lines if w.activity_key.startswith("block:")), _ZERO))
    hours_in, multiplier = scenario.monthly_labor_hours, scenario.labor_hours_multiplier
    problem = ""
    if hours_in is not None and multiplier is not None:
        problem = "Set either monthly_labor_hours or labor_hours_multiplier, not both."
    elif (hours_in is not None and hours_in < 0) or (multiplier is not None and multiplier < 0):
        problem = "A labor change cannot be negative."
    elif hours_in is not None and (block_hours == 0 or any(line.cost is None for line in blocks)):
        problem = "The quote has no known monthly labor cost to scale to these hours."
    elif multiplier is not None and any(line.cost is None for line in priced):
        problem = "The quote has no known labor cost to scale."
    if problem:
        issues.append(_issue(path, "invalid_scenario", problem, "Correct the scenario's labor inputs."))

    revenue = _plain(sum((line.amount for line in blocks), _ZERO))
    if any(line.cost is None for line in priced):  # a cost is not known: the quote's own figures, never a zero, and no margin test
        return ScenarioResult(name=scenario.name, recurring_monthly_revenue=revenue,
                              recurring_monthly_cost=used.internal.recurring_monthly_cost, blended_margin=None, issues=issues)
    pairs: list[tuple[Decimal, Decimal | None]] = []
    block_cost = _ZERO
    for line in priced:
        cost = line.cost
        if not problem and cost is not None:
            if multiplier is not None:
                cost = _scaled(cost, multiplier)
            elif hours_in is not None and line in blocks:
                cost = round_money(divide(_plain(CALC_CONTEXT.multiply(hours_in, cost)), block_hours))
        pairs.append((line.amount, cost))
        if line in blocks:
            block_cost = _plain(CALC_CONTEXT.add(block_cost, cost))  # type: ignore[arg-type]
    margin = blended_margin(pairs)
    floor = config.policies.margin_floor
    if margin is not None and floor is not None and margin < floor:
        issues.append(_issue(path, "margin_below_floor", "The blended margin in this scenario is below the offering's margin floor.",
                             "Lower the labor, raise the price, or have the scenario approved.", "approval_required"))
    if block_cost > revenue:
        issues.append(_issue(path, "scenario_loss", "This scenario costs more than it earns each month.",
                             "Raise the price or reduce the labor.", "warning"))
    return ScenarioResult(name=scenario.name, recurring_monthly_revenue=revenue,
                          recurring_monthly_cost=block_cost, blended_margin=margin, issues=issues)


def evaluate_risk(quote: QuoteResult, request: QuoteRequest, config: SoftwareDevelopmentConfig, costs: CostSnapshot,
                  scenarios: list[Scenario]) -> RiskResult:
    """The template has no default scenarios: an empty list returns none."""
    results: list[ScenarioResult] = []
    for index, scenario in enumerate(scenarios):
        try:
            results.append(_scenario(index, scenario, quote, request, config, costs))
        except (RuleError, InvalidOperation, Overflow):
            results.append(ScenarioResult(
                name=scenario.name, recurring_monthly_revenue=_ZERO, recurring_monthly_cost=_ZERO, blended_margin=None,
                issues=[_issue(f"scenarios/{index}", "number_out_of_range", OUT_OF_RANGE, "Reduce the scenario's numbers.")]))
    return RiskResult(scenarios=results, break_even_monthly_labor_hours=None, issues=[])
