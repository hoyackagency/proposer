"""Managed Services configuration validation (design record 5.4, 9.4, 9.10 and 9.11).

Reports every problem of a configuration as an Issue; never raises for member-supplied numbers. Issue messages and
remediations name fields and keys, never a cost, margin or other figure.
"""

import re
from decimal import Decimal, InvalidOperation, Overflow
from typing import NamedTuple

from app.offer_templates.contracts import MAX_COMPLEXITY_FACTORS, CostSnapshot, Issue, MarginDefaults, ValidationResult
from app.offer_templates.managed_services.config import (
    CatalogCost,
    Component,
    DriverQuantity,
    ExcessQuantity,
    FixedAmount,
    FixedCost,
    FixedQuantity,
    FixedRate,
    HoursBlock,
    Included,
    ManagedServicesConfig,
    ON_CALL,
    Markup,
    PassThrough,
    PercentOfSubtotal,
    PooledCost,
    ServiceTerms,
    TargetMargin,
    UnitRates,
)
from app.offer_templates.shared import RuleError
from app.offer_templates.shared.commitments import commitment_exposure
from app.offer_templates.shared.dependencies import validate_graph
from app.offer_templates.shared.tiers import graduated_price, volume_price

NOT_CONFIGURED_CODES = ("price_not_configured", "cost_not_configured", "labor_not_configured", "cost_missing",
                        "tier_price_missing")
CONFIG_ISSUE_CODES = NOT_CONFIGURED_CODES + (
    "cost_stale", "mixed_currency", "dependency_cycle", "excludes_dependency", "excluded_together",
    "dependency_not_selected", "duplicate_allocation_key", "margin_out_of_range", "markup_negative",
    "negative_quantity", "negative_amount", "tiers_invalid", "discount_out_of_range", "term_invalid",
    "cadence_mismatch", "uncovered_commitment", "coverage_not_staffed", "too_many_components", "too_many_dependencies",
    "too_many_activities", "complexity_cap_invalid",
    "too_many_complexity_factors", "coverage_conflict", "priority_targets_inverted", "price_adjustment_incomplete",
    "early_termination_incomplete", "eligibility_range_invalid", "too_many_terms_entries", "onboarding_not_one_time",
    "fee_base_invalid", "fee_quantity_invalid")

MAX_COMPONENTS = 500  # the dependency closure is O(edges * components); a member-sized configuration cannot drive it
MAX_DEPENDENCY_EDGES = 5000  # depends_on plus excludes entries over all components, and each list is capped at MAX_COMPONENTS
MAX_ACTIVITIES = 2000  # each activity is a workload line, a cost lookup and possibly an issue; a member-sized list cannot drive them
MAX_TERMS_ENTRIES = 100  # priorities, eligibility technologies and eligibility regions; each is a list a member-sized request could grow
MAX_TERM_MONTHS = 600  # fifty years; a term above it is refused as term_invalid before any rule sizes a list from it

_ALWAYS_ON_CALL = re.compile(r"24\s*[/x]\s*7", re.IGNORECASE)
_SECTION_ORDER = {"components": 0, "activities": 1, "complexity_factors": 2, "package": 3, "policies": 4, "terms": 5, "eligibility": 6}
_GRAPH_REMEDIATION = {
    "dependency_cycle": "Remove one depends_on entry, or one in_component reference, in the cycle.",
    "excludes_dependency": "Remove the excludes entry or the dependency between the two components.",
    "dependency_not_selected": "Make the required component optional too, or make the component it needs required.",
    "excluded_together": "Make one of the two components optional, or remove the excludes entry.",
}


class GraphInputs(NamedTuple):
    nodes: list[str]
    depends_on: dict[str, list[str]]
    excludes: dict[str, list[str]]
    required: frozenset[str]


def graph_inputs(config: ManagedServicesConfig) -> GraphInputs:
    """The arguments `validate_graph` takes for a configuration; a price included in a component is a dependency on it."""
    depends_on: dict[str, list[str]] = {}
    for c in config.components:
        edges = list(dict.fromkeys(c.depends_on))  # a repeated entry costs nothing
        if isinstance(c.price, Included) and c.price.in_component != "package":
            edges.append(c.price.in_component)
        depends_on[c.key] = list(dict.fromkeys(edges))
    return GraphInputs(
        nodes=[c.key for c in config.components],
        depends_on=depends_on,
        excludes={c.key: list(dict.fromkeys(c.excludes)) for c in config.components},
        required=frozenset(c.key for c in config.in_quote([])),
    )


def too_many_dependencies(config: ManagedServicesConfig) -> bool:
    """True when a dependency or exclusion list is longer than the component cap, or the lists together exceed the edge cap."""
    total = 0
    for c in config.components:
        if len(c.depends_on) > MAX_COMPONENTS or len(c.excludes) > MAX_COMPONENTS:
            return True
        total += len(c.depends_on) + len(c.excludes)
    return total > MAX_DEPENDENCY_EDGES


def charging_key(config: ManagedServicesConfig, component_key: str) -> str:
    """The line that charges for a component: follow `in_component` to "package" or a component with its own price."""
    by_key = {c.key: c for c in config.components}
    seen: set[str] = set()
    key = component_key
    while key != "package" and key not in seen:
        seen.add(key)
        component = by_key.get(key)
        if component is None or not isinstance(component.price, Included):
            return key
        key = component.price.in_component
    return key if key == "package" else component_key  # a cycle (reported by validation) charges nowhere else


def exposure_of(component: Component, terms: ServiceTerms, *, unit_cost: Decimal, quantity: Decimal) -> Decimal:
    """Supplier commitment exposure of one component under the customer's terms (zero without supplier terms)."""
    if component.supplier is None:
        return Decimal(0)
    return commitment_exposure(
        component.supplier, unit_cost=unit_cost, quantity=quantity,
        customer_term_months=terms.customer_term_months, customer_billing=terms.customer_billing,
        customer_can_reduce=terms.customer_can_reduce_quantities)


def _issue(path: str, code: str, message: str, remediation: str, severity: str = "error") -> Issue:
    return Issue(path=path, code=code, severity=severity, message=message, remediation=remediation)  # type: ignore[arg-type]


def _order(issue: Issue) -> tuple[int, int]:
    parts = issue.path.split("/")
    return _SECTION_ORDER.get(parts[0], len(_SECTION_ORDER)), int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else -1


def _term_bad(months: int | None) -> bool:
    return months is not None and not 1 <= months <= MAX_TERM_MONTHS


def _number(out: list[Issue], path: str, value: Decimal | None, missing: str, what: str, *, positive: bool = False) -> None:
    """A required number: unset is `missing`, below zero (at or below, when `positive`) is negative_amount."""
    if value is None:
        out.append(_issue(path, missing, f"{what} is not set.", f"Set {path}."))
    elif value < 0 or (positive and value == 0):
        out.append(_issue(path, "negative_amount", f"{what} must be above zero." if positive else f"{what} cannot be negative.",
                          f"Set {path} to {'a positive' if positive else 'zero or a positive'} number."))


def _margin(out: list[Issue], path: str, value: Decimal | None, what: str, *, required: bool) -> None:
    if value is None:
        if required:
            out.append(_issue(path, "price_not_configured", f"{what} is not set.", f"Set {path}."))
    elif value < 0 or value >= 1:
        out.append(_issue(path, "margin_out_of_range", f"{what} must be zero or more and below one.",
                          f"Set {path} to a fraction from 0 up to, not including, 1."))


def margin_for(defaults: MarginDefaults, own: Decimal | None, component: Component | None):
    """A margin price's margin and where it came from (None, None: nothing sets one). The package line (component
    None) takes only its own margin or the organization's default; a component also takes its catalog item's margin
    (when its cost is a catalog cost, by its cost key) and its category's."""
    if component is None:
        return defaults.resolve(own)
    return defaults.resolve(own, category=component.category,
                            catalog_key=component.cost_key if isinstance(component.cost, CatalogCost) else None)


def _quantity_rules(out: list[Issue], i: int, c: Component) -> None:
    rule, base = c.quantity, f"components/{i}/quantity"
    if isinstance(rule, DriverQuantity):
        field, value = "multiplier", rule.multiplier
    elif isinstance(rule, ExcessQuantity):
        field, value = "allowance_per_unit", rule.allowance_per_unit
    else:
        field, value = "quantity", rule.quantity
    if value < 0:
        out.append(_issue(f"{base}/{field}", "negative_quantity", f"The quantity rule's {field} cannot be negative.",
                          f"Set {base}/{field} to zero or a positive number."))


def _price_rules(out: list[Issue], i: int, c: Component, defaults: MarginDefaults) -> None:
    price, base = c.price, f"components/{i}/price"
    if isinstance(price, FixedRate):
        if price.tiers:
            for k, tier in enumerate(price.tiers):
                if tier.unit_price is not None and tier.unit_price < 0:
                    out.append(_issue(f"{base}/tiers/{k}/unit_price", "negative_amount", "A tier price cannot be negative.",
                                      f"Set {base}/tiers/{k}/unit_price to zero or a positive number."))
            try:
                (graduated_price if price.tier_mode == "graduated" else volume_price)(Decimal(0), price.tiers)
            except RuleError as error:
                code = error.code if error.code in ("tiers_invalid", "tier_price_missing") else "tiers_invalid"
                message = ("Every tier needs a unit price." if code == "tier_price_missing"
                           else "The tiers must each end above the one before, and only the last can be open-ended.")
                out.append(_issue(f"{base}/tiers", code, message, f"Fix the tiers at {base}/tiers."))
            except (InvalidOperation, Overflow):
                out.append(_issue(f"{base}/tiers", "tiers_invalid", "The tiers cannot be evaluated.", f"Fix the tiers at {base}/tiers."))
        else:
            _number(out, f"{base}/unit_price", price.unit_price, "price_not_configured", "The unit price")
        if price.minimum_units is not None and price.minimum_units < 0:
            out.append(_issue(f"{base}/minimum_units", "negative_quantity", "The minimum units cannot be negative.",
                              f"Set {base}/minimum_units to zero or a positive number."))
    elif isinstance(price, FixedAmount):
        _number(out, f"{base}/amount", price.amount, "price_not_configured", "The amount")
    elif isinstance(price, HoursBlock):
        if c.billing == "usage":  # a block is a fixed charge per month (or once): it cannot be metered
            out.append(_issue(f"{base}", "cadence_mismatch", "An hours block cannot be billed as usage.",
                              f"Bill the component at {base} monthly or one time, or price it another way."))
        _number(out, f"{base}/included_hours", price.included_hours, "price_not_configured", "The included hours")
        _number(out, f"{base}/block_price", price.block_price, "price_not_configured", "The block price")
        _number(out, f"{base}/overage_rate", price.overage_rate, "price_not_configured", "The overage rate")
    elif isinstance(price, PercentOfSubtotal):
        _number(out, f"{base}/percent", price.percent, "price_not_configured", "The fee percent")
    elif isinstance(price, TargetMargin):
        _margin(out, f"{base}/margin", margin_for(defaults, price.margin, c)[0], "The margin", required=True)
    elif isinstance(price, Markup):
        if price.markup is None:
            out.append(_issue(f"{base}/markup", "price_not_configured", "The markup is not set.", f"Set {base}/markup."))
        elif price.markup < 0:
            out.append(_issue(f"{base}/markup", "markup_negative", "The markup cannot be negative.",
                              f"Set {base}/markup to zero or a positive fraction."))


def _fee_rules(out: list[Issue], config: ManagedServicesConfig) -> None:
    """A fee is one line of fixed quantity 1, billed recurring or one time with no onboarding treatment, on a base of
    other (non-fee) lines billed the same way after onboarding treatment (an amortized one-time line is monthly)."""
    by_key = {c.key: c for c in config.components}
    for i, c in enumerate(config.components):
        if not isinstance(c.price, PercentOfSubtotal):
            continue
        base = f"components/{i}"
        if not (isinstance(c.quantity, FixedQuantity) and c.quantity.quantity == 1):
            out.append(_issue(f"{base}/quantity", "fee_quantity_invalid", "A fee is one line, so its quantity must be fixed at 1.",
                              f"Set {base}/quantity to a fixed quantity of 1."))
        if c.billing == "usage":
            out.append(_issue(f"{base}/billing", "fee_base_invalid", "A fee cannot be billed by usage.",
                              f"Bill the fee monthly or one time at {base}/billing."))
        if c.onboarding != "charge":
            out.append(_issue(f"{base}/onboarding", "fee_base_invalid", "A fee cannot be waived or amortized.",
                              f"Set {base}/onboarding to charge."))
        for j, key in enumerate(c.price.base):
            path = f"{base}/price/base/{j}"
            if key == "package":
                if config.package is None:
                    out.append(_issue(path, "fee_base_invalid", "The fee's base names the package, which is not priced.",
                                      f"Remove it from {base}/price/base, or set the package price."))
                elif c.effective_billing != "recurring_monthly":
                    out.append(_issue(path, "fee_base_invalid", "The fee's base line is billed differently from the fee.",
                                      f"Bill the fee like the lines in {base}/price/base, or change the base."))
                continue
            target = by_key.get(key)
            if target is None:
                out.append(_issue(path, "fee_base_invalid", "The fee's base names a component that is not in the offering.",
                                  f"Name a component key at {path}."))
            elif target.is_fee:
                out.append(_issue(path, "fee_base_invalid", "A fee cannot be the base of a fee.",
                                  f"Name a component that is not a fee at {path}."))
            elif target.effective_billing != c.effective_billing:
                out.append(_issue(path, "fee_base_invalid", "The fee's base line is billed differently from the fee.",
                                  f"Bill the fee like the lines in {base}/price/base, or change the base."))


def _cost_rules(out: list[Issue], i: int, c: Component) -> None:
    cost, base = c.cost, f"components/{i}/cost"
    if isinstance(cost, FixedCost):
        _number(out, f"{base}/unit_cost", cost.unit_cost, "cost_not_configured", "The unit cost")
    elif isinstance(cost, PooledCost):
        _number(out, f"{base}/monthly_cost", cost.monthly_cost, "cost_not_configured", "The monthly cost")
        _number(out, f"{base}/denominator", cost.denominator, "cost_not_configured", "The denominator", positive=True)


def _supplier_rules(out: list[Issue], i: int, c: Component) -> None:
    supplier, base = c.supplier, f"components/{i}/supplier"
    if supplier is None:
        return
    if supplier.minimum_quantity is not None and supplier.minimum_quantity < 0:
        out.append(_issue(f"{base}/minimum_quantity", "negative_quantity", "The supplier minimum cannot be negative.",
                          f"Set {base}/minimum_quantity to zero or a positive number."))
    if supplier.term_months is not None and (supplier.term_months < 0 or supplier.term_months > MAX_TERM_MONTHS):
        out.append(_issue(f"{base}/term_months", "term_invalid", "The supplier term is outside the supported range.",
                          f"Set {base}/term_months to a whole number of months in the supported range."))


def _feeds_priced(config: ManagedServicesConfig, by_key: dict[str, Component], key: str) -> bool:
    """True when a cost under this line feeds a margin, markup or pass-through price (own, included-in, or the package's)."""
    seen: set[str] = set()
    while True:
        if key == "package":
            return config.package is not None and isinstance(config.package.price, (TargetMargin, Markup))
        component = by_key.get(key)
        if component is None or key in seen:
            return False
        seen.add(key)
        if isinstance(component.price, (TargetMargin, Markup, PassThrough)):
            return True
        if not isinstance(component.price, Included):
            return False
        key = component.price.in_component


def _cost_snapshot_rules(out: list[Issue], config: ManagedServicesConfig, costs: CostSnapshot) -> None:
    by_key = {c.key: c for c in config.components}
    refs: dict[str, tuple[str, bool]] = {}  # snapshot key -> (path of the first reference, feeds a price that needs the cost)
    for i, c in enumerate(config.components):
        if isinstance(c.cost, CatalogCost):
            feeds = _feeds_priced(config, by_key, c.key)
            path, before = refs.get(c.cost_key, (f"components/{i}/cost", False))
            refs[c.cost_key] = (path, before or feeds)
    for i, a in enumerate(config.activities):
        if a.role_key.strip():
            feeds = _feeds_priced(config, by_key, a.covered_by)
            path, before = refs.get(f"role:{a.role_key}", (f"activities/{i}/role_key", False))
            refs[f"role:{a.role_key}"] = (path, before or feeds)
    block = config.policies.missing_cost == "block"
    for key, (path, feeds) in refs.items():
        entry = costs.entries.get(key)
        what = "The labor role" if key.startswith("role:") else "The catalog cost"
        if entry is None or entry.unit_cost is None:
            out.append(_issue(path, "cost_missing", f"{what} has no usable cost.",
                              f"Add a current cost for it, or correct {path}.", "error" if block or feeds else "warning"))
        elif entry.stale:
            out.append(_issue(path, "cost_stale", f"{what} has a cost that is out of date.",
                              "Record a current cost for it.", "error" if block else "warning"))
    for issue in costs.mixed_currency(config.currency):
        key = issue.path.removeprefix("cost_snapshot/entries/")
        if key in refs:
            out.append(issue.model_copy(update={"path": refs[key][0]}))


def _graph_rules(out: list[Issue], config: ManagedServicesConfig) -> None:
    nodes, depends_on, excludes, required = graph_inputs(config)
    for issue in validate_graph(nodes, depends_on, excludes, selected=required):
        out.append(issue.model_copy(update={"remediation": _GRAPH_REMEDIATION.get(issue.code, "Fix the component keys.")}))


def _allocation_keys(out: list[Issue], config: ManagedServicesConfig) -> None:
    seen: set[str] = set()
    for j, c in enumerate(config.components):
        if c.cost_key in seen:
            out.append(_issue(f"components/{j}/allocation_key", "duplicate_allocation_key",
                              f"The cost key '{c.cost_key}' is already used by an earlier component.",
                              f"Set a different allocation_key at components/{j}/allocation_key."))
        seen.add(c.cost_key)


def _cadence_rules(out: list[Issue], config: ManagedServicesConfig) -> None:
    by_key = {c.key: c for c in config.components}
    for i, c in enumerate(config.components):
        if isinstance(c.price, Included):
            target = "recurring_monthly" if c.price.in_component == "package" else getattr(by_key.get(c.price.in_component), "billing", None)
            if target is not None and target != c.billing:
                out.append(_issue(f"components/{i}/price/in_component", "cadence_mismatch",
                                  "A component cannot be included in one that is billed differently.",
                                  f"Bill the component like the one it is included in, or change components/{i}/price."))
    for i, a in enumerate(config.activities):
        covering = None if a.covered_by == "package" else by_key.get(a.covered_by)
        billing = "recurring_monthly" if a.covered_by == "package" else getattr(covering, "billing", None)
        if billing is None:
            continue
        if (a.cadence == "monthly" and billing == "one_time") or (a.cadence == "one_time" and billing != "one_time"):
            out.append(_issue(f"activities/{i}/covered_by", "cadence_mismatch",
                              "An activity's cadence does not match the billing of the line that covers it.",
                              f"Cover the activity with a line billed the same way, or change activities/{i}/cadence."))


def commitment_probe(config: ManagedServicesConfig, terms: ServiceTerms | None = None,
                     keys: set[str] | None = None) -> list[Issue]:
    """`uncovered_commitment` for each component (in `keys`, when given) whose supplier commitment is not covered under
    `terms` (the configuration's by default), probed at a unit cost of one: the answer never depends on a cost."""
    out: list[Issue] = []
    _commitment_rules(out, config, terms, keys)
    return out


def _commitment_rules(out: list[Issue], config: ManagedServicesConfig, terms: ServiceTerms | None = None,
                      keys: set[str] | None = None) -> None:
    terms = terms or config.terms
    if _term_bad(terms.customer_term_months):
        return  # the term is reported as term_invalid; no rule sizes anything from it
    severity = "error" if config.policies.commitment_exposure == "block" else "warning"
    for i, c in enumerate(config.components):
        if keys is not None and c.key not in keys:
            continue
        supplier = c.supplier
        if supplier is None or (supplier.term_months is not None and not 0 <= supplier.term_months <= MAX_TERM_MONTHS):
            continue
        if supplier.minimum_quantity is not None and supplier.minimum_quantity < 0:
            continue
        probe = max(Decimal(1), supplier.minimum_quantity or Decimal(1))  # meets the supplier's minimum (record 9.11)
        try:
            exposed = exposure_of(c, terms, unit_cost=Decimal(1), quantity=probe) > 0
        except (RuleError, InvalidOperation, Overflow):
            continue
        if exposed:
            out.append(_issue(f"components/{i}/supplier", "uncovered_commitment",
                              "The supplier commitment is longer or larger than the customer's terms cover.",
                              "Lengthen the customer term, stop quantities being reducible, or shorten the supplier term.",
                              severity))


def size_issue(config: ManagedServicesConfig) -> Issue | None:
    """The refusal of a configuration above a size cap, or None. Checked before anything (cost lookups included) scales
    with the configuration's size."""
    if len(config.components) > MAX_COMPONENTS:
        return _issue("components", "too_many_components", "The configuration has more components than the template supports.",
                      "Remove components from the configuration.")
    if too_many_dependencies(config):
        return _issue("components", "too_many_dependencies", "The configuration has more depends_on or excludes entries than the template supports.",
                      "Remove depends_on or excludes entries from the components.")
    if len(config.activities) > MAX_ACTIVITIES:
        return _issue("activities", "too_many_activities", "The configuration has more labor activities than the template supports.",
                      "Remove activities from the configuration.")
    if len(config.complexity_factors) > MAX_COMPLEXITY_FACTORS or any(len(f.activities) > MAX_ACTIVITIES for f in config.complexity_factors):
        return _issue("complexity_factors", "too_many_complexity_factors",
                      "The configuration has more complexity factors, or activities under one factor, than the template supports.",
                      "Remove complexity factors, or activities from a factor.")
    elig = config.eligibility
    if len(config.terms.priorities) > MAX_TERMS_ENTRIES or (elig is not None and (
            len(elig.technologies) > MAX_TERMS_ENTRIES or len(elig.regions) > MAX_TERMS_ENTRIES)):
        return _issue("terms", "too_many_terms_entries", "The configuration has more priority targets, technologies or regions than the template supports.",
                      "Remove priority targets, or eligibility technologies or regions.")
    return None


def validate_config(config: ManagedServicesConfig, costs: CostSnapshot) -> ValidationResult:
    oversized = size_issue(config)
    if oversized is not None:
        return ValidationResult(issues=[oversized])
    out: list[Issue] = []
    for i, c in enumerate(config.components):
        _quantity_rules(out, i, c)
        _price_rules(out, i, c, costs.margin_defaults)
        _cost_rules(out, i, c)
        _supplier_rules(out, i, c)
        if c.onboarding != "charge" and c.billing != "one_time":
            out.append(_issue(f"components/{i}/onboarding", "onboarding_not_one_time",
                              "Only a one-time component can be waived or amortized.",
                              f"Set components/{i}/onboarding to charge, or bill the component one time."))
    _fee_rules(out, config)
    _allocation_keys(out, config)
    _graph_rules(out, config)
    _cadence_rules(out, config)

    for i, a in enumerate(config.activities):
        if not a.role_key.strip():
            out.append(_issue(f"activities/{i}/role_key", "labor_not_configured", "The activity has no labor role.",
                              f"Set activities/{i}/role_key."))
        for name in type(a.method).model_fields:
            if name in ("kind", "driver"):
                continue
            _number(out, f"activities/{i}/method/{name}", getattr(a.method, name), "labor_not_configured", f"The labor method's {name}")

    uses_package = (any(isinstance(c.price, Included) and c.price.in_component == "package" for c in config.components)
                    or any(a.covered_by == "package" for a in config.activities))
    if config.package is None:
        if uses_package:
            out.append(_issue("package", "price_not_configured", "A component or activity relies on the package price, which is not set.",
                              "Set the package price."))
    else:
        price = config.package.price
        if isinstance(price, TargetMargin):
            _margin(out, "package/price/margin", margin_for(costs.margin_defaults, price.margin, None)[0], "The package margin", required=True)
        elif isinstance(price, Markup):
            if price.markup is None:
                out.append(_issue("package/price/markup", "price_not_configured", "The package markup is not set.",
                                  "Set package/price/markup."))
            elif price.markup < 0:
                out.append(_issue("package/price/markup", "markup_negative", "The package markup cannot be negative.",
                                  "Set package/price/markup to zero or a positive fraction."))
        elif isinstance(price, FixedAmount):
            _number(out, "package/price/amount", price.amount, "price_not_configured", "The package amount")
        elif isinstance(price, UnitRates):
            for k, rate in enumerate(price.rates):
                _number(out, f"package/price/rates/{k}/unit_price", rate.unit_price, "price_not_configured", "The package unit price")
        minimum = config.package.minimum_monthly_revenue
        if minimum is not None and minimum < 0:
            out.append(_issue("package/minimum_monthly_revenue", "negative_amount", "The minimum monthly revenue cannot be negative.",
                              "Set package/minimum_monthly_revenue to zero or a positive number."))

    _cost_snapshot_rules(out, config, costs)

    policies = config.policies
    _margin(out, "policies/margin_floor", policies.margin_floor, "The margin floor", required=False)
    if policies.max_discount_percent is not None and not 0 <= policies.max_discount_percent <= 100:
        out.append(_issue("policies/max_discount_percent", "discount_out_of_range", "The maximum discount must be from 0 to 100 percent.",
                          "Set policies/max_discount_percent between 0 and 100."))
    cap = policies.max_complexity_multiplier
    if cap is not None and cap < 1:
        out.append(_issue("policies/max_complexity_multiplier", "complexity_cap_invalid", "The complexity cap must be one or more.",
                          "Set policies/max_complexity_multiplier to one or a larger number."))
    for i, f in enumerate(config.complexity_factors):
        if f.multiplier is not None and f.multiplier <= 0:
            out.append(_issue(f"complexity_factors/{i}/multiplier", "negative_amount", "A complexity multiplier must be above zero.",
                              f"Set complexity_factors/{i}/multiplier to a positive number."))
    if policies.stale_cost_days is not None and policies.stale_cost_days < 0:
        out.append(_issue("policies/stale_cost_days", "negative_quantity", "The stale-cost age cannot be negative.",
                          "Set policies/stale_cost_days to zero or a positive number of days."))

    terms = config.terms
    if _term_bad(terms.customer_term_months):
        out.append(_issue("terms/customer_term_months", "term_invalid", "The customer term is outside the supported range.",
                          "Set terms/customer_term_months to a whole number of months in the supported range."))
    if _ALWAYS_ON_CALL.search(terms.service_window) and not any(a.category == ON_CALL for a in config.activities):
        out.append(_issue("terms/service_window", "coverage_not_staffed", "Round-the-clock coverage is promised but no on-call activity staffs it.",
                          "Add an on_call activity, or change terms/service_window."))
    if terms.coverage == "always_24x7" and not any(a.category == ON_CALL for a in config.activities):
        out.append(_issue("terms/coverage", "coverage_not_staffed", "Round-the-clock coverage is promised but no on-call activity staffs it.",
                          "Add an on_call activity, or change terms/coverage."))
    if terms.coverage is not None and terms.coverage != "always_24x7" and _ALWAYS_ON_CALL.search(terms.service_window):
        out.append(_issue("terms/coverage", "coverage_conflict", "The service window text promises round-the-clock coverage but the coverage is not.",
                          "Make terms/coverage and terms/service_window agree."))
    for i, p in enumerate(terms.priorities):
        for field in ("response_minutes", "restoration_minutes"):
            value = getattr(p, field)
            if value is not None and value < 0:
                out.append(_issue(f"terms/priorities/{i}/{field}", "negative_quantity", "A priority target cannot be negative.",
                                  f"Set terms/priorities/{i}/{field} to zero or a positive number of minutes."))
        if p.response_minutes is not None and p.restoration_minutes is not None and p.restoration_minutes < p.response_minutes:
            out.append(_issue(f"terms/priorities/{i}", "priority_targets_inverted", "A priority restores before it responds.",
                              f"Check the response and restoration targets at terms/priorities/{i}.", "warning"))
    if terms.price_adjustment == "annual_percent":
        if terms.price_adjustment_percent is None:
            out.append(_issue("terms/price_adjustment_percent", "price_adjustment_incomplete", "An annual percent adjustment has no percent.",
                              "Set terms/price_adjustment_percent, or change terms/price_adjustment."))
    if terms.price_adjustment_percent is not None and terms.price_adjustment_percent < 0:
        out.append(_issue("terms/price_adjustment_percent", "negative_amount", "The price adjustment cannot be negative.",
                          "Set terms/price_adjustment_percent to zero or a positive number."))
    if terms.early_termination == "fixed_fee" and terms.early_termination_fee is None:
        out.append(_issue("terms/early_termination_fee", "early_termination_incomplete", "A fixed early-termination fee has no amount.",
                          "Set terms/early_termination_fee, or change terms/early_termination."))
    if terms.early_termination_fee is not None and terms.early_termination_fee < 0:
        out.append(_issue("terms/early_termination_fee", "negative_amount", "The early-termination fee cannot be negative.",
                          "Set terms/early_termination_fee to zero or a positive number."))
    elig = config.eligibility
    if elig is not None:
        for field in ("min_size", "max_size"):
            value = getattr(elig, field)
            if value is not None and value < 0:
                out.append(_issue(f"eligibility/{field}", "eligibility_range_invalid", "An eligibility size cannot be negative.",
                                  f"Set eligibility/{field} to zero or a positive whole number."))
        if elig.min_size is not None and elig.max_size is not None and elig.min_size > elig.max_size:
            out.append(_issue("eligibility/min_size", "eligibility_range_invalid", "The eligibility minimum size is above the maximum.",
                              "Set eligibility/min_size at or below eligibility/max_size."))
    _commitment_rules(out, config)
    return ValidationResult(issues=sorted(out, key=_order))
