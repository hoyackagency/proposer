"""OfferTemplate.blank_config: the configuration with every tenant number unset and its structure kept (Plan 2, B3)."""
import re
from types import NoneType
from typing import Annotated, get_args, get_origin
from uuid import uuid4

import pytest
from pydantic import BaseModel

from app.offer_templates.contracts import OfferTemplate
from app.offer_templates.managed_services.config import ManagedServicesConfig
from app.offer_templates.managed_services.template import ManagedServicesTemplate
from app.offer_templates.registry import get_template
from tests import managed_services_fixtures as fx
from tests.offer_template_fixtures import StubTemplate
from tests.test_ms_samples import tenant_numbers

T = ManagedServicesTemplate()
ITEM = str(uuid4())
# The numbers that are structure, by field name: the shape of a quantity rule. The customer's term is a tenant's number.
STRUCTURAL = {"multiplier", "allowance_per_unit", "quantity"}
NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


def priced() -> dict:
    """fx.extended() with every optional number, tier, supplier term, policy and cost kind a tenant can set."""
    raw = fx.extended()
    by_key = {c["key"]: c for c in raw["components"]}
    by_key["tooling"].update(cost={"kind": "catalog", "catalog_item_id": ITEM}, allocation_key="rmm",
                             supplier={"term_months": 12, "billing": "annual_prepaid", "minimum_quantity": "25", "reducible": False},
                             quantity={"kind": "driver", "driver": "endpoints", "multiplier": "1.5"})
    by_key["licenses"].update(price={"kind": "markup", "markup": "0.25"}, cost={"kind": "pooled", "monthly_cost": "900", "denominator": "50"})
    by_key["extra_endpoints"]["price"] = {"kind": "fixed_rate", "unit_price": "20", "tier_mode": "graduated", "minimum_units": "5",
                                          "tiers": [{"up_to": "10", "unit_price": "20"}, {"up_to": None, "unit_price": "15"}]}
    by_key["voip"].update(price={"kind": "target_margin", "margin": "0.4"}, depends_on=["tooling"])
    raw["components"].append({"key": "circuit", "name": "Circuit", "category": "telecom", "quantity": {"kind": "fixed", "quantity": "2"},
                              "price": {"kind": "pass_through"}, "cost": {"kind": "fixed", "unit_cost": "300"}})
    raw["package"]["minimum_monthly_revenue"] = "2500"
    raw["policies"] = {"margin_floor": "0.4", "missing_cost": "warn", "stale_cost_days": 90, "commitment_exposure": "block",
                       "max_discount_percent": "10", "rounding": "whole"}
    raw["terms"] = {"customer_term_months": 36, "customer_billing": "annual_prepaid", "customer_can_reduce_quantities": False,
                    "service_window": "Weekdays 8 to 6", "response_objective": "1 hour", "restoration_objective": "8 hours",
                    "exclusions": ["Hardware purchases"], "coverage": "extended_12x5", "price_adjustment": "annual_percent",
                    "price_adjustment_percent": "3", "early_termination": "fixed_fee", "early_termination_fee": "1500",
                    "priorities": [{"key": "p1", "label": "P1", "response_minutes": 15, "restoration_minutes": 240}]}
    raw["eligibility"] = {"size_driver": "users", "min_size": 10, "max_size": 250, "regions": ["US"]}
    return raw


def numbers_left(node, path="config") -> list:
    """(path, field name, value) of every number in dumped JSON: an int or float, or a string written as a number."""
    if isinstance(node, dict):
        return [n for k, v in node.items() for n in numbers_left(v, f"{path}/{k}")]
    if isinstance(node, list):
        return [n for i, v in enumerate(node) for n in numbers_left(v, f"{path}/{i}")]
    is_number = (isinstance(node, (int, float)) and not isinstance(node, bool)) or (isinstance(node, str) and NUMBER.match(node))
    return [(path, path.rsplit("/", 1)[1], node)] if is_number else []


def test_the_protocol_requires_blank_config():
    assert isinstance(T, OfferTemplate) and isinstance(StubTemplate(), OfferTemplate)
    members = {k: v for k, v in vars(StubTemplate).items() if k not in ("blank_config", "__dict__", "__weakref__")}
    assert not isinstance(type("Without", (), members)(), OfferTemplate)      # registry.register would refuse it


def test_a_fully_priced_configuration_blanks_to_no_tenant_number():
    config = T.parse_config(priced())
    before = config.model_dump(mode="json")
    assert len({name for _path, name, _value in numbers_left(before)} - STRUCTURAL) >= 15     # the fixture really is priced
    blank = T.blank_config(config)
    assert config.model_dump(mode="json") == before                                           # pure: the input is untouched
    assert {name for _path, name, _value in numbers_left(blank)} <= STRUCTURAL
    assert sorted((path, value) for path, _name, value in numbers_left(blank)) == [
        ("config/components/0/quantity/multiplier", "1.5"), ("config/components/1/quantity/multiplier", "1"),
        ("config/components/2/quantity/allowance_per_unit", "1"), ("config/components/3/quantity/multiplier", "1"),
        ("config/components/4/quantity/quantity", "1"), ("config/components/5/quantity/quantity", "2")]
    parsed = T.parse_config(blank)                                                            # the result must parse
    assert parsed.model_dump(mode="json") == blank and T.blank_config(parsed) == blank        # normalised, and a fixed point
    assert tenant_numbers(parsed) == []                                                       # walked by field, not by key list
    assert all(c.supplier is None for c in parsed.components)
    assert [c.price.tiers for c in parsed.components if c.price.kind == "fixed_rate"] == [[]]
    assert parsed.policies.stale_cost_days is None and parsed.package.minimum_monthly_revenue is None
    assert config.terms.customer_term_months == 36 and parsed.terms.customer_term_months is None


def _is_optional_int(annotation) -> bool:
    """`int | None`, with or without constraints (`Annotated[int, ...] | None`). A bool is a choice, not a number."""
    args = get_args(annotation)
    return NoneType in args and any(a is int or (get_origin(a) is Annotated and get_args(a)[0] is int) for a in args)


def _models(annotation, found: set) -> set:
    """Every model class reachable from an annotation, through unions, lists and Annotated."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation not in found:
            found.add(annotation)
            for field in annotation.model_fields.values():
                _models(field.annotation, found)
    for inner in get_args(annotation):
        _models(inner, found)
    return found


def _whole_numbers_set(node) -> set:
    """(model, field) of every optional whole number holding a value, anywhere in a parsed configuration."""
    if isinstance(node, BaseModel):
        here = {(type(node).__name__, name) for name, field in type(node).model_fields.items()
                if _is_optional_int(field.annotation) and getattr(node, name) is not None}
        return here.union(*(_whole_numbers_set(getattr(node, name)) for name in type(node).model_fields))
    return set().union(*(_whole_numbers_set(item) for item in node)) if isinstance(node, (list, tuple)) else set()


def test_every_optional_whole_number_a_tenant_enters_is_blanked():
    """Found from the models, not from a list of names: a term in months and a limit in days are whole numbers, so the
    optional-decimal rule alone misses them. A new one must be set in priced() before this passes, and is then checked."""
    declared = {(model.__name__, name) for model in _models(ManagedServicesConfig, set())
                for name, field in model.model_fields.items() if _is_optional_int(field.annotation)}
    assert {("ServiceTerms", "customer_term_months"), ("Policies", "stale_cost_days"), ("SupplierTerms", "term_months")} <= declared
    config = T.parse_config(priced())
    assert _whole_numbers_set(config) == declared                                             # the fixture sets every one
    assert _whole_numbers_set(T.parse_config(T.blank_config(config))) == set()


def test_structure_survives_blanking():
    config = T.parse_config(priced()); blank = T.parse_config(T.blank_config(config))
    assert blank.currency == "USD" and blank.drivers == config.drivers
    unset = {"customer_term_months": None, "price_adjustment_percent": None, "early_termination_fee": None,
             "priorities": [p.model_copy(update={"response_minutes": None, "restoration_minutes": None}) for p in config.terms.priorities]}
    assert blank.terms == config.terms.model_copy(update=unset)      # the terms text and choices stay
    for was, now in zip(config.components, blank.components, strict=True):
        same = ("key", "name", "category", "quantity", "unit", "billing", "allocation_key", "requirement", "depends_on", "excludes")
        assert all(getattr(was, f) == getattr(now, f) for f in same), was.key
        assert (was.price.kind, was.cost.kind) == (now.price.kind, now.cost.kind)
    assert blank.components[0].cost.catalog_item_id == config.components[0].cost.catalog_item_id   # the reference stays
    assert blank.components[2].price.tier_mode == "graduated"
    for was, now in zip(config.activities, blank.activities, strict=True):
        same = ("key", "name", "category", "cadence", "role_key", "covered_by", "requires_component")
        assert all(getattr(was, f) == getattr(now, f) for f in same), was.key
        assert (was.method.kind, getattr(was.method, "driver", None)) == (now.method.kind, getattr(now.method, "driver", None))
    assert (blank.package.name, blank.package.price.kind) == (config.package.name, "target_margin")
    kept = ("missing_cost", "commitment_exposure", "rounding")                                # choices, not numbers
    assert all(getattr(blank.policies, f) == getattr(config.policies, f) for f in kept)
    assert T.cost_keys(blank) == T.cost_keys(config)


@pytest.mark.parametrize("sample", T.samples(), ids=lambda s: s.sample_key)
def test_a_shipped_sample_is_a_fixed_point_and_a_priced_one_blanks_back_to_it(sample):
    shipped = T.parse_config(sample.config).model_dump(mode="json")
    assert T.blank_config(T.parse_config(sample.config)) == shipped
    priced_sample = fx.fill_numbers(sample.config)
    priced_sample["terms"] = {**priced_sample.get("terms", {}), "customer_term_months": 36}
    priced_sample["policies"] = {**priced_sample.get("policies", {}), "stale_cost_days": 90}
    assert T.blank_config(T.parse_config(priced_sample)) == shipped
    assert numbers_left(shipped) and {name for _path, name, _value in numbers_left(shipped)} <= STRUCTURAL


def test_the_default_configuration_blanks_to_itself():
    assert T.blank_config(T.parse_config({})) == T.parse_config({}).model_dump(mode="json")
    assert get_template("managed_services").blank_config(T.parse_config({}))["package"] is None


def test_the_stub_template_blanks_its_price_and_keeps_its_references():
    stub = StubTemplate()
    config = stub.parse_config({"commercial_template": "stub", "unit_price": "100", "catalog_item_id": ITEM, "role_key": "l1"})
    blank = stub.blank_config(config)
    assert blank == {"commercial_template": "stub", "currency": "USD", "unit_price": None, "catalog_item_id": ITEM, "role_key": "l1"}
    assert config.unit_price is not None and stub.parse_config(blank).model_dump(mode="json") == blank
    assert stub.blank_config(stub.parse_config(stub.samples()[0].config)) == stub.parse_config(stub.samples()[0].config).model_dump(mode="json")
