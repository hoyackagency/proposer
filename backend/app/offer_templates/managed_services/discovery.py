"""Managed Services discovery schema: the quantity questions a quote needs answered (design record 9.9).

Covers quantity drivers only. A driver is asked only when a quoted component or activity uses it.
"""

from app.offer_templates.contracts import QuantityInput
from app.offer_templates.managed_services.config import ManagedServicesConfig


def discovery_schema(config: ManagedServicesConfig, selected_optional: list[str]) -> dict:
    drivers = config.drivers_used(selected_optional)
    counted = config.drivers_counted()
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            d.key: {"$ref": "#/$defs/QuantityInput", "title": d.label, "x-unit": d.unit, "x-classification": d.classification}
            for d in drivers
        } | {
            d.key: {"$ref": "#/$defs/QuantityInput", "title": d.label, "x-unit": d.unit, "x-classification": d.classification,
                    "x-covered": False}
            for d in counted
        },
        "required": [d.key for d in drivers if d.required],
        "$defs": {"QuantityInput": QuantityInput.model_json_schema()},
    }
    if config.complexity_factors:
        schema["x-complexity-factors"] = [{"key": f.key, "label": f.label} for f in config.complexity_factors]
    return schema
