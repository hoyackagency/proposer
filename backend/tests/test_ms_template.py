import subprocess
import sys
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.offer_templates.contracts import OfferTemplate
from app.offer_templates.managed_services.config import ManagedServicesConfig
from app.offer_templates.managed_services.template import ManagedServicesTemplate
from app.offer_templates.registry import BUILTIN_MODULES, UnknownTemplate, get_template, list_templates
from tests import managed_services_fixtures as fx


def test_registered_on_first_lookup():
    assert BUILTIN_MODULES == (
        "app.offer_templates.managed_services.template", "app.offer_templates.software_development.template")
    t = get_template("managed_services")
    assert isinstance(t, OfferTemplate) and get_template("managed_services", "1.0.0") is t
    assert (t.key, t.version, t.name) == ("managed_services", "1.0.0", "Managed and recurring services")
    assert t.estimation_model == "Quantity drivers, component costs and labor workload by role"
    assert "managed_services" in [x.key for x in list_templates()]
    with pytest.raises(UnknownTemplate):                                   # AC-21: a version that is not shipped
        get_template("managed_services", "2.0.0")
    code = 'from app.offer_templates.registry import get_template; print(get_template("managed_services").version)'
    fresh = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                           cwd=Path(__file__).resolve().parents[1])        # a process that has imported no template module
    assert fresh.stdout.strip() == "1.0.0"


def test_config_summary_counts():
    c = ManagedServicesTemplate().parse_config(fx.raw())
    assert ManagedServicesTemplate().config_summary(c) == {"drivers": len(c.drivers), "components": len(c.components),
                                                           "activities": len(c.activities)}
    assert len(c.drivers) > 0 and len(c.components) > 0


def test_protocol_methods_delegate():
    t = ManagedServicesTemplate(); c = t.parse_config(fx.raw())
    assert t.configuration_schema() == ManagedServicesConfig.model_json_schema()
    assert t.validate_offer(c, fx.costs()).issues == []
    assert t.estimate_workload(fx.request(), c, fx.costs()).monthly_hours == D("33.5")
    q = t.calculate_quote(fx.request(), c, fx.costs())
    assert q.totals.recurring_monthly == D("7110")
    assert t.evaluate_risk(q, fx.request(), c, fx.costs(), []).break_even_monthly_labor_hours == D("104.6")
    assert list(t.discovery_schema(c, [])["properties"]) == ["users", "endpoints", "licenses", "sites"]
    with pytest.raises(ValidationError):
        t.parse_config({"commercial_template": "consulting"})


def test_cost_keys_are_catalog_items_and_roles_only():
    item = uuid4(); source = fx.extended()
    source["components"][0].update(cost={"kind": "catalog", "catalog_item_id": str(item)}, allocation_key="rmm")
    refs = ManagedServicesTemplate().cost_keys(fx.config(source))
    assert [(r.allocation_key, r.kind, r.ref) for r in refs] == [("rmm", "catalog_item", str(item)), ("role:l1", "labor_role", "l1")]


def test_cost_keys_are_unique_and_none_are_resolved_for_a_configuration_above_a_size_cap():
    item = str(uuid4()); source = fx.raw()
    source["components"] += [{**source["components"][0], "key": k, "allocation_key": "shared", "cost": {"kind": "catalog", "catalog_item_id": item}}
                             for k in ("a", "b")]
    refs = ManagedServicesTemplate().cost_keys(fx.config(source))
    assert [(r.allocation_key, r.kind, r.ref) for r in refs] == [("shared", "catalog_item", item), ("role:l1", "labor_role", "l1")]
    probe = {**fx.raw()["components"][0], "cost": {"kind": "catalog", "catalog_item_id": item}}
    many = fx.raw(); many["components"] = [{**probe, "key": f"c{n}", "allocation_key": f"c{n}"} for n in range(501)]
    busy = fx.raw(); busy["activities"] = [{**busy["activities"][1], "key": f"a{n}", "role_key": f"r{n}"} for n in range(2001)]
    tangled = fx.raw(); tangled["components"][0]["excludes"] = ["licenses"] * 5001
    for oversized in (many, busy, tangled):
        assert ManagedServicesTemplate().cost_keys(fx.config(oversized)) == []


def test_blank_config_new_fields():
    """Plan 2b: a configuration that sets every new tenant number parses, and blank_config leaves each one None.
    (Priority minutes are covered in test_blank_config.py.)"""
    T = ManagedServicesTemplate()
    raw = fx.extended()
    by_key = {c["key"]: c for c in raw["components"]}
    by_key["licenses"]["price"] = {"kind": "hours_block", "included_hours": "10", "block_price": "1500", "overage_rate": "175",
                                   "overage": "rate_only"}
    by_key["tooling"]["billing"] = "one_time"
    by_key["tooling"]["onboarding"] = "amortize"
    by_key["tooling"]["price"] = {"kind": "fixed_rate", "unit_price": "40"}
    raw["components"].append({"key": "admin_fee", "name": "Admin fee", "category": "fees", "quantity": {"kind": "fixed", "quantity": "1"},
                              "price": {"kind": "percent_of_subtotal", "percent": "2.5", "base": ["licenses"]}})
    activity = raw["activities"][0]["key"]
    raw["complexity_factors"] = [{"key": "legacy", "label": "Legacy estate", "multiplier": "1.3", "activities": [activity]}]
    raw["policies"] = {**raw.get("policies", {}), "max_complexity_multiplier": "1.5",
                       "default_scenarios": [{"name": "Heavy", "labor_hours_multiplier": "1.2"}]}
    raw["terms"] = {**raw.get("terms", {}), "early_termination": "fixed_fee", "early_termination_fee": "1500",
                    "price_adjustment": "annual_percent", "price_adjustment_percent": "3", "customer_term_months": 36}
    raw["eligibility"] = {"size_driver": "users", "min_size": 10, "max_size": 250}
    config = T.parse_config(raw)
    before = config.model_dump(mode="json")
    assert before["policies"]["max_complexity_multiplier"] == "1.5" and before["eligibility"]["min_size"] == 10
    blank = T.blank_config(config)
    assert config.model_dump(mode="json") == before                       # pure
    parsed = T.parse_config(blank)                                        # the blank result parses
    comp = {c.key: c for c in parsed.components}
    block = comp["licenses"].price
    assert (block.included_hours, block.block_price, block.overage_rate, block.overage) == (None, None, None, "rate_only")
    assert comp["admin_fee"].price.percent is None and comp["admin_fee"].price.base == ["licenses"]
    assert comp["tooling"].onboarding == "amortize"                      # a choice, kept
    assert parsed.complexity_factors[0].multiplier is None and parsed.complexity_factors[0].activities == [activity]
    assert parsed.policies.max_complexity_multiplier is None
    assert [(s.name, s.labor_hours_multiplier) for s in parsed.policies.default_scenarios] == [("Heavy", None)]
    assert (parsed.terms.early_termination, parsed.terms.early_termination_fee) == ("fixed_fee", None)
    assert parsed.terms.price_adjustment_percent is None and parsed.terms.customer_term_months is None
    assert (parsed.eligibility.min_size, parsed.eligibility.max_size, parsed.eligibility.size_driver) == (None, None, "users")
    assert T.blank_config(parsed) == blank                                # a fixed point
