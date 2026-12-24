"""Deterministic pricing for Hoyack planning engagements.

The LLM sizes (emits counts); this module prices. No value here may be set by
a model, and nothing here produces a number when the inputs are incoherent: it
raises PlanningPricingError instead, and the writer surfaces a failed run.

Catalog hours are AI-adjusted billed hours stated at an efficiency factor of 5
(CALIBRATION_EFFICIENCY_FACTOR). They are initial calibration values built to
reproduce two anchors from the owner: a 16-hour POC floor, and one 100-hour
sprint for a typical greenfield SaaS plan. Retune by editing the constants,
never the logic. See docs/planning-audit-pricing.md sections 2 to 4.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING

from app.core.config import get_settings
from app.schemas.planning import (
    PLANNING_KINDS,
    PLANNING_TIERS,
    PlanningCatalogItemRead,
    PlanningCatalogRead,
    PlanningLineItem,
    PlanningPricingTable,
    PlanningScopeInputs,
)
from app.services.pricing.money import money, round_half_up

if TYPE_CHECKING:
    from app.schemas.proposal_writer import PricingCostModel

GROUPS: tuple[str, ...] = ("discovery", "design_specs", "code_planning", "estimation")
GROUP_LABELS = {
    "discovery": "Discovery and requirements",
    "design_specs": "Design specifications",
    "code_planning": "Code planning",
    "estimation": "Estimation",
}
REVIEW_ITERATION_LABEL = "Review and iteration of the planning documents"
REVIEW_GROUP_LABEL = "Review and iteration"

CALIBRATION_EFFICIENCY_FACTOR = 5.0
REVIEW_ITERATION_PCT = 0.15
DAY_HOURS = 8
PROGRAM_THRESHOLD_HOURS = 150        # calculator-selected sprint with raw hours above this is a program
AUDIT_SPRINT_THRESHOLD_HOURS = 50    # calculator-selected audit at or above this raw figure is a sprint
MAX_BILLING_RATE = 10_000          # above this the rate is a typo, not a rate-card value
CATALOG_TIER_BILLING = "catalog_tier"  # billed hours rounded to the tier (POC floor, sprint, program)
ACTUAL_HOURS_BILLING = "actual_hours"  # billed hours are ceil(raw hours): no POC, sprint or program floor
BILLING_MODES = (CATALOG_TIER_BILLING, ACTUAL_HOURS_BILLING)

IMPLEMENTATION_PRICING_NOTE = (
    "Implementation is not priced here. The planning engagement produces the PRDs and story points "
    "from which implementation phases are priced. Implementation pricing is presented as phase/sprint "
    "pricing after planning is accepted."
)
AUDIT_PRICING_NOTE = (
    "Remediation is not priced here. The audit produces findings ranked fix-now / fix-eventually / "
    "acceptable, with evidence your team can act on. Any remediation work is scoped and priced "
    "separately after the report."
)


class PlanningPricingError(ValueError):
    """Raised instead of returning a guessed or partial planning price."""


class PlanningPricesHidden(PlanningPricingError):
    """The rate is 0: the owner does not show prices, and a planning engagement is its fixed fee."""

    def __init__(self) -> None:
        super().__init__("Prices are hidden for this proposal. Enter a rate on the proposal to price a planning engagement.")


class PlanningSettingsError(PlanningPricingError):
    """The PLANNING_* server settings are invalid: a server error, never the client's."""


def _plural(count: float, singular: str, plural: str) -> str:
    return f"{count:g} {singular if count == 1 else plural}"


@dataclass(frozen=True)
class CatalogItem:
    key: str
    label: str
    group: str
    fixed_hours: float
    unit_hours: float
    unit: str                  # "fixed", or what each unit_hours is charged per
    kinds: tuple[str, ...]     # engagement kinds the item is relevant to
    applies_when: str          # human-readable condition, surfaced by the catalog endpoint


GREENFIELD_BROWNFIELD = ("greenfield", "brownfield")
EXISTING_SYSTEM = ("brownfield", "audit")

CATALOG: tuple[CatalogItem, ...] = (
    CatalogItem("intake", "Specification meeting, whiteboarding, research kickoff", "discovery", 4, 0, "fixed", PLANNING_KINDS, "always"),
    CatalogItem("frd", "Functional requirements document", "discovery", 4, 1, "block of 5 functional areas beyond the first 5", PLANNING_KINDS, "always"),
    CatalogItem("client_spec_alignment", "Spec against client-supplied hard specs", "discovery", 2, 0, "fixed", PLANNING_KINDS, "client_hard_specs"),
    CatalogItem("nfr", "Non-functional requirements document", "discovery", 2, 0, "fixed", PLANNING_KINDS, "compliance_or_nfr"),
    CatalogItem("ux_spec", "UX specification", "design_specs", 3, 0, "fixed", GREENFIELD_BROWNFIELD, "has_ux and kind != audit"),
    CatalogItem("ux_views", "UX view mockups", "design_specs", 0, 0.5, "view", GREENFIELD_BROWNFIELD, "ux_views > 0"),
    CatalogItem("prototype", "Non-functional prototype (all views, code-complete)", "design_specs", 2, 0.5, "view", GREENFIELD_BROWNFIELD, "prototype and ux_views > 0"),
    CatalogItem("backend_spec", "Backend / API specification", "design_specs", 2, 0.5, "integration", GREENFIELD_BROWNFIELD, "kind != audit"),
    CatalogItem("db_spec", "Database specification", "design_specs", 2, 0, "fixed", GREENFIELD_BROWNFIELD, "kind != audit"),
    CatalogItem("research", "Framework, external API and algorithm research", "design_specs", 0, 1, "research item", PLANNING_KINDS, "research_items > 0"),
    CatalogItem("inventory", "Existing-system inventory", "discovery", 0, 8, "repo or location", EXISTING_SYSTEM, "kind in (brownfield, audit) and repos_or_locations > 0"),
    CatalogItem("inventory_loc", "Existing-system inventory, code volume", "discovery", 0, 4, "100k lines of code", EXISTING_SYSTEM, "kind in (brownfield, audit) and approx_loc_k > 0"),
    CatalogItem("audit_findings", "Findings report (severity-ranked, evidence-cited)", "design_specs", 8, 4, "repo or location", ("audit",), "kind == audit"),
    CatalogItem("code_planning", "Code-level implementation planning", "code_planning", 16, 0, "fixed", PLANNING_KINDS, "tier != poc"),
    CatalogItem("prds", "PRD collection and second planning loop", "code_planning", 16, 0, "fixed", PLANNING_KINDS, "tier != poc"),
    CatalogItem("story_points", "Story-point extrapolation and phase pricing table", "estimation", 4, 0, "fixed", PLANNING_KINDS, "tier != poc"),
)
TIER_GATED_KEYS = ("code_planning", "prds", "story_points")


@dataclass(frozen=True)
class PlanningRules:
    efficiency_factor: float
    sprint_hours: int
    poc_floor_hours: int
    max_hours: int
    historical_fee_band: tuple[float, float]
    catalog_version: str

    def __post_init__(self) -> None:
        if not math.isfinite(self.efficiency_factor) or self.efficiency_factor <= 0:
            raise PlanningSettingsError("efficiency factor must be positive")
        if self.sprint_hours < 2 or self.poc_floor_hours <= 0 or self.max_hours <= 0:
            raise PlanningSettingsError("sprint hours must be at least 2 and the POC floor and ceiling must be positive")

    @classmethod
    def from_settings(cls, efficiency_factor: float | None = None) -> "PlanningRules":
        settings = get_settings()
        return cls(
            efficiency_factor=float(settings.planning_efficiency_factor if efficiency_factor is None else efficiency_factor),
            sprint_hours=int(settings.planning_sprint_hours),
            poc_floor_hours=int(settings.planning_poc_floor_hours),
            max_hours=int(settings.planning_max_hours),
            historical_fee_band=(float(settings.planning_historical_fee_band_low), float(settings.planning_historical_fee_band_high)),
            catalog_version=str(settings.planning_catalog_version),
        )


def _quantity(item: CatalogItem, scope: PlanningScopeInputs, tier: str) -> float | None:
    """The driving count for an item, or None when the item does not apply."""
    kind = scope.engagement_kind
    key = item.key
    if key == "intake":
        return 1
    if key == "frd":
        return math.ceil(max(0, scope.functional_areas - 5) / 5)
    if key == "client_spec_alignment":
        return 1 if scope.client_hard_specs else None
    if key == "nfr":
        return 1 if scope.compliance_or_nfr else None
    if key == "ux_spec":
        return 1 if scope.has_ux and kind != "audit" else None
    if key == "ux_views":
        return scope.ux_views if scope.ux_views > 0 else None
    if key == "prototype":
        return scope.ux_views if scope.prototype and scope.ux_views > 0 else None
    if key == "backend_spec":
        return scope.external_integrations if kind != "audit" else None
    if key == "db_spec":
        return 1 if kind != "audit" else None
    if key == "research":
        return scope.research_items if scope.research_items > 0 else None
    if key == "inventory":
        return scope.repos_or_locations if kind in EXISTING_SYSTEM and scope.repos_or_locations > 0 else None
    if key == "inventory_loc":
        return scope.approx_loc_k / 100 if kind in EXISTING_SYSTEM and scope.approx_loc_k > 0 else None
    if key == "audit_findings":
        return scope.repos_or_locations if kind == "audit" else None
    if key in TIER_GATED_KEYS:
        return 1 if tier != "poc" else None
    raise PlanningPricingError(f"catalog item {key!r} has no quantity rule")


def _item_hours(item: CatalogItem, quantity: float, scale: float) -> float:
    exact = (Decimal(str(item.fixed_hours)) + Decimal(str(item.unit_hours)) * Decimal(str(quantity))) * Decimal(str(scale))
    return round_half_up(exact, 2)


def _basis(item: CatalogItem, quantity: float, scale: float) -> str:
    parts: list[str] = []
    if item.fixed_hours:
        parts.append(f"{item.fixed_hours:g} h fixed")
    if item.unit_hours:
        parts.append(f"{item.unit_hours:g} h per {item.unit} x {quantity:g}")
    text = " + ".join(parts) or "0 h"
    if scale != 1:
        text += f", scaled x{scale:.3g} for efficiency factor"
    return text


def _line_item(item: CatalogItem, quantity: float | None, scale: float) -> PlanningLineItem:
    included = quantity is not None
    qty = float(quantity) if included else 0.0
    return PlanningLineItem(
        key=item.key,
        label=item.label,
        group=item.group,
        quantity=qty,
        unit=item.unit,
        fixed_hours=round_half_up(item.fixed_hours * scale, 3),
        unit_hours=round_half_up(item.unit_hours * scale, 3),
        hours=_item_hours(item, qty, scale) if included else 0.0,
        included=included,
        basis=_basis(item, qty, scale) if included else "not included",
    )


def _sum_hours(items: list[PlanningLineItem]) -> float:
    return round_half_up(sum((Decimal(str(i.hours)) for i in items if i.included), Decimal(0)), 2)


def _review_hours(subtotal: float) -> float:
    return round_half_up(Decimal(str(subtotal)) * Decimal(str(REVIEW_ITERATION_PCT)), 2)


def _raw_hours(items: list[PlanningLineItem]) -> tuple[float, float, float]:
    subtotal = _sum_hours(items)
    review = _review_hours(subtotal)
    return subtotal, review, round_half_up(Decimal(str(subtotal)) + Decimal(str(review)), 2)


def _ceil_to(value: float, step: int) -> int:
    return int(math.ceil(Decimal(str(value)) / Decimal(step))) * step


def _check_billing(billing: str) -> None:
    if billing not in BILLING_MODES:
        raise PlanningPricingError(f"unknown planning billing mode {billing!r}; expected one of {BILLING_MODES}")


def _billed_hours(tier: str, raw: float, rules: PlanningRules, billing: str = CATALOG_TIER_BILLING) -> int:
    _check_billing(billing)
    if billing == ACTUAL_HOURS_BILLING:
        # The client asked for planning only: bill the real hours, whole hours up, with no tier minimum.
        return max(1, int(math.ceil(Decimal(str(raw)))))
    if tier == "poc":
        return max(rules.poc_floor_hours, _ceil_to(raw, DAY_HOURS))
    if tier == "sprint":
        return rules.sprint_hours if raw <= rules.sprint_hours else _ceil_to(raw, rules.sprint_hours // 2)
    if tier == "program":
        return max(rules.sprint_hours, _ceil_to(raw, rules.sprint_hours))
    raise PlanningPricingError(f"unknown tier {tier!r}")


def refuse_hidden_rate(billing_rate: float) -> None:
    """Asks for a rate when it is 0. A writer calls this before it sizes the plan, so a refused write makes no model call."""
    if billing_rate == 0 and not isinstance(billing_rate, bool):
        raise PlanningPricesHidden()


def _validate(scope: PlanningScopeInputs, billing_rate: float, rules: PlanningRules) -> None:
    if scope.engagement_kind not in PLANNING_KINDS:
        raise PlanningPricingError(f"unknown engagement_kind {scope.engagement_kind!r}; expected one of {PLANNING_KINDS}")
    if scope.tier is not None and scope.tier not in PLANNING_TIERS:
        raise PlanningPricingError(f"unknown tier {scope.tier!r}; expected one of {PLANNING_TIERS}")
    counts = {
        "functional_areas": scope.functional_areas, "ux_views": scope.ux_views,
        "external_integrations": scope.external_integrations, "research_items": scope.research_items,
        "repos_or_locations": scope.repos_or_locations, "approx_loc_k": scope.approx_loc_k,
    }
    negative = sorted(name for name, value in counts.items() if value < 0)
    if negative:
        raise PlanningPricingError(f"counts must not be negative: {', '.join(negative)}")
    if scope.functional_areas < 1:
        raise PlanningPricingError("functional_areas must be at least 1")
    if scope.prototype and scope.ux_views < 1:
        raise PlanningPricingError("prototype requested without any UX views; the prototype needs every view from the mockup step")
    if scope.ux_views > 0 and not scope.has_ux:
        raise PlanningPricingError("ux_views > 0 but has_ux is false; views imply a user experience")
    if scope.engagement_kind == "audit":
        if scope.repos_or_locations < 1:
            raise PlanningPricingError("audit with zero repos or locations; an audit needs something to inventory")
        if scope.ux_views or scope.prototype:
            raise PlanningPricingError("audit engagements carry no UX views and no prototype")
    refuse_hidden_rate(billing_rate)
    if not isinstance(billing_rate, (int, float)) or isinstance(billing_rate, bool) or not math.isfinite(billing_rate) or billing_rate <= 0:
        raise PlanningPricingError("billing_rate must be a positive number; the calculator never picks a rate")
    if billing_rate > MAX_BILLING_RATE:
        raise PlanningPricingError(f"billing_rate {billing_rate:g} is above {MAX_BILLING_RATE:,}/hour; that is not a rate-card value")
    if not math.isfinite(rules.efficiency_factor) or rules.efficiency_factor <= 0:
        raise PlanningPricingError("efficiency factor must be positive")


def _rounding_note(
    tier: str, tier_source: str, subtotal: float, review: float, raw: float, billed: int, rules: PlanningRules,
    billing: str = CATALOG_TIER_BILLING,
) -> str:
    if billing == ACTUAL_HOURS_BILLING:
        return (
            f"{subtotal:g} deliverable hours plus {review:g} review and iteration hours ({REVIEW_ITERATION_PCT:.0%}) "
            f"total {raw:g} hours, billed as {_plural(billed, 'whole hour', 'whole hours')} with no tier minimum."
        )
    basis = (
        f"{subtotal:g} deliverable hours plus {review:g} hours of review and iteration "
        f"({REVIEW_ITERATION_PCT:.0%}) give {raw:g} raw hours"
    )
    if tier == "poc":
        if billed == rules.poc_floor_hours and raw <= rules.poc_floor_hours:
            tail = f"; billed at the {rules.poc_floor_hours} billed-hour proof-of-concept floor ({_plural(rules.poc_floor_hours / DAY_HOURS, 'day', 'days')})"
        else:
            tail = f"; rounded up to the next full day of {DAY_HOURS} hours, {billed} billed hours"
    elif tier == "sprint":
        if billed == rules.sprint_hours:
            tail = f"; billed as one full planning sprint of {billed} billed hours, the minimum for a true planning engagement"
        else:
            tail = f"; rounded up to the next half sprint, {billed} billed hours ({_sprints_text(billed, rules)})"
    else:
        tail = f"; rounded up to the next full sprint, {billed} billed hours ({_sprints_text(billed, rules)}) as a planning program"
    source = "tier requested" if tier_source == "requested" else "tier selected by the calculator"
    return f"{basis}{tail}. Tier: {tier} ({source})."


def _sprints_text(billed: int, rules: PlanningRules) -> str:
    sprints = billed / rules.sprint_hours
    return f"{sprints:g} sprint" if sprints == 1 else f"{sprints:g} sprints"


def _review_scope(tier: str, billed: int, rules: PlanningRules, billing: str = CATALOG_TIER_BILLING) -> str:
    """Client-facing text for the review-and-iteration row (document and UI share it)."""
    base = REVIEW_ITERATION_LABEL
    if billing == ACTUAL_HOURS_BILLING:
        return f"{base}."
    if tier == "poc":
        if billed <= rules.poc_floor_hours:
            return f"{base}; billed at the {rules.poc_floor_hours}-hour minimum for a planning proof of concept."
        return f"{base}; rounded up to whole days."
    if tier == "sprint":
        if billed == rules.sprint_hours:
            return f"{base}; billed as one full planning sprint."
        return f"{base}; rounded up to the next half sprint."
    return f"{base}; rounded up to whole planning sprints."


def price_planning_scope(
    scope: PlanningScopeInputs,
    billing_rate: float,
    efficiency_factor: float | None = None,
    rules: PlanningRules | None = None,
    billing: str = CATALOG_TIER_BILLING,
) -> PlanningPricingTable:
    """Turn counts into billed hours and a fixed fee. Raises on incoherent input.

    ``billing`` is opt-in: catalog_tier (the default every existing caller gets) rounds to the tier;
    actual_hours bills ceil(raw hours) with no POC, sprint or program floor (Updraft D-FPP2).
    """
    _check_billing(billing)
    rules = rules or PlanningRules.from_settings(efficiency_factor)
    if efficiency_factor is not None and rules.efficiency_factor != efficiency_factor:
        rules = replace(rules, efficiency_factor=float(efficiency_factor))
    _validate(scope, billing_rate, rules)
    scale = CALIBRATION_EFFICIENCY_FACTOR / rules.efficiency_factor

    # Tier: an explicit request wins. Otherwise decide from the hours that do
    # not depend on the tier (the tier-gated items would make it circular).
    base_items = [_line_item(item, _quantity(item, scope, "poc"), scale) for item in CATALOG]
    _, _, base_raw = _raw_hours(base_items)
    if scope.tier:
        tier, tier_source = scope.tier, "requested"
    elif scope.engagement_kind == "audit":
        tier, tier_source = ("sprint" if base_raw >= AUDIT_SPRINT_THRESHOLD_HOURS else "poc"), "calculator"
    else:
        tier, tier_source = "sprint", "calculator"

    items = [_line_item(item, _quantity(item, scope, tier), scale) for item in CATALOG]
    subtotal, review, raw = _raw_hours(items)
    if tier_source == "calculator" and tier == "sprint" and raw > PROGRAM_THRESHOLD_HOURS:
        tier = "program"

    billed = _billed_hours(tier, raw, rules, billing)
    if billed > rules.max_hours:
        raise PlanningPricingError(
            f"planning scope prices at {billed} billed hours, above the {rules.max_hours} hour ceiling; "
            "a plan that large is a multi-phase program a human scopes"
        )
    fee = money(Decimal(billed) * Decimal(str(billing_rate)))
    if billing == ACTUAL_HOURS_BILLING:
        timeline_weeks = max(1, math.ceil(billed / (rules.sprint_hours / 2)))
    else:
        timeline_weeks = 1 if tier == "poc" else math.ceil(billed / (rules.sprint_hours / 2))
    low, high = rules.historical_fee_band
    flags = ["planning_fee_outside_historical_band"] if fee < low or fee > high else []

    return PlanningPricingTable(
        engagement_kind=scope.engagement_kind,
        tier=tier,
        tier_source=tier_source,
        billing_rate=float(billing_rate),
        scope=scope,
        line_items=items,
        subtotal_hours=subtotal,
        review_iteration_pct=REVIEW_ITERATION_PCT,
        review_iteration_hours=review,
        raw_hours=raw,
        billed_hours=float(billed),
        fixed_fee=fee,
        sprints=round_half_up(Decimal(billed) / Decimal(rules.sprint_hours), 2),
        timeline_weeks=timeline_weeks,
        billing_mode=billing,
        efficiency_factor=rules.efficiency_factor,
        rounding_note=_rounding_note(tier, tier_source, subtotal, review, raw, billed, rules, billing),
        review_scope=_review_scope(tier, billed, rules, billing),
        catalog_version=rules.catalog_version,
        implementation_pricing_note=AUDIT_PRICING_NOTE if scope.engagement_kind == "audit" else IMPLEMENTATION_PRICING_NOTE,
        audit_flags=flags,
    )


def item_caption(item: PlanningLineItem, scope: PlanningScopeInputs) -> str:
    """Client-facing label with the driving count where one exists."""
    qty = item.quantity
    if item.key in ("ux_views", "prototype"):
        return f"{item.label} ({_plural(qty, 'view', 'views')})"
    if item.key == "backend_spec" and qty:
        return f"{item.label} ({_plural(qty, 'integration', 'integrations')})"
    if item.key == "research":
        return f"{item.label} ({_plural(qty, 'item', 'items')})"
    if item.key in ("inventory", "audit_findings"):
        return f"{item.label} ({_plural(qty, 'repo/location', 'repos/locations')})"
    if item.key == "inventory_loc":
        return f"{item.label} (~{qty * 100:g}k lines)"
    if item.key == "frd":
        areas = scope.functional_areas
        return f"{item.label} ({areas} functional area{'' if areas == 1 else 's'})"
    return item.label


def review_row_hours(table: PlanningPricingTable) -> float:
    """Billed hours not itemized by a catalog line: the 15 % review plus tier rounding."""
    itemized = _sum_hours(table.line_items)
    return round_half_up(Decimal(str(table.billed_hours)) - Decimal(str(itemized)), 2)


def review_row_scope(table: PlanningPricingTable) -> str:
    """The review row's client-facing text, computed when the table was priced (derived for older tables)."""
    return table.review_scope or _review_scope(table.tier, int(table.billed_hours), PlanningRules.from_settings(), table.billing_mode)


def planning_table_to_cost_model(table: PlanningPricingTable) -> PricingCostModel:
    """Map the table onto the writer's PricingCostModel so the rest of the app keeps working.

    One milestone per deliverable group that has included items, in catalog
    order, then a review-and-iteration milestone carrying the hours the
    catalog does not itemize, so milestone hours and estimates tie out to
    billed_hours and fixed_fee exactly.
    """
    from app.schemas.proposal_writer import PricingCostModel, PricingMilestoneEstimate, PricingTaskEstimate

    rate = Decimal(str(table.billing_rate))
    milestones: list[PricingMilestoneEstimate] = []
    for group in GROUPS:
        items = [item for item in table.line_items if item.included and item.group == group]
        if not items:
            continue
        hours = _sum_hours(items)
        milestones.append(
            PricingMilestoneEstimate(
                milestone=GROUP_LABELS[group],
                scope="; ".join(item_caption(item, table.scope) for item in items),
                tasks=[PricingTaskEstimate(task=item_caption(item, table.scope), hours=item.hours, notes=item.basis) for item in items],
                hours=hours,
                estimate=money(Decimal(str(hours)) * rate),
                notes=None,
            )
        )
    review_hours = review_row_hours(table)
    review_estimate = money(Decimal(str(table.fixed_fee)) - sum((Decimal(str(m.estimate)) for m in milestones), Decimal(0)))
    milestones.append(
        PricingMilestoneEstimate(
            milestone=REVIEW_GROUP_LABEL,
            scope=review_row_scope(table),
            tasks=[
                PricingTaskEstimate(task=REVIEW_ITERATION_LABEL, hours=table.review_iteration_hours, notes=f"{REVIEW_ITERATION_PCT:.0%} of the deliverable subtotal"),
                PricingTaskEstimate(task="Whole-hour rounding" if table.billing_mode == ACTUAL_HOURS_BILLING else "Tier rounding", hours=round_half_up(Decimal(str(review_hours)) - Decimal(str(table.review_iteration_hours)), 2), notes=table.rounding_note),
            ],
            hours=review_hours,
            estimate=review_estimate,
            notes=table.rounding_note,
        )
    )
    weekly_hours = round_half_up(Decimal(str(table.billed_hours)) / Decimal(table.timeline_weeks), 2)
    relevant = [item for item in CATALOG if table.scope.engagement_kind in item.kinds]
    included_keys = {item.key for item in table.line_items if item.included}
    return PricingCostModel(
        billing_rate=table.billing_rate,
        recommended_weekly_hours=weekly_hours,
        weekly_burn=money(Decimal(str(weekly_hours)) * rate),
        timeline_weeks=table.timeline_weeks,
        total_hours=table.billed_hours,
        total_budget=table.fixed_fee,
        milestones=milestones,
        deferred_items=[item.label for item in relevant if item.key not in included_keys],
        constraint_rationale=f"{table.rounding_note} {table.implementation_pricing_note}",
    )


def catalog_payload(rules: PlanningRules | None = None) -> PlanningCatalogRead:
    rules = rules or PlanningRules.from_settings()
    scale = CALIBRATION_EFFICIENCY_FACTOR / rules.efficiency_factor
    return PlanningCatalogRead(
        catalog_version=rules.catalog_version,
        efficiency_factor=rules.efficiency_factor,
        calibration_efficiency_factor=CALIBRATION_EFFICIENCY_FACTOR,
        review_iteration_pct=REVIEW_ITERATION_PCT,
        groups=[{"key": group, "label": GROUP_LABELS[group]} for group in GROUPS],
        items=[
            PlanningCatalogItemRead(
                key=item.key, label=item.label, group=item.group,
                fixed_hours=round_half_up(item.fixed_hours * scale, 3),
                unit_hours=round_half_up(item.unit_hours * scale, 3),
                unit=item.unit, kinds=list(item.kinds), applies_when=item.applies_when,
            )
            for item in CATALOG
        ],
        tiers=list(PLANNING_TIERS),
        floors={"poc_hours": rules.poc_floor_hours, "sprint_hours": rules.sprint_hours},
        rounding={
            "poc": f"round up to the next {DAY_HOURS} hours (one day); never below {rules.poc_floor_hours}",
            "sprint": f"{rules.sprint_hours} hours when raw hours <= {rules.sprint_hours}, else round up to the next {rules.sprint_hours // 2} (half sprint)",
            "program": f"round up to the next {rules.sprint_hours} hours (full sprint)",
        },
        tier_selection={
            "requested": "an explicit tier is honoured as given",
            "audit": f"sprint when raw hours (before code planning, PRDs and story points) >= {AUDIT_SPRINT_THRESHOLD_HOURS}, else poc",
            "greenfield_brownfield": "sprint; poc only when explicitly requested",
            "program": f"a calculator-selected sprint whose raw hours exceed {PROGRAM_THRESHOLD_HOURS} becomes a program",
        },
        ceiling_hours=rules.max_hours,
        historical_fee_band=[rules.historical_fee_band[0], rules.historical_fee_band[1]],
        implementation_pricing_note=IMPLEMENTATION_PRICING_NOTE,
        audit_pricing_note=AUDIT_PRICING_NOTE,
    )
