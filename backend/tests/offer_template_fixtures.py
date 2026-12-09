"""The one stub commercial template and a full QuoteResult, used only by tests (design record 9.3)."""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal as D
from typing import Annotated, Literal
from uuid import UUID

import pytest
from pydantic import AfterValidator

from app.offer_templates import ENGINE_VERSION, registry
from app.offer_templates.contracts import (
    CostEntry, CostRef, CostSnapshot, ExactDecimal, InternalEconomics, Issue, PricedLine, QuantityInput, QuoteResult,
    QuoteTotals, RiskResult, SampleOffering, ScenarioResult, ValidationResult, WorkloadLine, WorkloadResult, result_hash,
    sample_item_placeholder,
)
from app.offer_templates.shared import RuleError
from app.schemas.gov import StrictModel
from app.services.pricing.money import round_cents

STUB_KEY = "stub"
SECRETS = ("51.37", "898.98", "3555.55", "0.4999", "104.6", "13200.13")  # every internal number of stub_quote_result


@contextmanager
def refuses(code: str):
    with pytest.raises(RuleError) as caught:
        yield
    assert caught.value.code == code


def stub_quote_result() -> QuoteResult:
    result = QuoteResult(
        commercial_template=STUB_KEY, template_version="1", engine_version=ENGINE_VERSION, currency="USD", state="calculated",
        quantities={"users": QuantityInput(value=D(50), source="confirmed"), "cost": QuantityInput(value=D(3), source="confirmed")},
        workload=WorkloadResult(
            lines=[WorkloadLine(activity_key="helpdesk", role_key="l1", category="reactive", cadence="monthly",
                                hours=D("17.5"), hourly_cost=D("51.37"), cost=D("898.98"), covered_by="package")],
            monthly_hours=D("17.5"), one_time_hours=D(0), hours_by_role={"l1": D("17.5")}, hours_by_category={"reactive": D("17.5")}),
        cost_snapshot=CostSnapshot(as_of=date(2026, 12, 5), entries={
            "role:l1": CostEntry(allocation_key="role:l1", unit_cost=D("51.37"), currency="USD", source="labor_role")}),
        lines=[PricedLine(key="package", name="Managed services", category="package", billing="recurring_monthly",
                          quantity=D(1), unit="each", unit_price=D("7110.00"), amount=D("7110.00"), optional=False,
                          selected=True, included_in=None, cost=D("3555.55"), margin=D("0.4999"))],
        totals=QuoteTotals(recurring_monthly=D("7110.00"), one_time=D("0.00"), usage_estimate_monthly=D("0.00"),
                           term_months=12, contract_value=D("85320.00"), first_year_value=D("85320.00")),
        internal=InternalEconomics(recurring_monthly_cost=D("3555.55"), one_time_cost=D("0.00"),
                                   margin_by_category={"package": D("0.4999")}, blended_margin=D("0.4999"),
                                   break_even_monthly_labor_hours=D("104.6"), commitment_exposure=D("13200.13")),
        assumptions=["Counts confirmed by the customer."], issues=[], content_hash="")
    return result.model_copy(update={"content_hash": result_hash(result.model_dump(mode="json"))})


class StubConfig(StrictModel):
    commercial_template: Literal["stub"] = "stub"
    currency: Annotated[str, AfterValidator(lambda code: code.upper())] = "USD"  # record 9.4
    unit_price: ExactDecimal | None = None
    catalog_item_id: UUID | None = None
    role_key: str | None = None


class StubTemplate:
    key = STUB_KEY; version = "1"; name = "Stub"; description = "Test-only template."; estimation_model = "none"

    def configuration_schema(self): return StubConfig.model_json_schema()
    def parse_config(self, raw): return StubConfig.model_validate(raw)
    def discovery_schema(self, config, selected_optional): return {"fields": ["units"], "selected": list(selected_optional)}
    def estimate_workload(self, request, config, costs): return stub_quote_result().workload
    def config_summary(self, config): return {}
    def blank_config(self, config): return config.model_copy(update={"unit_price": None}).model_dump(mode="json")

    def validate_offer(self, config, costs):
        missing = Issue(path="unit_price", code="missing_price", severity="error", message="Enter a unit price.")
        return ValidationResult(issues=[] if config.unit_price is not None else [missing])

    def cost_keys(self, config):
        item = [] if config.catalog_item_id is None else [CostRef("item", "catalog_item", str(config.catalog_item_id))]
        role = [] if config.role_key is None else [CostRef(f"role:{config.role_key}", "labor_role", config.role_key)]
        return item + role

    def calculate_quote(self, request, config, costs):  # never raises: what it cannot price becomes an issue
        units = request.quantities.get("units")
        issues = list(self.validate_offer(config, costs).issues)
        if units is None or units.value is None:
            issues.append(Issue(path="quantities/units", code="quantity_unknown", severity="error", message="Units are unknown."))
        lines = []
        if not issues:
            item = costs.entries.get("item")  # absent or without a unit cost when the catalog item has none or is gone
            cost = None if item is None or item.unit_cost is None else round_cents(units.value * item.unit_cost)
            lines = [PricedLine(key="units", name="Units", category="custom", billing="recurring_monthly", quantity=units.value,
                                unit="each", unit_price=config.unit_price, amount=round_cents(units.value * config.unit_price),
                                optional=False, selected=True, included_in=None, cost=cost, margin=None)]
        result = stub_quote_result().model_copy(update={
            "state": "calculated" if lines else "needs_input", "quantities": request.quantities, "cost_snapshot": costs,
            "lines": lines, "issues": issues})
        return result.model_copy(update={"content_hash": result_hash(result.model_dump(mode="json"))})

    def evaluate_risk(self, quote, request, config, costs, scenarios):
        return RiskResult(break_even_monthly_labor_hours=None, issues=[], scenarios=[
            ScenarioResult(name=scenario.name, recurring_monthly_revenue=quote.totals.recurring_monthly,
                           recurring_monthly_cost=quote.internal.recurring_monthly_cost,
                           blended_margin=quote.internal.blended_margin, issues=[]) for scenario in scenarios])

    def samples(self):
        return [SampleOffering(
            sample_key="stub_basic", commercial_template=STUB_KEY, template_version="1", name="Stub basic", description="A stub sample.",
            offering={"name": "Stub offering", "description": "A stub", "deliverables": ["One"], "exclusions": ["None"]},
            catalog=[{"sample_item_key": "widget", "name": "Widget", "kind": "recurring_service", "unit": "each",
                      "billing": "monthly", "sku": "SAMPLE-WIDGET"}],  # SAMPLE-<KEY>, the shipped form (record 9.4, 9.11)
            config={"commercial_template": STUB_KEY, "unit_price": None,
                    "catalog_item_id": str(sample_item_placeholder("stub_basic", "widget"))})]


@pytest.fixture
def stub_template(monkeypatch):
    """Registers the stub for one test. setitem, never a replacement dict: a builtin imported meanwhile stays registered."""
    template = StubTemplate()
    monkeypatch.setitem(registry._TEMPLATES, STUB_KEY, template)
    return template
