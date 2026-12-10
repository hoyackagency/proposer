from decimal import Decimal

from app.offer_templates.contracts import QuantityInput, QuoteRequest
from app.offer_templates.software_development.discovery import discovery_schema
from app.offer_templates.software_development.quote import calculate_quote
from tests.sd_fixtures import costs, hoyack_config


def test_flags_are_zero_one():
    props = discovery_schema(hoyack_config(), [])["properties"]
    for key in ("has_ux", "prototype", "repository_access"):
        assert props[key]["$ref"] == "#/$defs/QuantityInput" and props[key]["x-kind"] == "flag"
        assert props[key]["x-values"] == [0, 1] and "enum" not in props[key] and "type" not in props[key]
    assert props["ux_views"]["x-kind"] == "count" and props["ux_views"]["x-unit"] == "view"
    assert props["ux_views"]["$ref"] == "#/$defs/QuantityInput"


def test_choices_listed_from_config():
    schema = discovery_schema(hoyack_config(("greenfield", "audit")), [])
    assert schema["x-choices"] == {"engagement_kind": ["greenfield", "audit"], "tier": ["poc", "sprint", "program"],
                                   "billing": ["catalog_tier", "actual_hours"]}


def test_required_follows_kinds():
    green = set(discovery_schema(hoyack_config(("greenfield",)), [])["required"])
    allk = set(discovery_schema(hoyack_config(), [])["required"])
    assert "ux_views" in green and "repos_or_locations" not in green and "tm_hours" not in green
    assert {"repos_or_locations", "approx_loc_k", "repository_access"} <= allk
    selected = set(discovery_schema(hoyack_config(("greenfield",)), ["tm_engineering"])["required"])
    assert "tm_hours" in selected


def test_evidence_note_only_when_brownfield_allowed():
    assert "x-evidence" not in discovery_schema(hoyack_config(("greenfield", "audit")), [])
    note = discovery_schema(hoyack_config(("brownfield",)), [])["x-evidence"]
    assert "repos_or_locations" in note and "repository_access" in note and "confirm" in note.lower()


def test_request_built_from_schema_shape_validates_and_calculates():
    """Every driver, flags included, is a QuantityInput object; a confirmed access flag takes the quote out of assessment-first."""
    config = hoyack_config(("brownfield",))
    schema = discovery_schema(config, [])
    refs = {key for key, prop in schema["properties"].items() if prop.get("$ref") == "#/$defs/QuantityInput"}
    assert {"repository_access", "repos_or_locations"} <= refs
    payload = {key: {"value": 1 if schema["properties"][key]["x-kind"] == "flag" else 2, "source": "confirmed"}
               for key in schema["required"]}
    payload["repository_access"] = {"value": 1, "source": "confirmed"}
    request = QuoteRequest.model_validate({"quantities": payload})
    assert all(isinstance(v, QuantityInput) for v in request.quantities.values())
    assert request.quantities["repository_access"].value == Decimal(1)
    result = calculate_quote(request, config, costs())
    assert result.state == "calculated", result.issues
    assert "assessment_first" not in [i.code for i in result.issues]
