"""The Managed Services commercial template and its registration."""
import json
from pathlib import Path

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


register(ManagedServicesTemplate())
