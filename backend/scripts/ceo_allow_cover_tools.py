#!/usr/bin/env python3
"""Add the cover and source tools to the proposer MCP tool allowlist of a Hermes profile's config.yaml.

The names are TOOLS below: pick_cover and retry_cover, and the recording and source read/review tools. Destructive tools
(delete_client) are never added here: granting one is the owner's own edit.

Usage: python3 backend/scripts/ceo_allow_cover_tools.py ~/.hermes/profiles/ceo/config.yaml

The owner runs this by hand; nothing in the repo or the agents does. It makes a timestamped backup next to the config
(config.yaml.bak-YYYYmmddTHHMMSS), inserts the missing names after the last entry of mcp_servers.proposer.tools.include,
prints a unified diff and is idempotent: a second run changes nothing and makes no backup. The edit is textual, so the
rest of the file (comments, order, quoting) is untouched. Restart the Hermes gateway afterwards so the profile re-reads it.
"""

from __future__ import annotations

import difflib
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

TOOLS = ("pick_cover", "retry_cover", "list_recordings", "list_sources", "review_source", "get_definition_preview",
         "create_definition_snapshot")
ITEM = re.compile(r"^(\s*)-\s+(\S+)\s*$")


def _include_block(lines: list[str]) -> tuple[int, int, str]:
    """(first item line, index after the last item, item indent) of mcp_servers.proposer.tools.include."""
    path = ["mcp_servers", "proposer", "tools", "include"]
    depth, indents = 0, []
    for number, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        while indents and indents[-1][0] >= indent and not (indent == indents[-1][0] and line.lstrip().startswith("- ")):
            indents.pop()
        key = re.match(r"\s*([A-Za-z0-9_.-]+):", line)
        if key and not line.lstrip().startswith("- "):
            indents.append((indent, key.group(1)))
        if [name for _, name in indents] == path:
            first = number + 1
            end = first
            while end < len(lines) and (ITEM.match(lines[end]) or not lines[end].strip()):
                if ITEM.match(lines[end]):
                    last = end
                end += 1
            if first >= len(lines) or not ITEM.match(lines[first]):
                break
            return first, last + 1, ITEM.match(lines[first]).group(1)
    raise SystemExit(f"error: no mcp_servers.proposer.tools.include list found; nothing changed")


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
