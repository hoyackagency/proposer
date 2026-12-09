"""Managed Services quote lines and totals (design record 5.4 and 9.11).

`calculate_quote` never raises for a parsed request and configuration: a refusal of a shared rule, a missing cost or a
number too large to calculate with is an Issue. Whenever an error issue other than `quantity_unknown` exists after a
step, the result is the fail-closed one (state invalid, no lines, every total zero). Issue messages name fields and
keys, never a cost, margin or other figure.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, Overflow
from typing import Any

from app.offer_templates import ENGINE_VERSION
from app.offer_templates.contracts import (
    CostEntry,
    CostSnapshot,
    InternalEconomics,
    Issue,
    MarginSource,
    PricedLine,
    QuantityInput,
    QuoteRequest,
    QuoteResult,
    QuoteTotals,
    WorkloadResult,
    result_hash,
)
from app.offer_templates.managed_services import TEMPLATE_VERSION
from app.offer_templates.managed_services.config import (
    CatalogCost,
    Component,
    CustomerProvided,
    DriverQuantity,
    ExcessQuantity,
    FixedAmount,
    FixedCost,
    FixedRate,
    HoursBlock,
    Included,
    ManagedServicesConfig,
    Markup,
    PassThrough,
    PercentOfSubtotal,
    PooledCost,
    TargetMargin,
    UnitRates,
    _method_drivers,
    _quantity_drivers,
)
from app.offer_templates.managed_services.validation import (
    MAX_TERM_MONTHS,
    _issue,
    _order,
    charging_key,
    commitment_probe,
    exposure_of,
    graph_inputs,
    margin_for,
    size_issue,
    validate_config,
)
from app.offer_templates.managed_services.workload import estimate_workload
from app.offer_templates.shared import RuleError
from app.offer_templates.shared.allowance import overage_charge, overage_hours
from app.offer_templates.shared.adjustments import amortize, apply_discount, apply_minimum_revenue, percent_of
from app.offer_templates.shared.dependencies import validate_graph
from app.offer_templates.shared.margins import blended_margin, margin_of, price_from_margin, price_from_markup
from app.offer_templates.shared.quantities import UnknownQuantity, excess_quantity, resolve_quantity
from app.offer_templates.shared.rounding import CALC_CONTEXT, OUT_OF_RANGE, RoundingPolicy, divide, round_money
from app.offer_templates.shared.tiers import apply_minimum_units, graduated_price, volume_price
from app.services.pricing.money import _plain

QUOTE_ISSUE_CODES = ("unknown_component", "dependency_not_selected", "excluded_together", "term_invalid", "as_of_mismatch",
                     "quantity_unknown", "negative_quantity", "quantity_range_invalid", "quantity_above_last_tier",
                     "number_out_of_range", "zero_cost_price", "discount_out_of_range", "discount_exceeds_maximum",
                     "margin_below_floor", "margin_unverifiable", "uncovered_commitment", "quantity_not_confirmed", "unknown_complexity_factor",
                     "complexity_not_configured", "amortize_needs_term", "onboarding_exposure", "unknown_choice")

_ZERO = Decimal(0)
_COVERAGE_WORDS = {"business_hours_8x5": "business hours (8×5)", "extended_12x5": "extended hours (12×5)",
                   "always_24x7": "around the clock (24×7)"}
_SELECTION_REMEDIATION = {
    "dependency_not_selected": "Select the component it needs, or deselect this one.",
    "excluded_together": "Deselect one of the two components.",
}


# The calculator's own sentence for each code a shared rule can refuse with: an Issue never carries a rule's own text,
# which may change, and never a figure.
_RULE_MESSAGES = {
    "number_out_of_range": OUT_OF_RANGE,
    "negative_amount": "An amount this line uses cannot be negative.",
    "negative_quantity": "A quantity this line uses cannot be negative.",
    "quantity_range_invalid": "A quantity's value must lie between its low and high values.",
    "margin_out_of_range": "The margin must be zero or more and below one.",
    "markup_negative": "The markup cannot be negative.",
    "discount_out_of_range": "The discount must be at least 0 and below 100 percent.",
    "term_invalid": "The term is outside the supported range.",
    "tiers_invalid": "The tiers must each end above the one before, and only the last can be open-ended.",
    "tier_price_missing": "Every tier needs a unit price.",
    "quantity_above_last_tier": "The quantity is above the last tier.",
    "division_by_zero": "A number this line divides by cannot be zero.",
}
_RULE_MESSAGE = "A rule refused a number this line uses."


def _rule_message(error: RuleError) -> str:
    return _RULE_MESSAGES.get(error.code, _RULE_MESSAGE)


class _Refused(Exception):
    """A step refused a number at `path`; it becomes an Issue and never escapes the calculator."""

    def __init__(self, path: str, code: str, message: str):
        super().__init__(message)
        self.path, self.code, self.message = path, code, message


def _guard(path: str, fn: Callable[..., Any], *args: Any) -> Any:
    """Run a shared rule or a calculation; a refusal, or a number the context cannot hold, becomes `_Refused`."""
    try:
        return fn(*args)
    except RuleError as error:
        raise _Refused(path, error.code, _rule_message(error)) from error
    except (InvalidOperation, Overflow) as error:
        raise _Refused(path, "number_out_of_range", OUT_OF_RANGE) from error


def _mul(a: Decimal, b: Decimal) -> Decimal:
    return _plain(CALC_CONTEXT.multiply(a, b))


def _add(a: Decimal, b: Decimal) -> Decimal:
    return _plain(CALC_CONTEXT.add(a, b))


def _need(path: str, value: Decimal | None, code: str = "price_not_configured") -> Decimal:
    if value is None:
        raise _Refused(path, code, "A number the price needs is not set.")
    return value


def _fatal(issues: list[Issue]) -> bool:
    return any(i.severity == "error" and i.code != "quantity_unknown" for i in issues)


def _shown(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _hours_shown(value: Decimal) -> Decimal:
    """A quantity without trailing zeros and without an exponent (7.0 shows as 7, 70 stays 70)."""
    return Decimal(_shown(value))


_EMPTY_WORKLOAD = WorkloadResult(lines=[], monthly_hours=_ZERO, one_time_hours=_ZERO, hours_by_role={}, hours_by_category={})


def _finish(result: QuoteResult) -> QuoteResult:
    return result.model_copy(update={"content_hash": result_hash(result.model_dump(mode="json"))})


def _closed(config: ManagedServicesConfig, costs: CostSnapshot, issues: list[Issue], quantities: dict[str, QuantityInput]) -> QuoteResult:
    return _finish(QuoteResult(
        commercial_template=config.commercial_template, template_version=TEMPLATE_VERSION, engine_version=ENGINE_VERSION,
        currency=config.currency, state="invalid", quantities=quantities, workload=_EMPTY_WORKLOAD, cost_snapshot=costs,
        lines=[],
        totals=QuoteTotals(recurring_monthly=_ZERO, one_time=_ZERO, usage_estimate_monthly=_ZERO, term_months=None,
                           contract_value=None, first_year_value=_ZERO),
        internal=InternalEconomics(recurring_monthly_cost=_ZERO, one_time_cost=_ZERO, margin_by_category={}, blended_margin=None,
                                   break_even_monthly_labor_hours=None, commitment_exposure=_ZERO),
        assumptions=[], issues=issues, content_hash=""))


@dataclass
class _Item:
    """One line of the quote: the package (component None) or a component in the quote."""
    key: str
    component: Component | None
    index: int  # position in config.components; -1 for the package
    charge: str  # the line that charges for it: "package" or a component with its own price
    inputs: set[str] = field(default_factory=set)
    quantity: Decimal = _ZERO  # resolved quantity (1 for the package)
    billable: Decimal = _ZERO  # the quantity shown on the line
    unit_cost: Decimal | None = _ZERO
    cost: Decimal | None = _ZERO  # own cost only
    amount: Decimal = _ZERO
    discounted: bool = False
    installments: list[Decimal] | None = None  # an amortized one-time line: the whole schedule; `amount` is the first
    installments_of: str | None = None  # an included line follows the amortized line it is included in
    margin_source: MarginSource | None = None  # a margin price: where its margin came from

    @property
    def path(self) -> str:
        return "package" if self.component is None else f"components/{self.index}"


def _selection_issues(request: QuoteRequest, config: ManagedServicesConfig, chosen: list[str], known: set[str]) -> list[Issue]:
    out: list[Issue] = []
    if any(key not in known for key in request.selected_optional):
        out.append(_issue("selected_optional", "unknown_component", "A selected component is not in the offering.",
                          "Select only components the offering defines."))
    if size_issue(config) is None:
        nodes, depends_on, excludes, _ = graph_inputs(config)
        selected = {c.key for c in config.in_quote(chosen)}
        for issue in validate_graph(nodes, depends_on, excludes, selected=selected):
            if issue.code in _SELECTION_REMEDIATION:
                out.append(issue.model_copy(update={"remediation": _SELECTION_REMEDIATION[issue.code]}))
    return out


def _request_issues(request: QuoteRequest, config: ManagedServicesConfig, costs: CostSnapshot) -> list[Issue]:
    out: list[Issue] = []
    if not 0 <= request.discount_percent < 100:  # 100 is refused, not priced at zero: the margin of no revenue is undefined
        out.append(_issue("discount_percent", "discount_out_of_range", "The discount must be at least 0 and below 100 percent.",
                          "Set discount_percent at or above 0 and below 100."))
    if request.term_months is not None and not 1 <= request.term_months <= MAX_TERM_MONTHS:
        out.append(_issue("term_months", "term_invalid", "The term is outside the supported range.",
                          "Set term_months to a whole number of months in the supported range."))
    if request.as_of is not None and request.as_of != costs.as_of:
        out.append(_issue("as_of", "as_of_mismatch", "The costs were resolved for another date than the request names.",
                          "Resolve the costs for the request's date."))
    factors = {f.key: (i, f) for i, f in enumerate(config.complexity_factors)}
    for j, key in enumerate(request.complexity):
        if key not in factors:
            out.append(_issue(f"complexity/{j}", "unknown_complexity_factor", "The complexity factor is not in the configuration.",
                              f"Choose a factor the configuration lists, or correct complexity/{j}."))
            continue
        i, factor = factors[key]
        if factor.multiplier is None or factor.multiplier <= 0:
            out.append(_issue(f"complexity_factors/{i}/multiplier", "complexity_not_configured",
                              "The chosen complexity factor has no usable multiplier.", f"Set complexity_factors/{i}/multiplier above zero."))
    return out


def _quantity_of(component: Component, values: dict[str, Decimal]) -> Decimal:
    rule = component.quantity
    if isinstance(rule, DriverQuantity):
        return _mul(values[rule.driver], rule.multiplier)
    if isinstance(rule, ExcessQuantity):
        return excess_quantity(values[rule.driver], values[rule.allowance_driver], rule.allowance_per_unit)
    return rule.quantity


def _charging(item: _Item) -> bool:
    return item.component is None or not isinstance(item.component.price, (Included, CustomerProvided))


def _is_fee(item: _Item) -> bool:
    return item.component is not None and item.component.is_fee


def _fee_base(fee: _Item, items: list[_Item]) -> list[_Item]:
    """The lines a fee is a percent of: the lines its base names, or, when it names none, every other charging line
    with the fee's billing after onboarding treatment (an amortized one-time line is monthly). Fees are never in a base."""
    others = [i for i in items if i is not fee and not _is_fee(i)]
    price = fee.component.price  # type: ignore[union-attr]
    if price.base:  # type: ignore[union-attr]
        wanted = set(price.base)  # type: ignore[union-attr]
        return [i for i in others if i.key in wanted]
    billing = fee.component.effective_billing  # type: ignore[union-attr]
    return [i for i in others if _charging(i) and (i.component.effective_billing if i.component is not None else "recurring_monthly") == billing]


def _line_margin(item: _Item, cost_base: dict[str, Decimal | None]) -> Decimal | None:
    base = cost_base[item.key]
    if not _charging(item) or base is None:
        return None
    return _guard(item.path, margin_of, item.amount, base)


def _margin_by_category(items: list[_Item], cost_base: dict[str, Decimal | None],
                        extras: Sequence[tuple[str, Decimal]] = ()) -> dict[str, Decimal | None]:
    """`extras` are (category, revenue) pairs of cost-free lines (an hours block's overage) added under their category."""
    sums: dict[str, tuple[Decimal, Decimal | None]] = {}
    for item in items:
        if not _charging(item):
            continue
        category = "package" if item.component is None else item.component.category
        revenue, cost = sums.get(category, (_ZERO, _ZERO))
        base = cost_base[item.key]
        sums[category] = (_guard(item.path, _add, revenue, item.amount),
                          None if cost is None or base is None else _guard(item.path, _add, cost, base))
    for category, amount in extras:
        revenue, cost = sums.get(category, (_ZERO, _ZERO))
        sums[category] = (_guard(f"categories/{category}", _add, revenue, amount), cost)
    return {category: None if cost is None else _guard(f"categories/{category}", margin_of, revenue, cost)
            for category, (revenue, cost) in sums.items()}


def _overage_line(item: _Item, component: Component, price: HoursBlock, workload: WorkloadResult,
                  policy: RoundingPolicy) -> PricedLine | None:
    """The estimated overage of an hours block: monthly hours covered by the block beyond its allowance (one block's
    hours times the quantity). Cost 0: the labor stays on the block line. Not discounted. None when rate-only or no excess."""
    if price.overage == "rate_only" or price.included_hours is None or price.overage_rate is None:
        return None
    used = _ZERO
    for w in workload.lines:
        if w.cadence == "monthly" and w.covered_by == item.key:
            used = _guard(item.path, _add, used, w.hours)
    included = _guard(item.path, _mul, price.included_hours, item.quantity)
    hours = _guard(item.path, overage_hours, used, included)
    if hours == 0:
        return None
    amount = _guard(item.path, round_money, _guard(item.path, overage_charge, used, included, price.overage_rate), policy)
    return PricedLine(key=f"{item.key}:overage", name=f"{component.name} overage", category=component.category, billing="usage",
                      quantity=_hours_shown(hours), unit="hour", unit_price=_guard(item.path, round_money, price.overage_rate, policy), amount=amount, optional=False, selected=True,
                      included_in=None, cost=_ZERO, margin=None)


def _installments_sentence(item: _Item, policy: RoundingPolicy) -> str:
    schedule = item.installments or []
    name = item.component.name if item.component is not None else ""
    sentence = f"{name} is billed in {len(schedule)} monthly installment{'s' if len(schedule) != 1 else ''}"
    if len(schedule) > 1 and schedule[-1] != schedule[0]:
        return f"{sentence}; the last is {round_money(schedule[-1], policy)}."
    return f"{sentence}."


def _monthly_cost(cost: Decimal | None, term: int, path: str) -> Decimal | None:
    return None if cost is None else _guard(path, round_money, _guard(path, divide, cost, Decimal(term)))


def _blended(revenue: Decimal, cost: Decimal | None) -> Decimal | None:
    return blended_margin([(revenue, cost)])


def _break_even(workload: WorkloadResult, in_quote: set[str], revenue: Decimal, cost: Decimal | None) -> Decimal | None:
    """Monthly labor hours at which the recurring revenue covers the cost (None when it cannot be told)."""
    covered = [line for line in workload.lines if line.cadence == "monthly" and line.covered_by in in_quote]
    if cost is None or any(line.cost is None for line in covered):
        return None
    labor = sum((line.cost for line in covered), _ZERO)  # type: ignore[misc]
    hours = sum((line.hours for line in covered), _ZERO)
    if labor == 0 or hours == 0:
        return None
    try:
        return round_money(divide(_mul(revenue - (cost - labor), hours), labor))
    except (RuleError, InvalidOperation, Overflow):
        return None


def _with_request_term(issues: list[Issue], request: QuoteRequest, config: ManagedServicesConfig, chosen: list[str]) -> list[Issue]:
    """RB-4: a request's term decides the commitment issues of the components in the quote. Validation probes the
    configuration's terms; its uncovered_commitment issues on quoted components are replaced by the same probe under the
    request's term, so a term that covers the commitment clears the issue and one that does not raises it."""
    if (request.term_months is None or not 1 <= request.term_months <= MAX_TERM_MONTHS
            or any(i.code.startswith("too_many_") for i in issues)):
        return issues
    keys = {c.key for c in config.in_quote(chosen)}
    quoted = {f"components/{i}/supplier" for i, c in enumerate(config.components) if c.key in keys}
    kept = [i for i in issues if not (i.code == "uncovered_commitment" and i.path in quoted)]
    terms = config.terms.model_copy(update={"customer_term_months": request.term_months})
    return sorted(kept + commitment_probe(config, terms, keys), key=_order)


def calculate_quote(request: QuoteRequest, config: ManagedServicesConfig, costs: CostSnapshot) -> QuoteResult:
    issues: list[Issue] = list(validate_config(config, costs).issues)
    issues += [_issue(f"choices/{key}", "unknown_choice", f"This template takes no choice named '{key}'.",
                      f"Remove choices/{key} from the request.") for key in sorted(request.choices)]

    # 1. Validate the configuration, the request and the selection.
    known = {c.key for c in config.components}
    chosen = [key for key in dict.fromkeys(request.selected_optional) if key in known]
    issues = _with_request_term(issues, request, config, chosen)
    issues += _request_issues(request, config, costs)
    term = request.term_months or config.terms.customer_term_months
    if term is None:  # amortizing needs a term from the request or the terms; no default is ever assumed
        for c in config.in_quote(chosen):
            if c.billing == "one_time" and c.onboarding == "amortize":
                issues.append(_issue(f"components/{config.components.index(c)}/onboarding", "amortize_needs_term",
                                     "Amortized onboarding needs a term, and neither the request nor the terms set one.",
                                     "Set term_months on the request, or terms/customer_term_months, or stop amortizing the onboarding."))
    seen = {(i.path, i.code) for i in issues}  # built once: the selection issues are checked against it in linear time
    issues += [i for i in _selection_issues(request, config, chosen, known) if (i.path, i.code) not in seen]
    oversized = size_issue(config) is not None
    drivers = [] if oversized else config.drivers_used(chosen)
    counted = [] if oversized else config.drivers_counted()
    quantities = {d.key: request.quantities[d.key] for d in (*drivers, *counted) if d.key in request.quantities}
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)

    # 2. Quantities.
    values: dict[str, Decimal] = {}
    unknown: list = []
    for driver in drivers:
        path = f"quantities/{driver.key}"
        try:
            values[driver.key] = resolve_quantity(driver.key, request.quantities)
        except UnknownQuantity:
            unknown.append(driver)
            severity = "error" if driver.required and request.mode == "firm" else "warning"
            issues.append(_issue(path, "quantity_unknown", f"The quantity of '{driver.label}' is not known.",
                                 f"Enter the quantity at {path}.", severity))
        except RuleError as error:
            issues.append(_issue(path, error.code, _rule_message(error), f"Correct the quantity at {path}."))
        else:
            entry = request.quantities.get(driver.key)
            if request.mode == "firm" and driver.required and entry is not None and entry.source in ("extracted", "estimated"):
                issues.append(_issue(path, "quantity_not_confirmed", f"The quantity of '{driver.label}' is {entry.source}, not confirmed.",
                                     f"Confirm the quantity at {path}, or quote it as an indicative estimate."))
    for driver in counted:  # a counted driver prices nothing but its value is stated to the client: the same checks apply
        if driver.key in request.quantities:
            try:
                resolve_quantity(driver.key, request.quantities)
            except UnknownQuantity:
                pass
            except RuleError as error:
                issues.append(_issue(f"quantities/{driver.key}", error.code, _rule_message(error), f"Correct the quantity at quantities/{driver.key}."))
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)
    unknown_keys = {d.key for d in unknown}

    assumptions: list[str] = []
    if request.mode == "indicative":
        assumptions.append("Indicative estimate, not a firm quote.")
    assumptions += [f"{d.label} is unknown; lines that depend on it are not priced." for d in unknown]
    for d in drivers:
        entry = request.quantities.get(d.key)
        if d.key in values and entry is not None and entry.source in ("estimated", "derived", "extracted"):
            assumptions.append(f"{d.label} ({_shown(values[d.key])} {d.unit}) is {entry.source}, not confirmed.")
    for d in counted:
        entry = request.quantities.get(d.key)
        if entry is not None and entry.value is not None:
            assumptions.append(f"{d.label} ({_shown(entry.value)} {d.unit}) counted, not covered.")
    coverage = _COVERAGE_WORDS.get(config.terms.coverage or "")
    if coverage is not None:
        assumptions.append(f"Coverage: {coverage}.")
    if config.terms.customer_billing == "annual_prepaid":
        assumptions.append("Recurring charges are billed annually in advance; the monthly figure is an equivalent.")
    discount = request.discount_percent
    if discount != 0:
        assumptions.append(f"Discount of {_shown(discount)}% applied to recurring and one-time lines.")
        maximum = config.policies.max_discount_percent
        if maximum is not None and discount > maximum:
            issues.append(_issue("policies/max_discount_percent", "discount_exceeds_maximum",
                                 "The discount is above this offering's maximum discount.",
                                 "Lower the discount, or have it approved.", "approval_required"))

    # 3. Component quantity.
    in_quote = config.in_quote(chosen)
    keys = {c.key for c in in_quote}
    counted = [a for a in config.activities
               if (a.requires_component is None or a.requires_component in keys) and (a.covered_by == "package" or a.covered_by in keys)]
    for c in in_quote:
        if (isinstance(c.price, HoursBlock) and c.price.overage == "rate_only" and c.price.included_hours is not None
                and c.price.overage_rate is not None):
            assumptions.append(f"Hours beyond {_shown(c.price.included_hours)} a month are billed at {round_money(c.price.overage_rate, RoundingPolicy(mode=config.policies.rounding))} an hour.")
    items: list[_Item] = []
    if config.package is not None:
        package = _Item("package", None, -1, "package")
        if isinstance(config.package.price, UnitRates):
            package.inputs.update(rate.driver for rate in config.package.price.rates)
        items.append(package)
    position = {c.key: i for i, c in enumerate(config.components)}
    items += [_Item(c.key, c, position[c.key], charging_key(config, c.key), set(_quantity_drivers(c.quantity))) for c in in_quote]
    by_key = {item.key: item for item in items}
    for a in counted:
        if a.covered_by in by_key:
            by_key[a.covered_by].inputs.update(_method_drivers(a.method))
    blocked = {item.charge for item in items if item.inputs & unknown_keys}  # a charging line with an unknown input anywhere in it
    for fee in (item for item in items if _is_fee(item)):  # a fee on a partial base is never charged on what is left
        if any(base.charge in blocked for base in _fee_base(fee, items)):
            blocked.add(fee.charge)
    items = [item for item in items if item.charge not in blocked]
    skipped = bool(blocked)
    for item in items:
        if item.component is None:
            item.quantity = Decimal(1)
        else:
            try:
                item.quantity = _guard(item.path, _quantity_of, item.component, values)
            except _Refused as refused:
                issues.append(_issue(refused.path, refused.code, refused.message, "Correct the quantity rule or the quantities."))
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)

    # 4. Cost and workload.
    workload = estimate_workload(request.model_copy(update={"selected_optional": chosen}), config, costs)
    activity_index = {a.key: i for i, a in enumerate(config.activities)}
    have = {line.activity_key for line in workload.lines}
    for line in workload.lines:
        if line.hourly_cost is not None and line.cost is None:
            issues.append(_issue(f"activities/{activity_index[line.activity_key]}", "number_out_of_range", OUT_OF_RANGE,
                                 "Reduce the quantities, hours or hourly cost."))
    for a in counted:  # an activity with known inputs and no workload line was refused as too large
        if a.key not in have and not (set(_method_drivers(a.method)) & unknown_keys):
            issues.append(_issue(f"activities/{activity_index[a.key]}", "number_out_of_range", OUT_OF_RANGE,
                                 "Reduce the quantities or the labor numbers."))
    entries: dict[str, CostEntry] = {}
    for line in workload.lines:
        role = costs.entries.get(f"role:{line.role_key}")
        if role is not None:
            entries[f"role:{line.role_key}"] = role
    labor: dict[str, Decimal | None] = {}
    for line in workload.lines:
        previous = labor.get(line.covered_by, _ZERO)
        try:
            labor[line.covered_by] = None if previous is None or line.cost is None else _guard("workload", _add, previous, line.cost)
        except _Refused:
            labor[line.covered_by] = None
    for item in items:
        component = item.component
        own = labor.get(item.key, _ZERO)
        if component is None:
            item.cost = own
            continue
        cost_path = f"{item.path}/cost"
        try:
            unit: Decimal | None = _ZERO
            if isinstance(component.price, (CustomerProvided, PercentOfSubtotal)):  # a fee has no cost of its own
                unit = _ZERO
            elif isinstance(component.cost, CatalogCost):
                entry = costs.entries.get(component.cost_key)
                unit = None if entry is None else entry.unit_cost
                if entry is not None:
                    entries[component.cost_key] = entry
            elif isinstance(component.cost, FixedCost):
                unit = component.cost.unit_cost
                entries[component.cost_key] = CostEntry(allocation_key=component.cost_key, unit_cost=unit, currency=config.currency, source="config")
            elif isinstance(component.cost, PooledCost):
                pooled = component.cost
                unit = None if pooled.monthly_cost is None or pooled.denominator is None else _guard(cost_path, divide, pooled.monthly_cost, pooled.denominator)
                entries[component.cost_key] = CostEntry(allocation_key=component.cost_key, unit_cost=unit, currency=config.currency, source="config")
            item.unit_cost = unit
            if unit is None or own is None:
                item.cost = None
            else:
                item.cost = _guard(cost_path, _add, _guard(cost_path, round_money, _guard(cost_path, _mul, item.quantity, unit)), own)
        except _Refused as refused:
            issues.append(_issue(refused.path, refused.code, refused.message, "Reduce the quantities or correct the cost."))
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)

    # 5. Base price, 6. floors and rounding at the line.
    policy = RoundingPolicy(mode=config.policies.rounding)
    cost_base: dict[str, Decimal | None] = {}
    for item in items:
        total: Decimal | None = item.cost
        try:
            for member in items:
                if member is not item and member.charge == item.key and total is not None:
                    total = None if member.cost is None else _guard(item.path, _add, total, member.cost)
        except _Refused as refused:
            issues.append(_issue(refused.path, refused.code, refused.message, "Reduce the quantities or the costs."))
        cost_base[item.key] = total
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)
    unit_price_of: dict[str, Decimal] = {}
    for item in items:
        component = item.component
        base = cost_base[item.key]
        price_path = "package/price" if component is None else f"{item.path}/price"
        if _is_fee(item):
            continue  # priced after every other line, from their rounded amounts (6c)
        try:
            if component is not None and isinstance(component.price, Included):
                price, item.billable = _ZERO, item.quantity
            elif component is not None and isinstance(component.price, CustomerProvided):
                price, item.billable = _ZERO, item.quantity
            else:
                policy_obj = config.package.price if component is None else component.price  # type: ignore[union-attr]
                item.billable = item.quantity
                item.discounted = discount != 0 and not isinstance(policy_obj, PassThrough) and not (component is not None and component.billing == "usage")
                if isinstance(policy_obj, (TargetMargin, Markup, PassThrough)):
                    if base is None:
                        raise _Refused(price_path, "cost_missing", "A cost the price is built from is missing.")
                    if base == 0 and not isinstance(policy_obj, PassThrough):
                        issues.append(_issue(price_path, "zero_cost_price", "A margin or markup price has no cost to build on.",
                                             "Set a price that does not depend on cost, or enter the cost.", "approval_required"))
                    if isinstance(policy_obj, TargetMargin):
                        margin, item.margin_source = margin_for(costs.margin_defaults, policy_obj.margin, component)
                        price = _guard(price_path, price_from_margin, base, _need(f"{price_path}/margin", margin))
                    elif isinstance(policy_obj, Markup):
                        price = _guard(price_path, price_from_markup, base, _need(f"{price_path}/markup", policy_obj.markup))
                    else:
                        price = base
                elif isinstance(policy_obj, FixedAmount):
                    price = _need(f"{price_path}/amount", policy_obj.amount)
                elif isinstance(policy_obj, HoursBlock):
                    _need(f"{price_path}/included_hours", policy_obj.included_hours)
                    _need(f"{price_path}/overage_rate", policy_obj.overage_rate)
                    price = _guard(item.path, _mul, item.quantity, _need(f"{price_path}/block_price", policy_obj.block_price))
                elif isinstance(policy_obj, UnitRates):
                    price = _ZERO
                    for k, rate in enumerate(policy_obj.rates):
                        price = _guard(price_path, _add, price, _guard(price_path, _mul, values[rate.driver],
                                                                      _need(f"{price_path}/rates/{k}/unit_price", rate.unit_price)))
                elif isinstance(policy_obj, FixedRate):
                    item.billable = _guard(item.path, apply_minimum_units, item.quantity, policy_obj.minimum_units)
                    if policy_obj.tiers:
                        tiered = graduated_price if policy_obj.tier_mode == "graduated" else volume_price
                        price = _guard(item.path, tiered, item.billable, policy_obj.tiers)
                    else:
                        unit_price = _need(f"{price_path}/unit_price", policy_obj.unit_price)
                        price = _guard(item.path, _mul, item.billable, unit_price)
                        unit_price_of[item.key] = unit_price
                else:  # pragma: no cover - every price policy is handled above
                    raise _Refused(price_path, "price_not_configured", "The price policy is not supported.")
            if component is not None and component.billing == "one_time" and component.onboarding == "waive":
                price, item.discounted = _ZERO, False  # waived: nothing is charged, nothing is discounted, the cost stays
            if item.discounted:  # the package's minimum revenue applies after the discount
                price = _guard(price_path, apply_discount, price, discount)
            if component is None:
                price = _guard("package", apply_minimum_revenue, price, config.package.minimum_monthly_revenue)  # type: ignore[union-attr]
            item.amount = _guard(item.path, round_money, price, policy)
        except _Refused as refused:
            issues.append(_issue(refused.path, refused.code, refused.message, "Correct the price or the quantities."))
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)

    # 6b. Amortized onboarding: the one-time price is spread over the term as a monthly line; its cost is spread alike.
    for item in items:
        if item.component is not None and item.component.billing == "one_time" and item.component.onboarding == "amortize":
            try:
                item.installments = _guard(item.path, amortize, item.amount, term, policy)  # term is set: see amortize_needs_term
                item.amount = item.installments[0]
                cost_base[item.key] = _monthly_cost(cost_base[item.key], term, item.path)
                item.cost = _monthly_cost(item.cost, term, item.path)
                assumptions.append(_installments_sentence(item, policy))
                for member in items:  # a line included in it follows its billing: its cost is spread alike
                    if member is not item and member.charge == item.key:
                        member.cost = _monthly_cost(member.cost, term, member.path)
                        member.installments_of = item.key
            except _Refused as refused:
                issues.append(_issue(refused.path, refused.code, refused.message, "Correct the price or the term."))
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)

    for item in items:
        if item.component is not None and item.component.billing == "one_time" and item.component.onboarding == "waive":
            assumptions.append(f"{item.component.name} is waived.")

    # 6c. Fees: a percent of the final rounded amounts of their base lines (waived lines count 0). Never discounted, cost 0.
    for fee in (item for item in items if _is_fee(item)):
        try:
            subtotal = _ZERO
            for base in _fee_base(fee, items):
                subtotal = _guard(fee.path, _add, subtotal, base.amount)
            percent = _need(f"{fee.path}/price/percent", fee.component.price.percent)  # type: ignore[union-attr]
            fee.billable = fee.quantity
            fee.amount = _guard(fee.path, round_money, _guard(fee.path, percent_of, subtotal, percent), policy)
        except _Refused as refused:
            issues.append(_issue(refused.path, refused.code, refused.message, "Correct the fee percent or the base lines."))
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)

    # 7. Lines and totals.
    lines: list[PricedLine] = []
    overage_extras: list[tuple[str, Decimal]] = []
    try:
        for item in items:
            component = item.component
            if component is None:
                unit_price, name, category, billing, unit = item.amount, config.package.name, "package", "recurring_monthly", "month"  # type: ignore[union-attr]
            else:
                name, category, billing, unit = component.name, component.category, component.billing, component.unit
                if item.key in unit_price_of and not item.discounted and component.onboarding == "charge":  # an untiered fixed rate at its list unit price
                    unit_price = unit_price_of[item.key]
                elif item.billable == 0 or (component.onboarding == "waive" and component.billing == "one_time"):
                    unit_price = _ZERO
                else:
                    unit_price = _guard(item.path, round_money, _guard(item.path, divide, item.amount, item.billable), policy)
            if item.installments is not None or item.installments_of is not None:
                billing = "recurring_monthly"
            lines.append(PricedLine(
                key=item.key, name=name, category=category, billing=billing, quantity=item.billable, unit=unit,
                unit_price=unit_price, amount=item.amount, optional=component is not None and component.requirement == "optional",
                selected=True, included_in=component.price.in_component if component is not None and isinstance(component.price, Included) else None,
                cost=item.cost, margin=_line_margin(item, cost_base), margin_source=item.margin_source))
            if component is not None and isinstance(component.price, HoursBlock):
                over = _overage_line(item, component, component.price, workload, policy)
                if over is not None:
                    lines.append(over)
                    overage_extras.append((component.category, over.amount))
        recurring = one_time = usage = recurring_cost = one_time_cost = _ZERO
        recurring_cost_known = True
        for line in lines:
            if line.billing == "one_time":
                one_time = _add(one_time, line.amount)
                one_time_cost = _add(one_time_cost, line.cost or _ZERO)
            else:
                recurring_cost = _add(recurring_cost, line.cost or _ZERO)
                recurring_cost_known = recurring_cost_known and line.cost is not None
                if line.billing == "usage":
                    usage = _add(usage, line.amount)
                else:
                    recurring = _add(recurring, line.amount)
        schedules = [item.installments for item in items if item.installments is not None]
        steady = recurring  # the recurring lines that repeat every month: an amortized line pays its schedule instead
        for installments in schedules:  # the installments differ by the residue, so the schedule, not amount x term, is summed
            steady = _add(steady, -installments[0])
        contract = None if term is None else _add(_mul(steady, Decimal(term)), one_time)
        first_year = _add(_mul(steady, Decimal(min(12, term or 12))), one_time)
        for installments in schedules:
            contract = None if contract is None else _add(contract, sum(installments, _ZERO))
            first_year = _add(first_year, sum(installments[:12], _ZERO))
    except _Refused as refused:
        issues.append(_issue(refused.path, refused.code, refused.message, "Reduce the quantities."))
        return _closed(config, costs, issues, quantities)
    except (InvalidOperation, Overflow):
        issues.append(_issue("totals", "number_out_of_range", OUT_OF_RANGE, "Reduce the quantities."))
        return _closed(config, costs, issues, quantities)

    # 7b. Margins, floor, break-even and commitment exposure.
    try:
        by_category = _margin_by_category(items, cost_base, overage_extras)
        revenue = _guard("totals", _add, recurring, usage)
        blended = _guard("totals", _blended, revenue, recurring_cost if recurring_cost_known else None)
        floor = config.policies.margin_floor
        if blended is not None and floor is not None and blended < floor:
            issues.append(_issue("policies/margin_floor", "margin_below_floor",
                                 "The blended margin after discount is below this offering's margin floor.",
                                 "Lower the discount, raise the price, or have it approved.", "approval_required"))
        elif blended is None and floor is not None and request.discount_percent > 0:
            issues.append(_issue("policies/margin_floor", "margin_unverifiable",
                                 "The blended margin after discount cannot be worked out, so this offering's margin floor cannot be checked.",
                                 "Enter the missing costs, or have the discount approved.", "approval_required"))
        onboarding_exposure = _ZERO
        for item in items:
            if item.installments is None:
                continue
            owed = _guard(f"{item.path}/onboarding", _add, sum(item.installments, _ZERO), -item.installments[0])
            onboarding_exposure = _guard("totals", _add, onboarding_exposure, owed)
            if owed > 0 and config.terms.early_termination != "unamortized_onboarding":
                issues.append(_issue(f"{item.path}/onboarding", "onboarding_exposure",
                                     "The amortized onboarding is not recovered if the customer leaves early.",
                                     "Make the early-termination terms recover the unamortized onboarding, or charge it up front.", "warning"))
        break_even = _break_even(workload, {line.key for line in lines}, revenue, recurring_cost if recurring_cost_known else None)
        terms = config.terms.model_copy(update={"customer_term_months": term})
        exposure = _ZERO
        for item in items:
            if item.component is None or item.component.supplier is None:
                continue
            if item.unit_cost is None:  # unknown is not zero: whether the commitment is covered never depends on the cost
                exposed = _guard(f"{item.path}/supplier", lambda c=item.component, q=item.quantity: exposure_of(c, terms, unit_cost=Decimal(1), quantity=q))
            else:
                exposed = _guard(f"{item.path}/supplier", lambda c=item.component, u=item.unit_cost, q=item.quantity: round_money(exposure_of(c, terms, unit_cost=u, quantity=q)))
                exposure = _guard("totals", _add, exposure, exposed)  # displayed money: each amount is rounded to cents
            if exposed > 0 and not any(i.code == "uncovered_commitment" and i.path == f"{item.path}/supplier" for i in issues):
                issues.append(_issue(f"{item.path}/supplier", "uncovered_commitment",
                                     "The supplier commitment is longer or larger than the customer's terms cover.",
                                     "Lengthen the customer term, stop quantities being reducible, or shorten the supplier term.",
                                     "error" if config.policies.commitment_exposure == "block" else "warning"))
    except _Refused as refused:
        issues.append(_issue(refused.path, refused.code, refused.message, "Reduce the quantities."))
        return _closed(config, costs, issues, quantities)
    if _fatal(issues):
        return _closed(config, costs, issues, quantities)

    # 8. State and hash.
    if any(i.code == "quantity_unknown" for i in issues) or skipped:
        state = "needs_input"
    elif any(i.severity == "approval_required" for i in issues):
        state = "needs_approval"
    else:
        state = "calculated"
    return _finish(QuoteResult(
        commercial_template=config.commercial_template, template_version=TEMPLATE_VERSION, engine_version=ENGINE_VERSION,
        currency=config.currency, state=state, quantities=quantities, workload=workload,
        cost_snapshot=CostSnapshot(as_of=costs.as_of, entries=entries, margin_defaults=costs.margin_defaults), lines=lines,
        totals=QuoteTotals(recurring_monthly=recurring, one_time=one_time, usage_estimate_monthly=usage, term_months=term,
                           contract_value=contract, first_year_value=first_year),
        internal=InternalEconomics(recurring_monthly_cost=recurring_cost, one_time_cost=one_time_cost, margin_by_category=by_category,
                                   blended_margin=blended, break_even_monthly_labor_hours=break_even, commitment_exposure=exposure,
                                   onboarding_exposure=onboarding_exposure),
        assumptions=assumptions, issues=issues, content_hash=""))
