from app.offer_templates.software_development.discovery import discovery_schema
from tests.sd_fixtures import hoyack_config


def test_flags_are_zero_one():
    props = discovery_schema(hoyack_config(), [])["properties"]
    for key in ("has_ux", "prototype", "repository_access"):
        assert props[key]["type"] == "integer" and props[key]["enum"] == [0, 1] and props[key]["x-kind"] == "flag"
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
