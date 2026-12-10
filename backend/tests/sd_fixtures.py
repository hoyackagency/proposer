"""Software development test data: the Hoyack catalog built in Python from the legacy planning CATALOG.

The mapping is Task 8's table; the legacy calculator is imported here (tests may), never by the template.
"""
from datetime import date
from decimal import Decimal as D

from app.offer_templates.contracts import CostEntry, CostSnapshot
from app.offer_templates.software_development.config import SoftwareDevelopmentConfig
from app.services.pricing import planning as legacy

AS_OF = date(2026, 12, 1)
ALL_KINDS = ("greenfield", "brownfield", "audit")

DRIVERS = [
    {"key": "functional_areas", "label": "Functional areas", "unit": "area"},
    {"key": "ux_views", "label": "UX views", "unit": "view"},
    {"key": "external_integrations", "label": "External integrations", "unit": "integration"},
    {"key": "research_items", "label": "Research items", "unit": "item"},
    {"key": "repos_or_locations", "label": "Repositories or locations", "unit": "repo or location"},
    {"key": "approx_loc_k", "label": "Approximate code volume", "unit": "thousand lines"},
    {"key": "has_ux", "label": "Has a user interface", "unit": "flag", "kind": "flag"},
    {"key": "prototype", "label": "Wants a prototype", "unit": "flag", "kind": "flag"},
    {"key": "client_hard_specs", "label": "Client supplies hard specs", "unit": "flag", "kind": "flag"},
    {"key": "compliance_or_nfr", "label": "Compliance or non-functional requirements", "unit": "flag", "kind": "flag"},
    {"key": "repository_access", "label": "Repository access confirmed", "unit": "flag", "kind": "flag"},
]

# legacy item key -> (quantity rule, when, omit_tiers); the table in Task 8
_ONCE = {"kind": "once"}
_MAPPING = {
    "intake": (_ONCE, [], []),
    "db_spec": (_ONCE, [], []),
    "client_spec_alignment": (_ONCE, ["client_hard_specs"], []),
    "nfr": (_ONCE, ["compliance_or_nfr"], []),
    "ux_spec": (_ONCE, ["has_ux"], []),
    "frd": ({"kind": "blocks_over", "driver": "functional_areas", "threshold": "5", "block_size": "5"}, [], []),
    "ux_views": ({"kind": "per_driver", "driver": "ux_views"}, [], []),
    "research": ({"kind": "per_driver", "driver": "research_items"}, [], []),
    "inventory": ({"kind": "per_driver", "driver": "repos_or_locations"}, [], []),
    "prototype": ({"kind": "per_driver", "driver": "ux_views"}, ["prototype"], []),
    "backend_spec": ({"kind": "per_driver", "driver": "external_integrations", "omit_when_zero": False}, [], []),
    "inventory_loc": ({"kind": "per_driver", "driver": "approx_loc_k", "divisor": "100"}, [], []),
    "audit_findings": ({"kind": "per_driver", "driver": "repos_or_locations", "omit_when_zero": False}, [], []),
    "code_planning": (_ONCE, [], ["poc"]),
    "prds": (_ONCE, [], ["poc"]),
    "story_points": (_ONCE, [], ["poc"]),
}


def _plain(number: float) -> str:
    return format(D(str(number)), "f")


def planning_items() -> list[dict]:
    items = []
    for legacy_item in legacy.CATALOG:
        quantity, when, omit_tiers = _MAPPING[legacy_item.key]
        items.append({
            "key": legacy_item.key, "label": legacy_item.label, "group": legacy_item.group,
            "fixed_hours": _plain(legacy_item.fixed_hours), "unit_hours": _plain(legacy_item.unit_hours),
            "unit": legacy_item.unit, "kinds": list(legacy_item.kinds), "quantity": dict(quantity),
            "when": list(when), "omit_tiers": list(omit_tiers)})
    return items


RULES = {
    "calibration_efficiency_factor": "5", "efficiency_factor": "5", "review_iteration_pct": "0.15", "day_hours": 8,
    "sprint_hours": 100, "poc_floor_hours": 16, "max_hours": 1000, "program_threshold_hours": 150,
    "audit_sprint_threshold_hours": 50, "catalog_version": "2026-10-09.1"}


def raw_config(kinds: tuple[str, ...] = ALL_KINDS) -> dict:
    """The raw Hoyack configuration with every rate set. `kinds` are the engagement kinds it allows; the first is the default."""
    existing = bool({"brownfield", "audit"} & set(kinds))
    drivers = list(DRIVERS)
    if "greenfield" in kinds:
        drivers.append({"key": "tm_hours", "label": "Time-and-materials hours", "unit": "hour"})
    if existing:
        drivers.append({"key": "expected_monthly_hours", "label": "Expected monthly engineering hours", "unit": "hour"})
    return {
        "commercial_template": "software_development", "currency": "USD",
        "engagement_kinds": list(kinds), "default_engagement_kind": kinds[0],
        "drivers": drivers,
        "planning": {"rate_role": "delivery_lead", "rules": dict(RULES), "items": planning_items()},
        "roles": [
            {"key": "delivery_lead", "name": "Delivery lead", "labor_role": "delivery_lead", "bill_rate": "150"},
            {"key": "engineer", "name": "Engineer", "labor_role": "engineer", "bill_rate": "150"}],
        "capacity_blocks": [
            {"key": "ongoing_engineering", "name": "Ongoing engineering", "role": "engineer", "included_hours": "40",
             "block_price": "6000", "overage_rate": "175", "expected_hours_driver": "expected_monthly_hours"}] if existing else [],
        "time_and_materials": [
            {"key": "tm_engineering", "name": "Engineering time and materials", "role": "engineer", "hours_driver": "tm_hours"}
        ] if "greenfield" in kinds else [],
        **({"assessment": {"items": ["intake", "inventory", "inventory_loc"]}} if existing else {}),
        "terms": {"implementation_note": legacy.IMPLEMENTATION_PRICING_NOTE, "audit_note": legacy.AUDIT_PRICING_NOTE}}


def hoyack_config(kinds: tuple[str, ...] = ALL_KINDS) -> SoftwareDevelopmentConfig:
    return SoftwareDevelopmentConfig.model_validate(raw_config(kinds))


def role_cost(labor_role: str, hourly: str = "90") -> CostEntry:
    return CostEntry(allocation_key=f"role:{labor_role}", unit_cost=D(hourly), currency="USD", source="labor_role", ref_id=labor_role)


def costs(*entries: CostEntry) -> CostSnapshot:
    chosen = entries or (role_cost("delivery_lead"), role_cost("engineer"))
    return CostSnapshot(as_of=AS_OF, entries={e.allocation_key: e for e in chosen})
