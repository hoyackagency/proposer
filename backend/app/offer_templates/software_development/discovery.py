"""Software development discovery schema: the scope questions a quote needs answered (Plan 3, design record 9.9)."""

from typing import get_args

from app.offer_templates.contracts import QuantityInput
from app.offer_templates.software_development.config import (
    BillingMode,
    BlocksOver,
    PerDriver,
    PlanningTier,
    SoftwareDevelopmentConfig,
)


def _required(config: SoftwareDevelopmentConfig, selected_optional: list[str]) -> set[str]:
    """Drivers an item reads for any allowed kind, plus the drivers of the selected capacity blocks and time and materials."""
    allowed = set(config.engagement_kinds)
    used: set[str] = set()
    for item in config.planning.items:
        if not allowed & set(item.kinds):
            continue
        if isinstance(item.quantity, (PerDriver, BlocksOver)):
            used.add(item.quantity.driver)
        used.update(item.when)
    selected = set(selected_optional)
    for block in config.capacity_blocks:
        if block.key in selected and block.expected_hours_driver is not None:
            used.add(block.expected_hours_driver)
    for tm in config.time_and_materials:
        if tm.key in selected:
            used.add(tm.hours_driver)
    if "brownfield" in allowed:
        used.update((config.assessment.repos_driver, config.assessment.access_flag))
    return {d.key for d in config.drivers if d.required and d.key in used}


def _property(driver) -> dict:
    base = {"title": driver.label, "x-unit": driver.unit, "x-kind": driver.kind}
    if driver.kind == "flag":  # same object shape as a count (a flag carries a source too); the value must be 0 or 1
        base["x-values"] = [0, 1]
    return {"$ref": "#/$defs/QuantityInput", **base}


def discovery_schema(config: SoftwareDevelopmentConfig, selected_optional: list[str]) -> dict:
    required = _required(config, selected_optional)
    schema: dict = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "properties": {d.key: _property(d) for d in config.drivers},
        "required": [d.key for d in config.drivers if d.key in required],
        "x-choices": {"engagement_kind": list(config.engagement_kinds), "tier": list(get_args(PlanningTier)),
                      "billing": list(get_args(BillingMode))},
        "$defs": {"QuantityInput": QuantityInput.model_json_schema()},
    }
    if "brownfield" in config.engagement_kinds:
        schema["x-evidence"] = (
            f"A brownfield quote prices beyond assessment only when {config.assessment.repos_driver} is confirmed or "
            f"inventoried and {config.assessment.access_flag} is confirmed. Confirm both before quoting.")
    return schema
