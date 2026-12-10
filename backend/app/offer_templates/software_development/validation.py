"""Software development configuration validation (Plan 3, spec section 5).

Reports every problem of a configuration as an Issue; never raises for member-supplied numbers. Messages and
remediations name fields and keys, never a cost, margin, rate or fee figure.
"""

from decimal import Decimal

from app.offer_templates.contracts import CostSnapshot, Issue, ValidationResult
from app.offer_templates.managed_services.validation import (
    MAX_ACTIVITIES,
    MAX_COMPONENTS,
    MAX_TERMS_ENTRIES,
    _issue,
    _margin,
    _number,
)
from app.offer_templates.software_development.config import SoftwareDevelopmentConfig

_SECTION_ORDER = {"roles": 0, "planning": 1, "capacity_blocks": 2, "time_and_materials": 3, "policies": 4, "terms": 5}


def _order(issue: Issue) -> tuple[int, int]:
    parts = issue.path.split("/")
    return _SECTION_ORDER.get(parts[0], len(_SECTION_ORDER)), int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else -1


def size_issue(config: SoftwareDevelopmentConfig) -> Issue | None:
    """The refusal of a configuration above a size cap, or None. The caps are Managed Services': planning items and
    drivers count as its activities, roles, blocks and time-and-materials lines as its components."""
    if len(config.planning.items) > MAX_ACTIVITIES or len(config.drivers) > MAX_ACTIVITIES:
        return _issue("planning/items", "too_many_activities", "The configuration has more planning items or drivers than the template supports.",
                      "Remove planning items or drivers from the configuration.")
    if len(config.roles) + len(config.capacity_blocks) + len(config.time_and_materials) > MAX_COMPONENTS:
        return _issue("roles", "too_many_components", "The configuration has more roles, capacity blocks or time-and-materials lines than the template supports.",
                      "Remove roles, capacity blocks or time-and-materials lines from the configuration.")
    if len(config.terms.exclusions) > MAX_TERMS_ENTRIES:
        return _issue("terms/exclusions", "too_many_terms_entries", "The configuration has more exclusions than the template supports.",
                      "Remove exclusions from the terms.")
    return None


def _cost_snapshot_rules(out: list[Issue], config: SoftwareDevelopmentConfig, costs: CostSnapshot) -> None:
    """Every role a priced line uses needs a current cost, keyed `role:<labor_role>`."""
    used = {config.planning.rate_role, *(b.role for b in config.capacity_blocks), *(t.role for t in config.time_and_materials)}
    refs: dict[str, str] = {}  # snapshot key -> path of the first role that uses it
    for i, r in enumerate(config.roles):
        if r.key in used:
            refs.setdefault(f"role:{r.labor_role}", f"roles/{i}/labor_role")
    block = config.policies.missing_cost == "block"
    required = f"role:{config.rate_role().labor_role}"  # a cost only optional lines use is a warning until one is selected
    for key, path in refs.items():
        severity = "error" if block and key == required else "warning"
        entry = costs.entries.get(key)
        if entry is None or entry.unit_cost is None:
            out.append(_issue(path, "cost_missing", "The labor role has no usable cost.",
                              f"Add a current cost for it, or correct {path}.", severity))
        elif entry.stale:
            out.append(_issue(path, "cost_stale", "The labor role has a cost that is out of date.",
                              "Record a current cost for it.", severity))
    for issue in costs.mixed_currency(config.currency):
        key = issue.path.removeprefix("cost_snapshot/entries/")
        if key in refs:
            out.append(issue.model_copy(update={"path": refs[key]}))


def validate_config(config: SoftwareDevelopmentConfig, costs: CostSnapshot) -> ValidationResult:
    oversized = size_issue(config)
    if oversized is not None:
        return ValidationResult(issues=[oversized])
    out: list[Issue] = []

    rate_role = config.planning.rate_role
    for i, r in enumerate(config.roles):
        path = f"roles/{i}/bill_rate"
        if r.bill_rate is None:
            if r.key == rate_role:
                out.append(_issue(path, "planning_rate_not_set", "The planning rate role has no bill rate.", f"Set {path}."))
            elif any(t.role == r.key for t in config.time_and_materials):
                out.append(_issue(path, "price_not_configured", "A time-and-materials role has no bill rate.", f"Set {path}.",
                                  "warning"))  # an error only when the line is selected (quote.py)
        else:
            _number(out, path, r.bill_rate, "price_not_configured", "The bill rate", positive=True)

    rules = config.planning.rules
    for name in ("review_iteration_pct", "historical_fee_band_low", "historical_fee_band_high"):
        value = getattr(rules, name)
        if value is not None and value < 0:
            out.append(_issue(f"planning/rules/{name}", "negative_amount", f"The planning rule {name} cannot be negative.",
                              f"Set planning/rules/{name} to zero or a positive number."))
    for name in ("program_threshold_hours", "audit_sprint_threshold_hours"):
        if getattr(rules, name) < 0:
            out.append(_issue(f"planning/rules/{name}", "negative_quantity", f"The planning rule {name} cannot be negative.",
                              f"Set planning/rules/{name} to zero or a positive number of hours."))
    for i, item in enumerate(config.planning.items):
        for name in ("fixed_hours", "unit_hours"):
            if getattr(item, name) < 0:
                out.append(_issue(f"planning/items/{i}/{name}", "negative_amount", f"The item's {name} cannot be negative.",
                                  f"Set planning/items/{i}/{name} to zero or a positive number."))

    for i, b in enumerate(config.capacity_blocks):
        if b.block_price is None or b.included_hours is None:
            out.append(_issue(f"capacity_blocks/{i}", "price_not_configured", "The capacity block has no block price or no included hours.",
                              f"Set capacity_blocks/{i}/block_price and capacity_blocks/{i}/included_hours.",
                              "warning"))  # an error only when the block is selected (quote.py)
        for name in ("included_hours", "block_price", "overage_rate"):
            value = getattr(b, name)
            if value is not None and value < 0:
                out.append(_issue(f"capacity_blocks/{i}/{name}", "negative_amount", f"The capacity block's {name} cannot be negative.",
                                  f"Set capacity_blocks/{i}/{name} to zero or a positive number."))

    _cost_snapshot_rules(out, config, costs)

    policies = config.policies
    _margin(out, "policies/margin_floor", policies.margin_floor, "The margin floor", required=False)
    if policies.max_discount_percent is not None and not 0 <= policies.max_discount_percent <= 100:
        out.append(_issue("policies/max_discount_percent", "discount_out_of_range", "The maximum discount must be from 0 to 100 percent.",
                          "Set policies/max_discount_percent between 0 and 100."))
    if policies.stale_cost_days is not None and policies.stale_cost_days < 0:
        out.append(_issue("policies/stale_cost_days", "negative_quantity", "The stale-cost age cannot be negative.",
                          "Set policies/stale_cost_days to zero or a positive number of days."))
    due: Decimal | None = config.terms.due_at_signing_percent
    if due is not None and not 0 <= due <= 100:
        out.append(_issue("terms/due_at_signing_percent", "percent_out_of_range", "The share due at signing must be from 0 to 100 percent.",
                          "Set terms/due_at_signing_percent between 0 and 100."))
    return ValidationResult(issues=sorted(out, key=_order))
