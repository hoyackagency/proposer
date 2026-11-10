#!/usr/bin/env python3
"""Add the defensible-estimation tools to the proposer MCP tool allowlist of a Hermes profile's config.yaml.

The names are TOOLS below: the baseline, calculation, audit, findings, independent-check, AI/compute catalog and
sensitivity-comparison tools. Same behavior as ceo_allow_cover_tools.py (whose list parser it reuses): timestamped
backup next to the config, textual insert after the last entry of mcp_servers.proposer.tools.include, unified diff,
idempotent.

Usage: python3 backend/scripts/ceo_allow_estimation_tools.py ~/.hermes/profiles/ceo/config.yaml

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

TOOLS = ("create_estimate_baseline", "list_estimate_baselines", "get_estimate_baseline", "review_estimate_baseline",
         "freeze_estimate_baseline", "supersede_estimate_baseline", "explain_engine_calculation",
         "verify_engine_run", "replay_engine_run", "list_estimate_audit", "get_engine_run_findings",
         "record_independent_check", "list_independent_checks", "reconcile_independent_check",
         "list_ai_assumptions", "list_compute_price_catalog", "create_estimate_comparison",
         "get_estimate_comparison", "list_estimate_comparisons")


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
