#!/usr/bin/env python3
"""Add the commercial-template tools to the proposer MCP tool allowlist of a Hermes profile's config.yaml.

The names are TOOLS below: the offering-template, sample-offering, offering-blueprint (list and get), clone, commercial-configuration, validation,
version, discovery-requirement, price-calculation, margin-simulation, labor-role and catalog-cost-version tools
(seventeen in all). A profile that already allows the first fifteen gains the two blueprint tools. Same behavior as ceo_allow_cover_tools.py (whose list parser it reuses): timestamped backup next to
the config, textual insert after the last entry of mcp_servers.proposer.tools.include, unified diff, idempotent.

Usage: python3 backend/scripts/ceo_allow_offer_template_tools.py ~/.hermes/profiles/ceo/config.yaml

The owner runs this by hand at deploy; nothing in the repo or the agents does. Restart the Hermes gateway afterwards.
"""

from __future__ import annotations

import difflib
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ceo_allow_cover_tools import ITEM, _include_block  # noqa: E402

TOOLS = ("list_offering_templates", "get_offering_template", "list_sample_offerings", "list_offering_blueprints",
         "get_offering_blueprint", "import_sample_offering", "clone_offering", "get_offering_commercial", "update_offering_commercial", "validate_offering",
         "list_offering_versions", "get_offering_version", "get_offering_discovery_requirements",
         "calculate_offering_price", "simulate_offering_margin", "list_labor_roles", "list_catalog_cost_versions")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    config = Path(argv[1]).expanduser()
    if not config.is_file():
        print(f"error: {config} is not a file", file=sys.stderr)
        return 2
    original = config.read_text()
    lines = original.splitlines(keepends=True)
    first, after, indent = _include_block(lines)
    present = {ITEM.match(line).group(2).strip("'\"") for line in lines[first:after] if ITEM.match(line)}
    missing = [name for name in TOOLS if name not in present]
    if not missing:
        print(f"{config}: already allows {', '.join(TOOLS)}; nothing to do")
        return 0
    if not lines[after - 1].endswith("\n"):
        lines[after - 1] += "\n"
    updated = lines[:after] + [f"{indent}- {name}\n" for name in missing] + lines[after:]
    backup = config.with_name(f"{config.name}.bak-{datetime.now().strftime('%Y%m%dT%H%M%S')}")
    shutil.copy2(config, backup)
    config.write_text("".join(updated))
    print(f"backup: {backup}")
    sys.stdout.writelines(difflib.unified_diff(original.splitlines(keepends=True), updated, str(backup), str(config)))
    print(f"added: {', '.join(missing)}. Restart the Hermes gateway so the ceo profile reloads its tool list.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
