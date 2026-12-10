"""The Software development commercial template and its registration."""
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
from app.offer_templates.registry import register
from app.offer_templates.software_development import TEMPLATE_VERSION
from app.offer_templates.software_development.config import SoftwareDevelopmentConfig
from app.offer_templates.software_development.discovery import discovery_schema
from app.offer_templates.software_development.quote import calculate_quote
from app.offer_templates.software_development.risk import evaluate_risk
from app.offer_templates.software_development.validation import (
    size_issue,
    validate_config,
)
from app.offer_templates.software_development.workload import (
    cost_keys,
    estimate_workload,
)


def _blank(node):
    """A copy with every optional number None: rates, block prices, margin floor, discount limit, stale-cost limit, the
    due-at-signing share and the fee band. A required number (catalog hours, tier rules, a divisor or block size) is
    method and stays, as do keys, names, kinds, drivers, terms text and choices. A bool is a choice, not a number."""
    if isinstance(node, BaseModel):
        out = {}
        for name, field in type(node).model_fields.items():
            value = getattr(node, name)
            if (isinstance(value, (Decimal, int)) and not isinstance(value, bool)
                    and NoneType in get_args(field.annotation)):
                out[name] = None
            else:
                out[name] = _blank(value)
        return out
    return [_blank(item) for item in node] if isinstance(node, list) else node


class SoftwareDevelopmentTemplate:
    key = "software_development"
    version = TEMPLATE_VERSION
    name = "Software development"
    description = ("Planning-first software work: greenfield, brownfield and audit engagements priced from the approved "
                   "planning catalog, with time and materials and capacity blocks for work after scope validation.")
    estimation_model = "planning_catalog"

    def configuration_schema(self) -> dict:
        return SoftwareDevelopmentConfig.model_json_schema()

    def parse_config(self, raw: dict) -> BaseModel:
        return SoftwareDevelopmentConfig.model_validate(raw)

    def discovery_schema(self, config: SoftwareDevelopmentConfig, selected_optional: list[str]) -> dict:
        return discovery_schema(config, selected_optional)

    def validate_offer(self, config: SoftwareDevelopmentConfig, costs: CostSnapshot) -> ValidationResult:
        return validate_config(config, costs)

    def estimate_workload(self, request: QuoteRequest, config: SoftwareDevelopmentConfig, costs: CostSnapshot) -> WorkloadResult:
        return estimate_workload(request, config, costs)

    def calculate_quote(self, request: QuoteRequest, config: SoftwareDevelopmentConfig, costs: CostSnapshot) -> QuoteResult:
        return calculate_quote(request, config, costs)

    def evaluate_risk(
        self, quote: QuoteResult, request: QuoteRequest, config: SoftwareDevelopmentConfig, costs: CostSnapshot,
        scenarios: list[Scenario],
    ) -> RiskResult:
        return evaluate_risk(quote, request, config, costs, scenarios)

    def samples(self) -> list[SampleOffering]:
        folder = Path(__file__).parent / "samples"
        return [SampleOffering.model_validate(json.loads(p.read_text(encoding="utf-8"))) for p in sorted(folder.glob("*.json"))]

    def cost_keys(self, config: SoftwareDevelopmentConfig) -> list[CostRef]:
        """None for a configuration above a size cap: validation refuses it without needing a cost."""
        return [] if size_issue(config) is not None else cost_keys(config)

    def config_summary(self, config: SoftwareDevelopmentConfig) -> dict[str, int]:
        return {"planning_items": len(config.planning.items), "roles": len(config.roles),
                "capacity_blocks": len(config.capacity_blocks), "time_and_materials": len(config.time_and_materials)}

    def blank_config(self, config: SoftwareDevelopmentConfig) -> dict:
        """The configuration as a saved starting point: no rate, block price, margin floor, discount limit or fee band.
        Pure; the result is parsed again, so it is normalised and known to be valid."""
        return SoftwareDevelopmentConfig.model_validate(_blank(config)).model_dump(mode="json")


register(SoftwareDevelopmentTemplate())
