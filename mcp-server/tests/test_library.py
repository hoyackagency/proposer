"""The options library is built from the OpenAPI document, the offerings API and the registered tool schemas."""

import asyncio
import json
from pathlib import Path

import pytest
import yaml

from proposer_mcp import library
from proposer_mcp.client import ProposerClient, ProposerError
from proposer_mcp.server import build_server
from tests.test_planning_tools import call, tool_names

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "openapi_min.json").read_text())

OFFERINGS = [
    {
        "name": "Managed DevOps", "is_active": True, "default_pricing_method": "t_and_m", "default_billing_rate": 150.0,
        "profile": {
            "key": "managed_devops", "review_gate_default": True,
            "planning": {"enabled": True, "document_profile": "planning", "kinds": ["brd", "frd"],
                         "methodology": "bottom_up", "max_block_hours": 40},
        },
    },
    {"name": "Plain", "is_active": True, "default_pricing_method": "auto",
     "profile": {"key": "plain", "review_gate_default": False, "planning": {"enabled": False}}},
]


class LibraryClient(ProposerClient):
    base_url = "http://test/api/v1"

    def __init__(self, down: bool = False) -> None:
        self.down = down

    def get_backend_json(self, path):
        if self.down:
            raise ProposerError("Could not reach the Proposer backend at http://test (GET /openapi.json): refused")
        return FIXTURE

    def request(self, method, path, *, params=None, json=None, timeout=None):
        if self.down:
            raise ProposerError("Could not reach the Proposer API at http://test")
        return {
            "/offerings": OFFERINGS,
            "/campaigns": [{"id": "c1", "name": "SaaS", "kind": "campaign"}, {"id": "o1", "name": "Managed DevOps", "kind": "offering"}],
            "/msa-templates": [{"filename": "MSA-2026.md"}, {"filename": "MSA-2024.md"}],
            "/company-profile": {"prepared_by": "Test Person"},
        }[path]


def build(offering_key=None, **kwargs):
    client = LibraryClient()
    return library.build_library(build_server(client), client, offering_key, **kwargs)


def row(lib, tool, name):
    return next(r for r in lib["tools"][tool] if r["name"] == name)


def test_effective_defaults_come_from_openapi() -> None:
    lib = build()
    charts = row(lib, "create_proposal", "include_charts")
    assert charts["effective"] is True and charts["source"] == "app"
    assert row(lib, "create_proposal", "msa_template")["effective"] == "MSA-2026.md"
    assert row(lib, "create_proposal", "client_id")["effective"] == "required"
    assert row(lib, "create_proposal", "campaign_ids")["name"] == "campaign_ids"
    assert row(lib, "generate_document", "format")["effective"] == "docx"


def test_offering_overrides_effective() -> None:
    lib = build("managed_devops")
    pricing = row(lib, "create_proposal", "pricing_method")
    assert pricing["effective"] == "t_and_m" and pricing["source"] == "offering"
    assert row(lib, "create_proposal", "review_gate")["effective"] is True
    assert row(lib, "create_proposal", "bidding_methodology")["effective"] == "bottom_up"
    assert row(lib, "write_proposal_from_input", "pricing_method")["source"] == "offering"
    assert row(lib, "update_proposal", "pricing_method")["source"] == "tool"  # an update never sets pricing from an offering
    assert row(lib, "update_proposal", "review_gate")["effective"] is True
    assert row(lib, "update_proposal", "bidding_methodology")["source"] == "offering"
    assert lib["offering"]["key"] == "managed_devops"
    # an offering with planning disabled and an "auto" method sets nothing the app default does not
    plain = build("plain")
    assert row(plain, "create_proposal", "pricing_method")["effective"] == "auto"
    assert row(plain, "create_proposal", "pricing_method")["source"] == "app"
    assert "bidding_methodology" not in plain["offering"]["settings"]


def test_unknown_offering_errors() -> None:
    with pytest.raises(ValueError, match="nope"):
        build("nope")
    client = LibraryClient()
    mcp = build_server(client)
    with pytest.raises(Exception, match="nope"):
        call(mcp, "get_proposal_library", {"offering_key": "nope"})


def test_msa_choices_include_none() -> None:
    choices = build()["choices"]
    assert choices["msa_templates"] == ["MSA-2026.md", "MSA-2024.md", "none"]
    assert choices["prepared_by"] == "Test Person"
    assert choices["campaigns"] == [{"id": "c1", "name": "SaaS"}]
    assert [o["key"] for o in choices["offerings"]] == ["managed_devops", "plain"]


def test_payment_terms_shape() -> None:
    pay = build()["payment_terms"]
    assert "upwork_hourly" in pay["types"] and pay["effective"] == "decided by the writer"
    assert any(f["name"] == "advance_percent" for f in pay["fields"])


def test_recipe_resolves_against_defaults() -> None:
    recipe = build()["recipes"]["upwork_bid"]["arguments"]
    assert recipe["upwork_safe"] is True and recipe["msa_template"] == "none"
    assert "client_id" not in recipe
    lib = build()
    assert lib["recipes"]["upwork_bid"]["resulting_settings"]["include_charts"] is True
    for name, resolved in lib["recipes"].items():
        real = {r["name"] for r in lib["tools"][resolved["tool"]] if r["exposed"]}
        assert set(resolved["arguments"]) <= real, name


def test_stale_note_reported() -> None:
    notes = library.load_notes()
    notes["notes"]["create_proposal.nonexistent"] = "x"
    notes["recipes"]["bad"] = {"tool": "create_proposal", "overrides": {"nonexistent": 1}}
    stale = build(notes_data=notes)["stale_notes"]
    assert "create_proposal.nonexistent" in stale and "recipes.bad.nonexistent" in stale


def test_shipped_notes_have_no_stale_keys() -> None:
    assert build()["stale_notes"] == []


def test_no_default_values_in_notes_file() -> None:
    data = yaml.safe_load(library.NOTES_PATH.read_text())
    assert set(data) == {"notes", "recipes"}
    for recipe in data["recipes"].values():
        assert set(recipe) == {"description", "tool", "overrides"}


def test_notes_hold_no_dollar_amounts() -> None:
    data = yaml.safe_load(library.NOTES_PATH.read_text())
    for key, note in data["notes"].items():
        assert "$" not in str(note), f"note {key} restates a value"


def test_markdown_tables_have_consistent_columns() -> None:
    def cols(line: str) -> int:
        return len(line.replace("\\|", "").strip().strip("|").split("|"))

    header = None
    checked = 0
    for line in library.render_markdown(build()).splitlines():
        if not line.startswith("|"):
            header = None
            continue
        if header is None:
            header = cols(line)
        assert cols(line) == header, line
        checked += 1
    assert checked > 10


def test_backend_down_gives_clear_error() -> None:
    client = LibraryClient(down=True)
    mcp = build_server(client)
    with pytest.raises(Exception, match="backend"):
        call(mcp, "get_proposal_library", {})


def test_tool_and_resource_registered() -> None:
    client = LibraryClient()
    mcp = build_server(client)
    assert "get_proposal_library" in tool_names(mcp)
    content, _ = call(mcp, "get_proposal_library", {})
    structured = json.loads(content[0].text)
    assert set(structured) >= {"generated_at", "offering", "tools", "payment_terms", "choices", "recipes", "stale_notes"}
    uris = {str(r.uri) for r in asyncio.run(mcp.list_resources())}
    assert "proposer://library" in uris
    text = library.render_markdown(build())
    assert "create_proposal" in text and "upwork_bid" in text
    assert "Arguments:" in text and "Resulting settings:" in text
    assert "msa_template" in text and "include_charts" in text
