"""The proposal options library: every argument of the main proposal tools, what an omitted one becomes, the live
choices and ready-made recipes. Built from code and live API data on every call; library_notes.yaml adds explanations
and recipe overrides only, never a default value."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
from typing import Any

import yaml
from mcp.server.mcpserver.exceptions import ToolError

from .client import ProposerClient

LIBRARY_TOOLS = ("create_proposal", "update_proposal", "write_proposal_from_input", "generate_document")
# The request schema (an OpenAPI component) behind each tool and the source label of its defaults.
TOOL_SCHEMAS = {
    "create_proposal": ("ProposalCreate", "app"),
    "update_proposal": ("ProposalUpdate", "app"),
    "write_proposal_from_input": ("ProposalWriterInputRequest", "writer"),
}
ARG_TO_FIELD = {"campaign_ids": "campaign_ids_json"}
# Which offering settings reach each tool. bind_offering runs on create_proposal and on update_proposal when it is sent
# an offering_key (it sets the planning fields on a proposal still at defaults); the review gate falls back to the
# offering's default for both. A write has no offering_key: write_proposal_from_input only picks up the pricing method,
# which the writer reads from the offering already bound to the proposal. update_proposal never changes pricing_method.
PLANNING_SETTINGS = ("document_profile", "planning_document_kinds", "bidding_methodology", "max_block_hours")
OFFERING_SETTINGS = {
    "create_proposal": (*PLANNING_SETTINGS, "review_gate", "pricing_method"),
    "update_proposal": (*PLANNING_SETTINGS, "review_gate"),
    "write_proposal_from_input": ("pricing_method",),
}
NOTES_PATH = Path(__file__).with_name("library_notes.yaml")
NONE_MSA = "none"
REQUIRED = "required"


class UnknownOffering(ToolError, ValueError):
    """The offering_key matches no offering."""


def load_notes() -> dict[str, Any]:
    data = yaml.safe_load(NOTES_PATH.read_text(encoding="utf-8")) or {}
    return {"notes": dict(data.get("notes") or {}), "recipes": dict(data.get("recipes") or {})}


def _type_of(prop: dict[str, Any]) -> str:
    if "$ref" in prop:
        return prop["$ref"].rsplit("/", 1)[-1]
    if "type" in prop:
        kind = prop["type"]
        if kind == "array" and isinstance(prop.get("items"), dict):
            return f"array<{_type_of(prop['items'])}>"
        return str(kind)
    options = prop.get("anyOf") or prop.get("oneOf") or []
    return " or ".join(dict.fromkeys(_type_of(option) for option in options)) or "any"


def _enum_of(prop: dict[str, Any]) -> list[Any] | None:
    if "enum" in prop:
        return list(prop["enum"])
    for option in prop.get("anyOf") or []:
        if isinstance(option, dict) and "enum" in option:
            return list(option["enum"])
    return None


def _tool_properties(server: Any) -> dict[str, dict[str, Any]]:
    """tool name -> {"properties": {...}, "required": [...]} from the tools registered on the server."""
    return {
        info.name: {"properties": info.parameters.get("properties", {}), "required": info.parameters.get("required", [])}
        for info in server._tool_manager.list_tools()
        if info.name in LIBRARY_TOOLS
    }


def _offering_settings(record: dict[str, Any]) -> dict[str, Any]:
    """What an offering sets on a proposal: the planning fields bind_offering applies when the offering's planning is
    enabled, the review gate it defaults to, and its pricing method (applied by the writer unless it is "auto")."""
    profile = record.get("profile") or {}
    settings: dict[str, Any] = {}
    planning = profile.get("planning") or {}
    if planning.get("enabled"):
        settings["document_profile"] = planning.get("document_profile")
        settings["planning_document_kinds"] = list(planning.get("kinds") or [])
        settings["bidding_methodology"] = planning.get("methodology")
        settings["max_block_hours"] = planning.get("max_block_hours")
    if profile.get("review_gate_default") is not None:
        settings["review_gate"] = profile["review_gate_default"]
    method = record.get("default_pricing_method")
    if method and method != "auto":
        settings["pricing_method"] = method
    return settings


def _find_offering(client: ProposerClient, key: str, offerings: list[dict[str, Any]]) -> dict[str, Any]:
    for record in offerings:
        if (record.get("profile") or {}).get("key") == key:
            return record
    keys = sorted((record.get("profile") or {}).get("key", "") for record in offerings)
    raise UnknownOffering(f"Unknown offering_key {key!r}. Known offering keys: {', '.join(keys) or 'none'}.")


def _rows(
    tool: str,
    tool_info: dict[str, Any],
    schema: dict[str, Any] | None,
    schema_source: str,
    overlay: dict[str, Any],
    notes: dict[str, str],
) -> list[dict[str, Any]]:
    fields = (schema or {}).get("properties", {})
    exposed = tool_info["properties"]
    required = set(tool_info["required"])
    rows: list[dict[str, Any]] = []
    seen_fields: set[str] = set()

    def build(name: str, exposed_arg: bool, tool_prop: dict | None, field_name: str | None) -> dict[str, Any]:
        field = fields.get(field_name) if field_name else None
        prop = tool_prop if tool_prop is not None else (field or {})
        row: dict[str, Any] = {
            "name": name,
            "type": _type_of(prop or {}),
            "exposed": exposed_arg,
            "default": None,
            "effective": None,
            "source": "tool",
            "description": (field or {}).get("description") or (tool_prop or {}).get("description") or "",
            "note": notes.get(f"{tool}.{name}", ""),
        }
        enum = _enum_of(prop or {})
        if enum is not None:
            row["enum"] = enum
        if exposed_arg and name in required:
            row["effective"], row["source"] = REQUIRED, "tool"
            return row
        tool_has_default = bool(tool_prop) and "default" in tool_prop
        field_has_default = bool(field) and "default" in field
        if tool_has_default:
            row["default"] = tool_prop["default"]
        elif field_has_default:
            row["default"] = field["default"]
        if tool_has_default and tool_prop["default"] is not None:
            row["effective"] = tool_prop["default"]
            row["source"] = schema_source if field_has_default and field["default"] == tool_prop["default"] else "tool"
        elif field_has_default and field["default"] is not None:
            row["effective"], row["source"] = field["default"], schema_source
        if name in overlay:
            row["effective"], row["source"] = overlay[name], "offering"
        return row

    for name, prop in exposed.items():
        field_name = ARG_TO_FIELD.get(name, name) if schema else None
        if field_name and field_name not in fields:
            field_name = None  # a mismatch with the schema: listed as a tool argument
        if field_name:
            seen_fields.add(field_name)
        rows.append(build(name, True, prop, field_name))
    for field_name in fields:
        if field_name not in seen_fields:
            rows.append(build(field_name, False, None, field_name))
    return rows


def _payment_terms(openapi: dict[str, Any]) -> dict[str, Any]:
    schema = openapi.get("components", {}).get("schemas", {}).get("PaymentTerms", {})
    props = schema.get("properties", {})
    return {
        "types": list(props.get("type", {}).get("enum", [])),
        "fields": [
            {"name": name, "type": _type_of(prop), "default": prop.get("default"), "required": name in schema.get("required", [])}
            for name, prop in props.items()
        ],
        "effective": "decided by the writer",
    }


def _resolve_recipes(recipes: dict[str, Any], rows_by_tool: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    for name, recipe in recipes.items():
        tool = recipe.get("tool", "create_proposal")
        known = [row for row in rows_by_tool.get(tool, []) if row["effective"] is not None and row["effective"] != REQUIRED]
        overrides = dict(recipe.get("overrides") or {})
        # arguments is a callable set: only real arguments of the tool. Settings the tool cannot send are reported apart.
        arguments = {row["name"]: row["effective"] for row in known if row["exposed"]}
        arguments.update(overrides)
        resulting = {row["name"]: row["effective"] for row in known if not row["exposed"]}
        resolved[name] = {
            "description": recipe.get("description", ""),
            "tool": tool,
            "overrides": overrides,
            "arguments": arguments,
            "resulting_settings": resulting,
        }
    return resolved


def _stale(notes: dict[str, str], recipes: dict[str, Any], rows_by_tool: dict[str, list[dict[str, Any]]]) -> list[str]:
    known = {f"{tool}.{row['name']}" for tool, rows in rows_by_tool.items() for row in rows}
    stale = [key for key in notes if key not in known]
    for name, recipe in recipes.items():
        tool = recipe.get("tool", "create_proposal")
        names = {row["name"] for row in rows_by_tool.get(tool, [])}
        if tool not in rows_by_tool:
            stale.append(f"recipes.{name}.tool")
        stale.extend(f"recipes.{name}.{arg}" for arg in (recipe.get("overrides") or {}) if arg not in names)
    return sorted(stale)


def build_library(server: Any, client: ProposerClient, offering_key: str | None = None, *, notes_data: dict[str, Any] | None = None) -> dict[str, Any]:
    notes_data = notes_data if notes_data is not None else load_notes()
    notes, recipes = notes_data["notes"], notes_data["recipes"]
    openapi = client.get_backend_json("/openapi.json")
    schemas = openapi.get("components", {}).get("schemas", {})
    offerings = client.get("/offerings")
    campaigns = client.get("/campaigns")
    msa_templates = client.get("/msa-templates")
    profile = client.get("/company-profile")

    offering: dict[str, Any] | None = None
    settings: dict[str, Any] = {}
    if offering_key is not None:
        record = _find_offering(client, offering_key, offerings)
        settings = _offering_settings(record)
        offering = {"key": offering_key, "name": record.get("name"), "settings": settings}

    tool_info = _tool_properties(server)
    rows_by_tool: dict[str, list[dict[str, Any]]] = {}
    for tool in LIBRARY_TOOLS:
        schema_name, source = TOOL_SCHEMAS.get(tool, (None, "tool"))
        schema = schemas.get(schema_name) if schema_name else None
        overlay = {k: v for k, v in settings.items() if k in OFFERING_SETTINGS.get(tool, ())}
        rows_by_tool[tool] = _rows(tool, tool_info.get(tool, {"properties": {}, "required": []}), schema, source, overlay, notes)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "offering": offering,
        "tools": rows_by_tool,
        "payment_terms": _payment_terms(openapi),
        "choices": {
            "offerings": [
                {"key": (o.get("profile") or {}).get("key"), "name": o.get("name"), "is_active": o.get("is_active")}
                for o in offerings
            ],
            "campaigns": [{"id": c.get("id"), "name": c.get("name")} for c in campaigns if c.get("kind", "campaign") == "campaign"],
            "msa_templates": [t.get("filename") for t in msa_templates] + [NONE_MSA],
            "prepared_by": profile.get("prepared_by"),
        },
        "recipes": _resolve_recipes(recipes, rows_by_tool),
        "stale_notes": _stale(notes, recipes, rows_by_tool),
    }


def _cell(value: Any) -> str:
    """One Markdown table cell: a pipe or newline inside a value must not start a new column or row."""
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(library: dict[str, Any]) -> str:
    lines = ["# Proposal options library", "", f"Generated {library['generated_at']}.", ""]
    offering = library.get("offering")
    if offering:
        lines += [f"## Offering {offering['key']} ({offering.get('name')})", ""]
        lines += [f"- {key}: {value}" for key, value in offering["settings"].items()] or ["- sets nothing"]
        lines.append("")
    for tool, rows in library["tools"].items():
        lines += [f"## {tool}", "", "| argument | type | effective if omitted | source | note |", "|---|---|---|---|---|"]
        for row in rows:
            name = row["name"] if row["exposed"] else f"{row['name']} (not an argument)"
            lines.append("| " + " | ".join(_cell(v) for v in (name, row["type"], row["effective"], row["source"], row["note"])) + " |")
        lines.append("")
    pay = library["payment_terms"]
    lines += ["## payment_terms", "", f"Types: {', '.join(pay['types'])}. Unset: {pay['effective']}.", ""]
    choices = library["choices"]
    lines += ["## Choices", "", "Offerings: " + ", ".join(str(o["key"]) for o in choices["offerings"]),
              "MSA templates: " + ", ".join(choices["msa_templates"]), f"Prepared by: {choices['prepared_by']}", ""]
    lines += ["## Recipes", ""]
    for name, recipe in library["recipes"].items():
        lines.append(f"- {name} ({recipe['tool']}): {recipe['description']}")
        lines.append(f"  - Arguments: {json.dumps(recipe['arguments'], default=str)}")
        lines.append(f"  - Resulting settings: {json.dumps(recipe['resulting_settings'], default=str)}")
        lines.append(f"  - Overrides: {recipe['overrides']}")
    if library["stale_notes"]:
        lines += ["", "Stale notes: " + ", ".join(library["stale_notes"])]
    return "\n".join(lines) + "\n"
