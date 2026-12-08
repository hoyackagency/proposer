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
    assert BUILTIN_MODULES == ("app.offer_templates.managed_services.template",)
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
