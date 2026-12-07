"""Managed Services test data: the specification 6.3 example and an extended configuration."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D

from app.offer_templates.contracts import CostEntry, CostSnapshot, QuantityInput, QuoteRequest
from app.offer_templates.managed_services.config import ManagedServicesConfig

AS_OF = date(2026, 12, 1)
PKG = {"kind": "included", "in_component": "package"}
AC06 = {  # specification 6.3
    "commercial_template": "managed_services", "currency": "USD",
    "drivers": [
        {"key": "users", "label": "Supported users", "unit": "user", "classification": "user"},
        {"key": "endpoints", "label": "Managed endpoints", "unit": "device", "classification": "endpoint"},
        {"key": "licenses", "label": "Productivity licenses", "unit": "license", "classification": "license"},
        {"key": "sites", "label": "Sites", "unit": "site", "classification": "site"}],
    "components": [
        {"key": "tooling", "name": "Endpoint tooling", "category": "management_protection", "unit": "device",
         "quantity": {"kind": "driver", "driver": "endpoints"}, "price": dict(PKG), "cost": {"kind": "fixed", "unit_cost": "12"}},
        {"key": "licenses", "name": "Productivity licenses", "category": "productivity", "unit": "license",
         "quantity": {"kind": "driver", "driver": "licenses"}, "price": dict(PKG), "cost": {"kind": "fixed", "unit_cost": "22"}}],
    "activities": [
        {"key": "reactive", "name": "Helpdesk tickets", "category": "reactive", "role_key": "l1",
         "method": {"kind": "ticket_rate", "driver": "users", "tickets_per_unit": "0.6", "minutes_per_ticket": "35"}},
        {"key": "proactive", "name": "Proactive maintenance", "category": "proactive", "role_key": "l1",
         "method": {"kind": "scheduled", "occurrences": "4", "hours_each": "3"}},
        {"key": "site_visit", "name": "Site visits", "category": "onsite", "role_key": "l1",
         "method": {"kind": "per_unit", "driver": "sites", "hours_per_unit": "4"}}],
    "package": {"name": "Managed IT", "price": {"kind": "target_margin", "margin": "0.5"}},
    "policies": {"margin_floor": "0.4"}, "terms": {},
}
EXTRA = {
    "drivers": [{"key": "phone_seats", "label": "Phone seats", "unit": "seat", "classification": "custom"}],
    "components": [
        {"key": "extra_endpoints", "name": "Additional endpoints", "category": "endpoints", "unit": "device",
         "quantity": {"kind": "excess", "driver": "endpoints", "allowance_driver": "users", "allowance_per_unit": "1"},
         "price": {"kind": "fixed_rate", "unit_price": "20"}},
        {"key": "voip", "name": "Hosted voice", "category": "telecom", "unit": "seat", "requirement": "optional",
         "quantity": {"kind": "driver", "driver": "phone_seats"},
         "price": {"kind": "fixed_rate", "unit_price": "25"}, "cost": {"kind": "fixed", "unit_cost": "15"}},
        {"key": "onboarding", "name": "Onboarding", "category": "transition", "unit": "fixed", "billing": "one_time",
         "requirement": "optional", "quantity": {"kind": "fixed", "quantity": "1"},
         "price": {"kind": "fixed_amount", "amount": "1500"}}],
    "activities": [
        {"key": "voip_admin", "name": "Voice administration", "category": "proactive", "role_key": "l1",
         "method": {"kind": "allocated_fte", "fte": "0.025", "hours_per_fte": "160"},
         "covered_by": "voip", "requires_component": "voip"},
        {"key": "onboard", "name": "Onboarding labor", "category": "onboarding", "cadence": "one_time", "role_key": "l1",
         "method": {"kind": "fixed_hours", "hours": "6"}, "covered_by": "onboarding", "requires_component": "onboarding"}],
}


def raw() -> dict:
    return deepcopy(AC06)


def extended() -> dict:
    out = raw()
    for section, extra in deepcopy(EXTRA).items():
        out[section] += extra
    return out


def config(source: dict | None = None) -> ManagedServicesConfig:
    return ManagedServicesConfig.model_validate(source or raw())


def qty(**values) -> dict[str, QuantityInput]:
    return {k: QuantityInput(value=None if v is None else D(str(v)), source="unknown" if v is None else "confirmed")
            for k, v in values.items()}


def request(**over) -> QuoteRequest:
    base = dict(quantities=qty(users=50, endpoints=65, licenses=50, sites=1), mode="firm", as_of=AS_OF)
    return QuoteRequest(**{**base, **over})


def role(key: str, hourly: str) -> CostEntry:
    return CostEntry(allocation_key=f"role:{key}", unit_cost=D(hourly), currency="USD", source="labor_role", ref_id=key)


def costs(*entries: CostEntry) -> CostSnapshot:
    return CostSnapshot(as_of=AS_OF, entries={e.allocation_key: e for e in entries or (role("l1", "50"),)})


NUMBER_FIELDS = {"unit_price": "100", "amount": "4000", "margin": "0.5", "markup": "0.25", "unit_cost": "10",
                 "monthly_cost": "100", "denominator": "10", "hours": "10", "hours_per_unit": "2",
                 "tickets_per_unit": "0.5", "minutes_per_ticket": "30", "occurrences": "4", "hours_each": "1",
                 "fte": "0.1", "hours_per_fte": "160"}


def numbers(node) -> list:
    """Every value held under a NUMBER_FIELDS key, anywhere in the structure."""
    if isinstance(node, dict):
        return [v for k, v in node.items() if k in NUMBER_FIELDS and not isinstance(v, (dict, list))] + \
               [n for v in node.values() for n in numbers(v)]
    return [n for v in node for n in numbers(v)] if isinstance(node, list) else []


def fill_numbers(config: dict) -> dict:
    """A deep copy with each None under a NUMBER_FIELDS key replaced by that key's value."""
    def fill(node):
        if isinstance(node, dict):
            return {k: NUMBER_FIELDS[k] if k in NUMBER_FIELDS and v is None else fill(v) for k, v in node.items()}
        return [fill(v) for v in node] if isinstance(node, list) else node
    return fill(config)
