"""Software development quote lines and totals (Plan 3, design record 5.4 and section 11).

`calculate_quote` never raises for a parsed request and configuration: a refused rule, a missing cost or a number too
large to calculate with is an Issue (the Managed Services `_guard` pattern). Whenever an error issue other than
`quantity_unknown` exists, the result is the fail-closed one (state invalid, no lines, every total zero). No line prices
implementation or remediation (AC-12). Issue messages name fields and keys, never a cost, margin, rate or fee figure.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, Overflow
from typing import Any

from app.offer_templates import ENGINE_VERSION
from app.offer_templates.contracts import (
    CostSnapshot,
    InternalEconomics,
    Issue,
    PricedLine,
    QuoteRequest,
    QuoteResult,
    QuoteTotals,
    WorkloadResult,
    result_hash,
)
from app.offer_templates.managed_services.validation import MAX_TERM_MONTHS, _issue
from app.offer_templates.shared import RuleError
from app.offer_templates.shared.adjustments import apply_discount
from app.offer_templates.shared.allowance import overage_charge, overage_hours
from app.offer_templates.shared.margins import blended_margin, margin_of
from app.offer_templates.shared.quantities import UnknownQuantity, resolve_quantity
from app.offer_templates.shared.rounding import (
    CALC_CONTEXT,
    OUT_OF_RANGE,
    RoundingPolicy,
    round_money,
)
from app.offer_templates.software_development import TEMPLATE_VERSION
from app.offer_templates.software_development.choices import resolve_choices
from app.offer_templates.software_development.config import (
    EngagementKind,
    Once,
    PerDriver,
    PlanningItem,
    PlanningTier,
    ScopeDriver,
    SoftwareDevelopmentConfig,
)
from app.offer_templates.software_development.evidence import assessment_first
from app.offer_templates.software_development.planning import price_planning
from app.offer_templates.software_development.validation import (
    size_issue,
    validate_config,
)
from app.offer_templates.software_development.workload import estimate_workload
from app.services.pricing.money import _plain

ASSESSMENT_FIRST_ASSUMPTION = "Remediation and adoption are conditional on confirmed repository access and are not priced."

# Every code this template can emit: validation (Task 2), choices (Task 1/5) and the quote itself.
ISSUE_CODES = (
    # configuration validation
    "planning_rate_not_set", "price_not_configured", "negative_amount", "negative_quantity", "margin_out_of_range",
    "discount_out_of_range", "percent_out_of_range", "cost_missing", "cost_stale", "mixed_currency",
    "too_many_activities", "too_many_components", "too_many_terms_entries",
    # choices
    "unknown_choice", "choice_not_allowed",
    # the request and the quote
    "unknown_component", "unknown_complexity_factor", "term_invalid", "as_of_mismatch", "discount_exceeds_maximum",
    "quantity_unknown", "quantity_range_invalid", "quantity_not_confirmed", "flag_not_boolean", "number_out_of_range",
    "scope_incoherent", "planning_over_ceiling", "assessment_first", "conditional_scope",
    "planning_fee_outside_historical_band", "margin_below_floor", "margin_unverifiable",
)

_ZERO = Decimal(0)
_ONE = Decimal(1)
_EMPTY_WORKLOAD = WorkloadResult(lines=[], monthly_hours=_ZERO, one_time_hours=_ZERO, hours_by_role={}, hours_by_category={})

# The calculator's own sentence for each code a rule can refuse with: an Issue never carries a rule's own text.
_RULE_MESSAGES = {
    "number_out_of_range": OUT_OF_RANGE,
    "negative_amount": "An amount this line uses cannot be negative.",
    "negative_quantity": "A quantity this quote uses cannot be negative.",
    "quantity_range_invalid": "A quantity's value must lie between its low and high values.",
    "discount_out_of_range": "The discount must be at least 0 and below 100 percent.",
    "scope_incoherent": "The scope's quantities do not fit together for this engagement kind.",
    "planning_over_ceiling": "The planning scope is above the hour ceiling; a plan that large is scoped by a person.",
    "price_not_configured": "A number the price needs is not set.",
    "planning_rate_not_set": "The planning rate role has no bill rate.",
}
_RULE_REMEDIATIONS = {
    "scope_incoherent": "Correct the scope quantities so they fit the engagement kind.",
    "planning_over_ceiling": "Split the planning scope, or have a person scope it.",
}


class _Refused(Exception):
    """A step refused a number at `path`; it becomes an Issue and never escapes the calculator."""

    def __init__(self, path: str, code: str):
        super().__init__(code)
        self.path, self.code = path, code


def _guard(path: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except RuleError as error:
        raise _Refused(path, error.code) from error
    except (InvalidOperation, Overflow) as error:
        raise _Refused(path, "number_out_of_range") from error


def _need(path: str, value: Decimal | None, code: str = "price_not_configured") -> Decimal:
    if value is None:
        raise _Refused(path, code)
    return value


def _refusal_issue(refused: _Refused) -> Issue:
    return _issue(refused.path, refused.code, _RULE_MESSAGES.get(refused.code, "A rule refused a number this quote uses."),
                  f"Set {refused.path}." if refused.code in ("price_not_configured", "planning_rate_not_set")
                  else _RULE_REMEDIATIONS.get(refused.code, "Correct the quantities."))


def _mul(a: Decimal, b: Decimal) -> Decimal:
    return _plain(CALC_CONTEXT.multiply(a, b))


def _add(a: Decimal, b: Decimal) -> Decimal:
    return _plain(CALC_CONTEXT.add(a, b))


def _shown(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _fatal(issues: list[Issue]) -> bool:
    return any(i.severity == "error" and i.code != "quantity_unknown" for i in issues)


def _finish(result: QuoteResult) -> QuoteResult:
    return result.model_copy(update={"content_hash": result_hash(result.model_dump(mode="json"))})


def _note(config: SoftwareDevelopmentConfig, kind: EngagementKind) -> str:
    return config.terms.audit_note if kind == "audit" else config.terms.implementation_note


def _result(config: SoftwareDevelopmentConfig, costs: CostSnapshot, request: QuoteRequest, *, state: str, quantities: dict,
            issues: list[Issue], assumptions: list[str], workload: WorkloadResult = _EMPTY_WORKLOAD,
            lines: list[PricedLine] | None = None, totals: QuoteTotals | None = None,
            internal: InternalEconomics | None = None) -> QuoteResult:
    """Without lines, totals and internal economics this is the empty result (fail-closed, or a planning fee that
    cannot be sized yet)."""
    return _finish(QuoteResult(
        commercial_template=config.commercial_template, template_version=TEMPLATE_VERSION, engine_version=ENGINE_VERSION,
        currency=config.currency, state=state, quantities=quantities, workload=workload, cost_snapshot=costs,
        lines=lines or [],
        totals=totals or QuoteTotals(recurring_monthly=_ZERO, one_time=_ZERO, usage_estimate_monthly=_ZERO,
                                     term_months=None, contract_value=None, first_year_value=_ZERO),
        internal=internal or InternalEconomics(recurring_monthly_cost=_ZERO, one_time_cost=_ZERO, margin_by_category={},
                                               blended_margin=None, break_even_monthly_labor_hours=None, commitment_exposure=_ZERO),
        assumptions=assumptions, issues=issues, content_hash="", choices=dict(request.choices)))


def _request_issues(request: QuoteRequest, config: SoftwareDevelopmentConfig, costs: CostSnapshot) -> list[Issue]:
    out: list[Issue] = []
    known = {b.key for b in config.capacity_blocks} | {t.key for t in config.time_and_materials}
    if any(key not in known for key in request.selected_optional):
        out.append(_issue("selected_optional", "unknown_component", "A selected line is not in the offering.",
                          "Select only capacity blocks and time-and-materials lines the offering defines."))
    for j, _ in enumerate(request.complexity):  # this template takes no complexity factors
        out.append(_issue(f"complexity/{j}", "unknown_complexity_factor", "This template takes no complexity factors.",
                          f"Remove complexity/{j} from the request."))
    discount = request.discount_percent
    if not 0 <= discount < 100:
        out.append(_issue("discount_percent", "discount_out_of_range", _RULE_MESSAGES["discount_out_of_range"],
                          "Set discount_percent at or above 0 and below 100."))
    elif config.policies.max_discount_percent is not None and discount > config.policies.max_discount_percent:
        out.append(_issue("policies/max_discount_percent", "discount_exceeds_maximum",
                          "The discount is above this offering's maximum discount.", "Lower the discount."))
    if request.term_months is not None and not 1 <= request.term_months <= MAX_TERM_MONTHS:
        out.append(_issue("term_months", "term_invalid", "The term is outside the supported range.",
                          "Set term_months to a whole number of months in the supported range."))
    if request.as_of is not None and request.as_of != costs.as_of:
        out.append(_issue("as_of", "as_of_mismatch", "The costs were resolved for another date than the request names.",
                          "Resolve the costs for the request's date."))
    return out


def _known_values(request: QuoteRequest, config: SoftwareDevelopmentConfig) -> tuple[dict[str, Decimal], list[Issue]]:
    """The known value of every driver the request gives. A refused value or a flag that is not 0 or 1 is an error."""
    values: dict[str, Decimal] = {}
    out: list[Issue] = []
    for driver in config.drivers:
        path = f"quantities/{driver.key}"
        try:
            value = resolve_quantity(driver.key, request.quantities)
        except UnknownQuantity:
            continue
        except RuleError as error:
            out.append(_issue(path, error.code, _RULE_MESSAGES.get(error.code, "A rule refused this quantity."), f"Correct the quantity at {path}."))
            continue
        if driver.kind == "flag" and value not in (_ZERO, _ONE):
            out.append(_issue(path, "flag_not_boolean", f"'{driver.label}' is a yes-or-no flag and must be 0 or 1.", f"Set {path} to 0 or 1."))
            continue
        values[driver.key] = value
    return values, out


def _item_drivers(item: PlanningItem, values: dict[str, Decimal], kind: EngagementKind,
                  tier: PlanningTier | None) -> tuple[set[str], set[str]]:
    """(drivers the item uses that are known, drivers it needs that are unknown). Not applicable: two empty sets.
    With the tier left to the calculator, an item omitted at some tier is still treated as applicable."""
    if kind not in item.kinds or (tier is not None and tier in item.omit_tiers):
        return set(), set()
    used = {f for f in item.when if f in values}
    missing = {f for f in item.when if f not in values}
    if any(values[f] != _ONE for f in used):
        return used, set()  # a flag switched the item off: it needs nothing else
    if missing or isinstance(item.quantity, Once):
        return used, missing
    driver = item.quantity.driver
    return (used | {driver}, set()) if driver in values else (used, {driver})


@dataclass
class _Plan:
    items: list[str] | None  # only these items (assessment-first), or None for the catalog
    tier: PlanningTier | None
    used: set[str] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)
    unpriced: list[str] = field(default_factory=list)  # labels of applicable items an assessment-first quote leaves out


def _plan(config: SoftwareDevelopmentConfig, values: dict[str, Decimal], kind: EngagementKind, tier: PlanningTier | None,
          first_only: bool) -> _Plan:
    catalog = config.planning.items
    if not first_only:
        plan = _Plan(items=None, tier=tier)
        for item in catalog:
            used, missing = _item_drivers(item, values, kind, tier)
            plan.used |= used
            plan.missing |= missing
        return plan
    # Assessment-first: the assessment items at the assessment tier, dropping any item whose driver is unknown.
    plan = _Plan(items=[], tier=config.assessment.tier)
    for item in catalog:
        if item.key in config.assessment.items:
            used, missing = _item_drivers(item, values, kind, plan.tier)
            if not missing:
                plan.items.append(item.key)
                plan.used |= used
    full_tier: PlanningTier = tier or "sprint"  # left to it, the calculator never picks poc outside an audit
    plan.unpriced = [i.label for i in catalog if i.key not in plan.items and _would_price(i, values, kind, full_tier)]
    return plan


def _would_price(item: PlanningItem, values: dict[str, Decimal], kind: EngagementKind, tier: PlanningTier) -> bool:
    """Whether the full catalog would price the item: a known flag that is off, a tier omission or a per-driver count
    of zero leaves it out; an unknown flag or driver may still bring it in."""
    if kind not in item.kinds or tier in item.omit_tiers:
        return False
    if any(f in values and values[f] != _ONE for f in item.when):
        return False
    rule = item.quantity
    if isinstance(rule, PerDriver) and rule.omit_when_zero and values.get(rule.driver) == _ZERO:
        return False
    return True


def _priced(key: str, name: str, category: str, billing: str, quantity: Decimal, unit: str, unit_price: Decimal,
            amount: Decimal, cost: Decimal | None, *, optional: bool, included_in: str | None = None) -> PricedLine:
    margin = None if cost is None or included_in is not None else _guard(key, margin_of, amount, cost)
    return PricedLine(key=key, name=name, category=category, billing=billing, quantity=quantity, unit=unit, unit_price=unit_price,
                      amount=amount, optional=optional, selected=True, included_in=included_in, cost=cost, margin=margin)


def _selected_errors(request: QuoteRequest, config: SoftwareDevelopmentConfig, found: list[Issue]) -> list[Issue]:
    """Validation reports a missing price or cost of an optional-only role or line as a warning; a selected line makes it an error."""
    chosen = set(request.selected_optional)
    paths: set[str] = set()
    labor: set[str] = set()  # labor roles (cost-snapshot keys are `role:<labor_role>`) a selected line uses
    index = {r.key: i for i, r in enumerate(config.roles)}
    unknown_role = False  # a selected line names a role that does not exist: fail closed
    for i, b in enumerate(config.capacity_blocks):
        if b.key in chosen:
            paths.add(f"capacity_blocks/{i}")
            if b.role in index:
                labor.add(config.roles[index[b.role]].labor_role)
            else:
                unknown_role = True
    for t in config.time_and_materials:
        if t.key in chosen:
            if t.role in index:
                paths.add(f"roles/{index[t.role]}/bill_rate")
                labor.add(config.roles[index[t.role]].labor_role)
            else:
                unknown_role = True
    block = config.policies.missing_cost == "block"
    # A cost issue sits on the first role that uses the labor role, so match every role sharing it, not one path.
    cost_paths = {f"roles/{i}/labor_role" for i, r in enumerate(config.roles) if r.labor_role in labor} if block else set()

    def upgrade(i: Issue) -> bool:
        if i.severity != "warning":
            return False
        if i.code == "price_not_configured":
            return unknown_role or i.path in paths
        return i.code in ("cost_missing", "cost_stale") and (unknown_role or i.path in cost_paths)

    return [i.model_copy(update={"severity": "error"}) if upgrade(i) else i for i in found]


def calculate_quote(request: QuoteRequest, config: SoftwareDevelopmentConfig, costs: CostSnapshot) -> QuoteResult:
    choices = resolve_choices(request, config)
    kind = choices.kind
    note = _note(config, kind)
    quantities = {d.key: request.quantities[d.key] for d in config.drivers if d.key in request.quantities}

    def closed(found: list[Issue]) -> QuoteResult:
        return _result(config, costs, request, state="invalid", quantities=quantities, issues=found, assumptions=[note])

    # 1. The configuration, the choices and the request.
    issues: list[Issue] = _selected_errors(request, config, list(validate_config(config, costs).issues))
    if size_issue(config) is not None:
        return closed(issues)
    issues += choices.issues
    issues += _request_issues(request, config, costs)
    values, quantity_issues = _known_values(request, config)
    issues += quantity_issues
    if _fatal(issues):
        return closed(issues)

    # 2. Which planning items are priced, and which drivers they use or still need.
    drivers: dict[str, ScopeDriver] = {d.key: d for d in config.drivers}
    first_only = assessment_first(config, kind, request.quantities)
    plan = _plan(config, values, kind, choices.tier, first_only)
    selected = set(request.selected_optional)
    blocks = [] if first_only else [b for b in config.capacity_blocks if b.key in selected]
    tms = [] if first_only else [t for t in config.time_and_materials if t.key in selected]
    line_drivers = [b.expected_hours_driver for b in blocks if b.expected_hours_driver] + [t.hours_driver for t in tms]
    used = set(plan.used) | {key for key in line_drivers if key in values}
    unknown_lines = [key for key in line_drivers if key not in values]

    for key in sorted(plan.missing) + [k for k in dict.fromkeys(unknown_lines) if drivers[k].required and k not in plan.missing]:
        driver, path = drivers[key], f"quantities/{key}"
        severity = "error" if driver.required and request.mode == "firm" else "warning"
        issues.append(_issue(path, "quantity_unknown", f"The quantity of '{driver.label}' is not known.", f"Enter the quantity at {path}.", severity))
    evidence_keys = {config.assessment.repos_driver, config.assessment.access_flag} if first_only else set()
    for driver in config.drivers:  # a firm quote refuses an unconfirmed required driver it uses, as Managed Services does
        entry = request.quantities.get(driver.key)
        if (request.mode == "firm" and driver.required and driver.key in used and driver.key not in evidence_keys
                and entry is not None and entry.source in ("extracted", "estimated")):
            path = f"quantities/{driver.key}"
            issues.append(_issue(path, "quantity_not_confirmed", f"The quantity of '{driver.label}' is {entry.source}, not confirmed.",
                                 f"Confirm the quantity at {path}, or quote it as an indicative estimate."))
    if _fatal(issues):
        return closed(issues)

    # 3. Assumptions and the assessment-first issues.
    assumptions = [note]
    for driver in config.drivers:
        entry = request.quantities.get(driver.key)
        if driver.key in used and entry is not None and entry.source in ("estimated", "derived", "extracted"):
            assumptions.append(f"{driver.label} ({_shown(values[driver.key])} {driver.unit}) is {entry.source}, not confirmed.")
    for key in dict.fromkeys(sorted(plan.missing) + unknown_lines):
        assumptions.append(f"{drivers[key].label} is unknown; lines that depend on it are not priced.")
    if first_only:
        repos = config.assessment.repos_driver
        evidence_path = config.assessment.access_flag if _repos_confirmed(config, request) else repos
        issues.append(_issue(f"quantities/{evidence_path}", "assessment_first",
                             "Repository evidence is not confirmed, so only the assessment is priced.",
                             f"Confirm quantities/{repos} and quantities/{config.assessment.access_flag} to price the full engagement.",
                             "warning"))
        names = plan.unpriced + [b.name for b in config.capacity_blocks if b.key in selected] + [
            t.name for t in config.time_and_materials if t.key in selected]
        if names:
            issues.append(_issue("planning", "conditional_scope",
                                 f"Conditional on confirmed repository access and not priced: {', '.join(names)}.",
                                 "Confirm the repository evidence to price these.", "info"))

    if plan.missing:  # the planning fee cannot be sized yet: nothing is priced
        return _result(config, costs, request, state="needs_input", quantities=quantities, issues=issues, assumptions=assumptions)

    # 4. Lines.
    policy = RoundingPolicy(mode=config.policies.rounding)
    discount = request.discount_percent
    roles = {r.key: r for r in config.roles}

    def hourly(role_key: str) -> Decimal | None:
        entry = costs.entries.get(f"role:{roles[role_key].labor_role}")
        return None if entry is None else entry.unit_cost

    def discounted(path: str, amount: Decimal) -> Decimal:
        return amount if discount == 0 else round_money(_guard(path, apply_discount, amount, discount), policy)

    def cost_of(path: str, hours: Decimal, role_key: str) -> Decimal | None:
        unit = hourly(role_key)
        return None if unit is None else _guard(path, lambda: round_money(_mul(hours, unit)))

    lines: list[PricedLine] = []
    try:
        # validate_config already refuses these as errors; they are checked again so no default ever stands in
        rate = _need(f"roles/{config.roles.index(config.rate_role())}/bill_rate", config.rate_role().bill_rate, "planning_rate_not_set")
        price = _guard("quantities", price_planning, config.planning, dict(values), kind=kind, tier=plan.tier, billing=choices.billing,
                       rate=rate, only_items=plan.items)
        lines.append(_priced("planning_fee", "Planning", "planning", "one_time", Decimal(price.billed_hours), "hour", rate,
                             discounted("planning", price.fee), cost_of("planning", price.raw_hours, config.planning.rate_role),
                             optional=False))
        lines += [_priced(f"planning:{p.key}", p.label, p.group, "one_time", p.hours, "hour", _ZERO, _ZERO, None,
                          optional=False, included_in="planning_fee") for p in price.lines]
        overages: list[PricedLine] = []
        for block in blocks:
            path = f"capacity_blocks/{config.capacity_blocks.index(block)}"
            included = _need(f"{path}/included_hours", block.included_hours)
            block_price = _need(f"{path}/block_price", block.block_price)
            expected = values.get(block.expected_hours_driver) if block.expected_hours_driver else None
            hours = expected if expected is not None and expected > included else included
            amount = discounted(path, block_price)
            lines.append(_priced(f"block:{block.key}", block.name, "capacity", "recurring_monthly", _ONE, "month", amount, amount,
                                 cost_of(path, hours, block.role), optional=True))
            if expected is not None and expected > included:
                over_rate = _need(f"{path}/overage_rate",
                                  block.overage_rate if block.overage_rate is not None else roles[block.role].bill_rate)
                extra = _guard(path, overage_hours, expected, included)
                charge = round_money(_guard(path, overage_charge, expected, included, over_rate), policy)
                # the labor stays on the block line: the overage carries no cost of its own
                overages.append(_priced(f"overage:{block.key}", f"{block.name} overage", "capacity", "usage", extra, "hour",
                                        over_rate, charge, _ZERO, optional=True))
        lines += overages
        for tm in tms:
            hours = values.get(tm.hours_driver)
            if hours is None:
                continue
            path = f"time_and_materials/{config.time_and_materials.index(tm)}"
            bill_rate = _need(f"roles/{config.roles.index(roles[tm.role])}/bill_rate", roles[tm.role].bill_rate)
            amount = round_money(_guard(path, _mul, hours, bill_rate), policy)
            lines.append(_priced(f"tm:{tm.key}", tm.name, "time_and_materials", "usage", hours, "hour", bill_rate, amount,
                                 cost_of(path, hours, tm.role), optional=True))

        # 5. Totals: the Managed Services formulas.
        one_time = recurring = usage = one_time_cost = recurring_cost = _ZERO
        for line in lines:
            if line.included_in is not None:
                continue
            if line.billing == "one_time":
                one_time, one_time_cost = _add(one_time, line.amount), _add(one_time_cost, line.cost or _ZERO)
            else:
                recurring_cost = _add(recurring_cost, line.cost or _ZERO)
                if line.billing == "usage":
                    usage = _add(usage, line.amount)
                else:
                    recurring = _add(recurring, line.amount)
        term = request.term_months
        contract = None if term is None else _add(_mul(recurring, Decimal(term)), one_time)
        first_year = _add(_mul(recurring, Decimal(min(12, term or 12))), one_time)

        # 6. Internal economics: margins over every priced line, the one-time fee included (record 11).
        priced = [line for line in lines if line.included_in is None]
        sums: dict[str, tuple[Decimal, Decimal | None]] = {}
        for line in priced:
            revenue, cost = sums.get(line.category, (_ZERO, _ZERO))
            sums[line.category] = (_add(revenue, line.amount), None if cost is None or line.cost is None else _add(cost, line.cost))
        by_category = {category: None if cost is None else _guard(f"categories/{category}", margin_of, revenue, cost)
                       for category, (revenue, cost) in sums.items()}
        blended = _guard("totals", blended_margin, [(line.amount, line.cost) for line in priced])
    except _Refused as refused:
        return closed(issues + [_refusal_issue(refused)])
    except (InvalidOperation, Overflow):
        return closed(issues + [_issue("totals", "number_out_of_range", OUT_OF_RANGE, "Reduce the quantities.")])

    weeks = price.timeline_weeks
    assumptions.insert(1, f"Planning runs about {weeks} {'week' if weeks == 1 else 'weeks'}.")
    if first_only:
        assumptions.append(ASSESSMENT_FIRST_ASSUMPTION)
    rules = config.planning.rules
    if price.outside_historical_band and rules.historical_fee_band_low is not None and rules.historical_fee_band_high is not None:
        issues.append(_issue("planning/rules", "planning_fee_outside_historical_band",
                             "The planning fee is outside this offering's historical fee band.",
                             "Check the scope quantities against past engagements.", "info"))

    floor = config.policies.margin_floor  # as Managed Services: over every priced line, the one-time fee included
    if blended is not None and floor is not None and blended < floor:
        issues.append(_issue("policies/margin_floor", "margin_below_floor",
                             "The blended margin after discount is below this offering's margin floor.",
                             "Lower the discount, raise the price, or have it approved.", "approval_required"))
    elif blended is None and floor is not None and discount > 0:
        issues.append(_issue("policies/margin_floor", "margin_unverifiable",
                             "The blended margin after discount cannot be worked out, so this offering's margin floor cannot be checked.",
                             "Enter the missing costs, or have the discount approved.", "approval_required"))

    if any(i.code == "quantity_unknown" for i in issues):
        state = "needs_input"
    elif any(i.severity == "approval_required" for i in issues):
        state = "needs_approval"
    else:
        state = "calculated"
    return _result(
        config, costs, request, state=state, quantities=quantities, issues=issues, assumptions=assumptions,
        workload=estimate_workload(request, config, costs), lines=lines,
        totals=QuoteTotals(recurring_monthly=recurring, one_time=one_time, usage_estimate_monthly=usage, term_months=term,
                           contract_value=contract, first_year_value=first_year),
        internal=InternalEconomics(recurring_monthly_cost=recurring_cost, one_time_cost=one_time_cost, margin_by_category=by_category,
                                   blended_margin=blended, break_even_monthly_labor_hours=None, commitment_exposure=_ZERO))


def _repos_confirmed(config: SoftwareDevelopmentConfig, request: QuoteRequest) -> bool:
    """Whether the repository count alone is evidence (so the missing evidence is the access flag)."""
    repos = request.quantities.get(config.assessment.repos_driver)
    return repos is not None and repos.source in ("confirmed", "inventory") and repos.value is not None and repos.value > 0
