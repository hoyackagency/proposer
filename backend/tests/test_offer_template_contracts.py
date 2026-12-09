"""Contracts of the commercial-template runtime (design record 5.3, 9.3, 9.4 and 9.11)."""
import ast
import hashlib
import json
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest
from pydantic import ValidationError

from app.offer_templates import ENGINE_VERSION
from app.offer_templates.contracts import (
    INTERNAL_KEYS, CostEntry, CostRef, CostSnapshot, Issue, MarginDefaults, OfferTemplate, PricedLine, QuantityInput, QuoteRequest,
    QuoteResult, Scenario, ValidationResult, WorkloadLine, public_projection, result_hash, sample_item_placeholder,
)
from tests.offer_template_fixtures import SECRETS, STUB_KEY, StubTemplate, stub_quote_result

PACKAGE = Path(__file__).resolve().parents[1] / "app" / "offer_templates"
ALLOWED_APP = ("app.offer_templates", "app.schemas.gov", "app.services.pricing.money", "app.estimation.canonical")
IMPURE = {"sqlmodel", "sqlalchemy", "fastapi", "starlette", "httpx", "time", "random", "os", "secrets"}
CLOCK_OR_ENTROPY_CALLS = {"now", "today", "utcnow", "uuid1", "uuid4"}  # RA1-2: no clock, no random id
BAD_NUMBERS = (float("nan"), float("inf"), 1e400, 0.1 + 0.2, "NaN", "Infinity", "-Infinity", "1e400", "1e12", D("1E+12"),
               " 5 ", "5 000", "1_000", "0.1234567", True, "abc", "",
               "1e1000000", "-1e1000000", D("1E+1000000"), "1e1000000000000000000", "1e-1000000")  # 22; the last five overflow


def _costs(unit_cost: D | None) -> CostSnapshot:
    return CostSnapshot(as_of=date(2026, 3, 1), entries={
        "item": CostEntry(allocation_key="item", unit_cost=unit_cost, currency="USD", source="cost_version")})


def _impure_module(name: str) -> bool:
    return name.split(".")[0] in IMPURE or ((name == "app" or name.startswith("app.")) and not name.startswith(ALLOWED_APP))


def _purity_offenders(module: str, source: str) -> list[str]:
    """What breaks purity in one module of the package (``module`` is its dotted name, for relative imports)."""
    offenders, importers = [], {"__import__", "import_module"}
    package = module.rsplit(".", 1)[0]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            offenders += [f"{node.lineno}: import {a.name}" for a in node.names if _impure_module(a.name)]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:  # resolved against this module's package; outside app.offer_templates it meets the app rule
                parts = package.split(".")
                base = ".".join(parts[:len(parts) - node.level + 1] + ([node.module] if node.module else []))
            if _impure_module(base):
                offenders.append(f"{node.lineno}: from {'.' * node.level}{node.module or ''}")
            for alias in node.names:
                if alias.name in CLOCK_OR_ENTROPY_CALLS:
                    offenders.append(f"{node.lineno}: imports {alias.name}")  # an alias would hide the call below
                if alias.name in importers:
                    importers.add(alias.asname or alias.name)
        elif isinstance(node, ast.Attribute) and node.attr in CLOCK_OR_ENTROPY_CALLS:
            offenders.append(f"{node.lineno}: .{node.attr}")  # called or kept to call later
        elif isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            first = node.args[0] if node.args else None
            named = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
            if called in CLOCK_OR_ENTROPY_CALLS:
                offenders.append(f"{node.lineno}: {called}()")
            elif called in importers and (named is None or _impure_module(named)):
                offenders.append(f"{node.lineno}: {called}({named or '...'})")
            elif called == "getattr" and len(node.args) > 1 and getattr(node.args[1], "value", None) in CLOCK_OR_ENTROPY_CALLS:
                offenders.append(f"{node.lineno}: getattr(..., {node.args[1].value!r})")
    return offenders


@pytest.mark.parametrize("source", [
    "import time", "import os.path", "from sqlmodel import select", "from app.core import db", "import app.services.quote",
    "from ...services import quote", "from ...core.db import engine", "from ... import api",
    "from datetime import datetime\nnow = datetime.now", "from uuid import uuid4 as fresh\nfresh()", "from uuid import uuid1",
    "import uuid\nuuid.uuid1()", "__import__('time')", "import importlib\nimportlib.import_module('os')",
    "from importlib import import_module as load\nload('random')", "import importlib\nimportlib.import_module(name)",
    "import datetime\ngetattr(datetime.date, 'today')()"])
def test_the_purity_guard_sees_through_relative_aliased_and_dynamic_imports(source) -> None:
    assert _purity_offenders("app.offer_templates.shared.rounding", source) != []


def test_package_is_pure_and_under_the_float_guard() -> None:
    from tests.test_estimation_registry import FLOAT_GUARD_ROOTS

    assert ENGINE_VERSION == "ot-2" and PACKAGE in FLOAT_GUARD_ROOTS
    allowed = ("from . import shared", "from .contracts import Issue", "from ..contracts import Issue",
               "from ...estimation.canonical import canonical_json", "import importlib\nimportlib.import_module('decimal')")
    assert [s for s in allowed if _purity_offenders("app.offer_templates.shared.rounding", s)] == []
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        module = ".".join(path.relative_to(PACKAGE.parents[1]).with_suffix("").parts)
        offenders += [f"{path.name}:{o}" for o in _purity_offenders(module, path.read_text(encoding="utf-8"))]
    # The registry's plan-mandated loader imports BUILTIN_MODULES by name, so its argument is not a constant: the guard
    # checks that tuple instead, and every module it names is scanned above.
    from app.offer_templates.registry import BUILTIN_MODULES
    loader = [o for o in offenders if o.startswith("registry.py:") and o.endswith(": import_module(...)")]
    assert len(loader) == 1 and all(m.startswith("app.offer_templates.") for m in BUILTIN_MODULES)
    assert [o for o in offenders if o not in loader] == []


def test_public_projection_drops_every_internal_field_at_any_depth() -> None:
    assert INTERNAL_KEYS == {"cost", "margin", "hourly_cost", "cost_snapshot", "internal", "margin_source"}
    assert {"cost", "margin"} <= set(PricedLine.model_fields) and {"hourly_cost", "cost"} <= set(WorkloadLine.model_fields)
    assert {"cost_snapshot", "internal"} <= set(QuoteResult.model_fields)
    flag = Issue(path="lines/0", code="margin_below_floor", severity="approval_required", message="Needs approval.")
    result = stub_quote_result().model_copy(update={"issues": [flag]})
    public = public_projection(result)
    assert "cost_snapshot" not in public and "internal" not in public
    assert set(public["lines"][0]) == set(PricedLine.model_fields) - {"cost", "margin", "margin_source"}
    assert set(public["workload"]["lines"][0]) == set(WorkloadLine.model_fields) - {"hourly_cost", "cost"}
    assert set(public["quantities"]) == {"users", "cost"}  # a tenant's driver key is data, not a field
    assert public["workload"]["hours_by_role"] == {"l1": "17.5"} and public["workload"]["hours_by_category"] == {"reactive": "17.5"}
    assert public["issues"] == [flag.model_dump(mode="json")]  # issues stay, so their text never carries a cost or margin
    assert not [secret for secret in SECRETS if secret in json.dumps(public)]
    assert public["totals"]["recurring_monthly"] == "7110.00"
    assert public["content_hash"] != result.content_hash  # internal fields exist, so the full hash is not the public one
    assert public["content_hash"] == result_hash({k: v for k, v in public.items() if k != "content_hash"})


def test_public_hash_does_not_depend_on_internal_cost() -> None:
    base = stub_quote_result()
    line = base.lines[0]
    dearer = base.model_copy(update={
        "lines": [line.model_copy(update={"cost": D("3999.99"), "margin": D("0.4400")})],
        "workload": base.workload.model_copy(update={"lines": [
            base.workload.lines[0].model_copy(update={"hourly_cost": D("60.00"), "cost": D("1050.00")})]}),
        "internal": base.internal.model_copy(update={"recurring_monthly_cost": D("3999.99")})})
    dearer = dearer.model_copy(update={"content_hash": result_hash(dearer.model_dump(mode="json"))})
    assert dearer.content_hash != base.content_hash  # the full hash still covers the internal result
    assert public_projection(dearer) == public_projection(base)  # the oracle is closed
    assert public_projection(dearer)["content_hash"] == public_projection(base)["content_hash"]


def test_result_hash_is_the_quote_version_canonical_form() -> None:
    data = stub_quote_result().model_dump(mode="json")
    body = {k: v for k, v in data.items() if k != "content_hash"}
    expected = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    assert result_hash(data) == result_hash(body) == expected == data["content_hash"]
    assert result_hash(dict(reversed(list(body.items())))) == expected
    for price in ("7110.01", "7110.0"):  # a changed amount, and the same amount at another scale (record 9.4)
        changed = json.loads(json.dumps(body))
        changed["lines"][0]["unit_price"] = price
        assert result_hash(changed) != expected
    with pytest.raises(TypeError):
        result_hash({"amount": 1.5})


def test_validation_result_quantity_and_strictness() -> None:
    warn = Issue(path="components/0", code="stale_cost", severity="warning", message="Cost is stale.")
    error = Issue(path="components/2/price/margin", code="margin_out_of_range", severity="error", message="Margin must be below 100%.")
    assert ValidationResult().ok and ValidationResult(issues=[warn]).ok and not ValidationResult(issues=[warn, error]).ok
    assert ValidationResult(issues=[error]).model_dump(mode="json")["ok"] is False
    assert ValidationResult().model_dump(mode="json") == {"issues": [], "ok": True}  # the validate route's body (record 9.4)
    assert QuantityInput().value is None and QuantityInput().source == "unknown"
    assert QuantityInput(value=D(0), source="confirmed").value == D(0)  # zero is a value, not unknown
    assert QuoteRequest().mode == "indicative" and QuoteRequest().discount_percent == D(0)
    with pytest.raises(ValidationError):
        Issue(path="x", code="y", severity="fatal", message="z")
    with pytest.raises(ValidationError):
        QuoteRequest(surprise=1)


def test_numbers_a_caller_sends_must_be_finite_exact_and_bounded() -> None:
    builders = ((lambda v: QuantityInput(value=v), "value"), (lambda v: QuantityInput(source="estimated", low=v), "low"),
                (lambda v: QuoteRequest(discount_percent=v), "discount_percent"),
                (lambda v: Scenario(name="stress", labor_hours_multiplier=v), "labor_hours_multiplier"))
    for bad in BAD_NUMBERS:
        for build, field in builders:
            with pytest.raises(ValidationError) as caught:
                build(bad)
            assert [error["loc"] for error in caught.value.errors()] == [(field,)], (bad, field)  # the error names the field
    with pytest.raises(ValidationError) as caught:  # pydantic's own JSON parser; the HTTP answer is proven in Part A2
        QuoteRequest.model_validate_json('{"quantities": {"users": {"value": 1e400}}, "discount_percent": " 5 "}')
    assert [error["loc"] for error in caught.value.errors()] == [("quantities", "users", "value"), ("discount_percent",)]
    kept = QuantityInput(value="1e3", source="confirmed", low=0, high=D("999999999999.999999"))
    assert (str(kept.value), kept.low, kept.high) == ("1000", D(0), D("999999999999.999999"))
    assert QuantityInput(value=17.5).value == D("17.5") and QuantityInput(value=D(-1)).value == D(-1)  # the sign is a rule's business
    assert QuoteRequest(discount_percent=150).discount_percent == D(150)
    for zero in ("-0", "-0.0", "-0E+2", D("-0"), -0.0):                       # one zero, so one result_hash
        assert str(QuantityInput(value=zero).value) in ("0", "0.0"), zero
        assert not QuantityInput(value=zero).value.is_signed(), zero
    assert QuoteRequest.model_validate(QuoteRequest(quantities={"users": kept}).model_dump(mode="json")).quantities["users"] == kept


def test_mixed_currency_is_an_error_per_cost_entry() -> None:  # AC-17
    costs = CostSnapshot(as_of=date(2026, 12, 5), entries={
        "rmm": CostEntry(allocation_key="rmm", unit_cost=D("3.25"), currency="USD", source="cost_version"),
        "m365": CostEntry(allocation_key="m365", unit_cost=D("19.80"), currency="EUR", source="catalog_item")})
    assert [(i.code, i.severity, i.path) for i in costs.mixed_currency("USD")] == [
        ("mixed_currency", "error", "cost_snapshot/entries/m365")]
    assert costs.mixed_currency("EUR")[0].path == "cost_snapshot/entries/rmm"


def test_protocol_is_structural_and_runtime_checkable() -> None:
    assert isinstance(StubTemplate(), OfferTemplate) and not isinstance(object(), OfferTemplate)
    assert CostRef("role:l1", "labor_role", "l1").ref == "l1" and CostRef(allocation_key="x", kind="config").ref is None


def test_the_stub_template_is_the_one_part_a2_drives() -> None:
    stub, placeholder = StubTemplate(), sample_item_placeholder("stub_basic", "widget")
    sample = stub.samples()[0]
    assert placeholder == uuid5(NAMESPACE_URL, "proposer:sample:stub_basic:widget")
    assert (STUB_KEY, stub.key, stub.version, sample.sample_key, sample.catalog[0]["sku"]) == (
        "stub", "stub", "1", "stub_basic", "SAMPLE-WIDGET")
    assert sample.config == {"commercial_template": "stub", "unit_price": None, "catalog_item_id": str(placeholder)}
    draft = stub.parse_config(sample.config)  # a sample configuration parses as shipped (record 9.4)
    priced = stub.parse_config({"unit_price": "100", "catalog_item_id": str(placeholder), "role_key": "l1"})
    none = CostSnapshot(as_of=date(2026, 3, 1), entries={})
    assert [(i.path, i.code, i.severity) for i in stub.validate_offer(draft, none).issues] == [("unit_price", "missing_price", "error")]
    assert stub.validate_offer(priced, none).ok and stub.cost_keys(stub.parse_config({})) == []
    assert stub.cost_keys(priced) == [CostRef("item", "catalog_item", str(placeholder)), CostRef("role:l1", "labor_role", "l1")]
    assert stub.parse_config({"currency": "usd"}).currency == "USD"  # record 9.4
    for bad in ({"surprise": 1}, {"unit_price": "NaN"}, {"unit_price": 0.1 + 0.2}, {"unit_price": "1e1000000"},
                {"commercial_template": "consulting"}):
        with pytest.raises(ValidationError) as caught:
            stub.parse_config(bad)
        assert [error["loc"] for error in caught.value.errors()] == [tuple(bad)]  # the error names the field
    ask = QuoteRequest(quantities={"units": QuantityInput(value=D(3), source="confirmed")})
    quote = stub.calculate_quote(ask, priced, _costs(D("10")))
    assert (quote.state, quote.lines[0].amount, quote.lines[0].cost) == ("calculated", D("300.00"), D("30.00"))
    assert quote.quantities == ask.quantities and quote.cost_snapshot == _costs(D("10"))
    assert quote.content_hash == stub.calculate_quote(ask, priced, _costs(D("10"))).content_hash == result_hash(quote.model_dump(mode="json"))
    dearer = stub.calculate_quote(ask, priced.model_copy(update={"unit_price": D("120")}), _costs(D("10")))
    assert dearer.lines[0].amount == D("360.00") and dearer.content_hash != quote.content_hash
    assert stub.calculate_quote(ask, priced, _costs(D("12"))).content_hash != quote.content_hash
    for costs in (none, _costs(None)):  # a cost that cannot be resolved is None, never an exception
        assert stub.calculate_quote(ask, priced, costs).lines[0].cost is None
    for request, config in ((QuoteRequest(), priced), (ask, draft)):  # nothing to multiply: an issue, no line, no exception
        blocked = stub.calculate_quote(request, config, none)
        assert blocked.state == "needs_input" and blocked.lines == [] and not ValidationResult(issues=blocked.issues).ok
    risk = stub.evaluate_risk(quote, ask, priced, none, [Scenario(name="stress", monthly_labor_hours=D(60))])
    assert [scenario.name for scenario in risk.scenarios] == ["stress"]
    assert stub.discovery_schema(priced, ["a", "b"]) == {"fields": ["units"], "selected": ["a", "b"]}


def test_margin_defaults_resolve_offering_then_item_then_category_then_organization() -> None:
    both = MarginDefaults(default=D("0.3"), by_category={"endpoints": D("0.4")}, by_catalog_item={"rmm": D("0.5")})
    assert both.resolve(D("0.1"), category="endpoints", catalog_key="rmm") == (D("0.1"), "offering")
    assert both.resolve(None, category="endpoints", catalog_key="rmm") == (D("0.5"), "catalog_item")
    assert both.resolve(None, category="endpoints", catalog_key="other") == (D("0.4"), "category")
    assert both.resolve(None, category="other", catalog_key="other") == (D("0.3"), "organization")
    assert both.resolve(None) == (D("0.3"), "organization")  # a package line names neither a category nor a catalog item
    assert MarginDefaults().resolve(None, category="endpoints", catalog_key="rmm") == (None, None)
    assert MarginDefaults().resolve(D("0"), category="endpoints") == (D("0"), "offering")  # zero is a margin, not "unset"


def test_a_snapshot_without_margin_defaults_hashes_as_before() -> None:
    plain = stub_quote_result()
    dumped = plain.model_dump(mode="json")
    assert "margin_defaults" not in dumped["cost_snapshot"] and "margin_source" not in dumped["lines"][0]
    assert plain.lines[0].margin_source is None and plain.cost_snapshot.margin_defaults == MarginDefaults()
    filled = plain.cost_snapshot.model_copy(update={"margin_defaults": MarginDefaults(default=D("0.3"))})
    assert filled.model_dump(mode="json")["margin_defaults"]["default"] == "0.3"


def test_public_projection_drops_margin_source_and_margin_defaults() -> None:
    base = stub_quote_result()
    marked = base.model_copy(update={
        "lines": [base.lines[0].model_copy(update={"margin_source": "organization"})],
        "cost_snapshot": base.cost_snapshot.model_copy(update={"margin_defaults": MarginDefaults(
            default=D("0.4321"), by_category={"endpoints": D("0.4322")}, by_catalog_item={"rmm": D("0.4323")})})})
    assert "margin_source" in marked.model_dump(mode="json")["lines"][0] and "margin_defaults" in json.dumps(marked.model_dump(mode="json"))
    public = public_projection(marked)
    assert "margin_source" not in public["lines"][0] and "margin_defaults" not in json.dumps(public) and "0.432" not in json.dumps(public)
    assert public == public_projection(base)  # nothing of the margin source or the defaults reaches the customer
