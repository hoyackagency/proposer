"""The Managed Services commercial template and its registration."""
import json
from decimal import Decimal
from pathlib import Path
from types import NoneType
from typing import get_args

from pydantic import BaseModel

from app.offer_templates.contracts import (
    CostRef,
    CostSnapshot,
    QuoteRequest,
    QuoteResult,
    RiskResult,
    SampleOffering,
    Scenario,
    ValidationResult,
    WorkloadResult,
)
from app.offer_templates.managed_services import TEMPLATE_VERSION
from app.offer_templates.managed_services.config import CatalogCost, ManagedServicesConfig
from app.offer_templates.managed_services.discovery import discovery_schema
from app.offer_templates.managed_services.quote import calculate_quote
from app.offer_templates.managed_services.risk import evaluate_risk
from app.offer_templates.managed_services.validation import size_issue, validate_config
from app.offer_templates.managed_services.workload import estimate_workload
from app.offer_templates.registry import register


# Unset whatever their type: tiers and supplier terms hold a tenant's prices and commitments. Every other tenant number
# is an optional exact decimal or an optional whole number (the customer's term in months, the stale-cost limit in days)
# and is found by its annotation.
_BLANKED = {"tiers": [], "supplier": None}


def _blank(node):
    """A copy with every optional number None. A required Decimal (a quantity rule's multiplier, allowance or fixed
    quantity) is structure and stays, as do keys, names, categories, kinds, drivers, terms text and choices, and the
    currency. A bool is a choice, not a number."""
    if isinstance(node, BaseModel):
        out = {}
        for name, field in type(node).model_fields.items():
            value = getattr(node, name)
            if name in _BLANKED:
                out[name] = _BLANKED[name]
            elif (isinstance(value, (Decimal, int)) and not isinstance(value, bool)
                  and NoneType in get_args(field.annotation)):
                out[name] = None
            else:
                out[name] = _blank(value)
        return out
    return [_blank(item) for item in node] if isinstance(node, list) else node


class ManagedServicesTemplate:
    key = "managed_services"
    version = TEMPLATE_VERSION
    name = "Managed and recurring services"
    description = "Recurring services of any industry, priced from quantity drivers, component costs and labor workload."
    estimation_model = "Quantity drivers, component costs and labor workload by role"

    def configuration_schema(self) -> dict:
        return ManagedServicesConfig.model_json_schema()

    def parse_config(self, raw: dict) -> BaseModel:
        return ManagedServicesConfig.model_validate(raw)

    def discovery_schema(self, config: ManagedServicesConfig, selected_optional: list[str]) -> dict:
        return discovery_schema(config, selected_optional)

    def validate_offer(self, config: ManagedServicesConfig, costs: CostSnapshot) -> ValidationResult:
        return validate_config(config, costs)

    def estimate_workload(self, request: QuoteRequest, config: ManagedServicesConfig, costs: CostSnapshot) -> WorkloadResult:
        return estimate_workload(request, config, costs)

    def calculate_quote(self, request: QuoteRequest, config: ManagedServicesConfig, costs: CostSnapshot) -> QuoteResult:
        return calculate_quote(request, config, costs)

    def evaluate_risk(
        self, quote: QuoteResult, request: QuoteRequest, config: ManagedServicesConfig, costs: CostSnapshot,
        scenarios: list[Scenario],
    ) -> RiskResult:
        return evaluate_risk(quote, request, config, costs, scenarios)

    def samples(self) -> list[SampleOffering]:
        folder = Path(__file__).parent / "samples"
        return [SampleOffering.model_validate(json.loads(p.read_text(encoding="utf-8"))) for p in sorted(folder.glob("*.json"))]

    def cost_keys(self, config: ManagedServicesConfig) -> list[CostRef]:
        """The costs to resolve, each once. None for a configuration above a size cap: each ref is a database lookup, and
        validation refuses that configuration (too_many_*) without needing a cost."""
        if size_issue(config) is not None:
            return []
        refs = [
            CostRef(c.cost_key, "catalog_item", str(c.cost.catalog_item_id))
            for c in config.components
            if isinstance(c.cost, CatalogCost)
        ]
        refs.extend(CostRef(f"role:{a.role_key}", "labor_role", a.role_key) for a in config.activities)
        return list(dict.fromkeys(refs))

    def config_summary(self, config: ManagedServicesConfig) -> dict[str, int]:
        return {"drivers": len(config.drivers), "components": len(config.components), "activities": len(config.activities)}

    def blank_config(self, config: ManagedServicesConfig) -> dict:
        """The configuration as a saved starting point: no price, margin, markup, cost, labor hours, minimum, policy
        limit, tier, supplier term or customer term. Pure; the result is parsed again, so it is normalised and known to
        be valid."""
        return ManagedServicesConfig.model_validate(_blank(config)).model_dump(mode="json")


register(ManagedServicesTemplate())
