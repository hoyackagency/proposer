"""Capture of the pre-2b (engine ot-1) quotes of the filled sample fixtures (controller ruling R1).

`python -m tests.ms_pre_2b_capture` rewrites tests/fixtures/ms_pre_2b_quotes.json from the current engine. It was run once
at 276287a, before any 2b change; the committed file is the oracle test_pre_2b_config_quotes_unchanged compares against.
"""
import json
from decimal import Decimal as D
from pathlib import Path

from app.offer_templates.contracts import CostEntry, CostSnapshot, QuantityInput, QuoteRequest
from app.offer_templates.managed_services.config import ManagedServicesConfig
from app.offer_templates.managed_services.quote import calculate_quote
from app.offer_templates.managed_services.template import ManagedServicesTemplate
from tests import managed_services_fixtures as fx

PATH = Path(__file__).parent / "fixtures" / "ms_pre_2b_quotes.json"
COMPARED = ("lines", "totals", "issues", "state")


def _costs(config: ManagedServicesConfig) -> CostSnapshot:
    entries = {f"role:{a.role_key}": CostEntry(allocation_key=f"role:{a.role_key}", unit_cost=D("50"), currency="USD",
                                               source="labor_role", ref_id=a.role_key) for a in config.activities}
    for c in config.components:
        entries[c.cost_key] = CostEntry(allocation_key=c.cost_key, unit_cost=D("12"), currency="USD", source="config", ref_id=c.key)
    return CostSnapshot(as_of=fx.AS_OF, entries=entries)


def cases() -> dict[str, tuple[ManagedServicesConfig, QuoteRequest]]:
    out = {"ac06": (fx.config(), fx.request()), "ac06_extended": (fx.config(fx.extended()), fx.request(
        quantities=fx.qty(users=50, endpoints=65, licenses=50, sites=1, phone_seats=20), selected_optional=["voip", "onboarding"]))}
    for s in ManagedServicesTemplate().samples():
        config = ManagedServicesConfig.model_validate(fx.fill_numbers(s.config))
        optional = [c.key for c in config.components if c.requirement == "optional"]
        quantities = {d.key: QuantityInput(value=D("10"), source="confirmed") for d in config.drivers}
        out[f"sample_{s.sample_key}"] = (config, QuoteRequest(quantities=quantities, mode="firm", as_of=fx.AS_OF,
                                                              selected_optional=optional, term_months=24))
    return out


def compared(config: ManagedServicesConfig, request: QuoteRequest) -> dict:
    dumped = calculate_quote(request, config, _costs(config)).model_dump(mode="json")
    for line in dumped["lines"]:
        line.pop("margin_source", None)  # Plan 2b task 8 adds this internal field (where a margin came from); no other line field moved
    return {k: dumped[k] for k in COMPARED}


def capture() -> dict:
    return {name: compared(config, request) for name, (config, request) in cases().items()}


if __name__ == "__main__":
    PATH.write_text(json.dumps(capture(), indent=1, sort_keys=True) + "\n")
