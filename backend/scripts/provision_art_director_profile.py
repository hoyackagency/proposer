#!/usr/bin/env python3
"""Create the art-director Hermes profile (WS5) from the no-tools adversary-ceo-sol profile.

It writes config.yaml (reasoning medium, no API-server tools, memory off, X Search disabled), SOUL.md from the repo
(hermes/souls/art-director.md) and a 0600 .env holding only API_SERVER_KEY. An existing
profile is never overwritten; --update-soul rewrites only its SOUL.md. Without --apply nothing is written.
Restart the gateway afterwards: systemctl --user restart hermes-gateway.service
"""

import argparse
import os
import shutil
import tempfile
from pathlib import Path

import yaml

SOURCE = "adversary-ceo-sol"
NAME = "art-director"
# The souls live in hermes/souls/ at the repo root (/app/hermes in the image).
HERMES = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists()) / "hermes"
SOUL = HERMES / "souls" / "art-director.md"


def provision(root: Path, apply: bool = False, update_soul: bool = False) -> str:
    profiles = root / "profiles"
    dest = profiles / NAME
    soul = SOUL.read_text()
    if dest.exists():
        if not update_soul:
            return "exists"
        if not apply:
            return "would-update-soul"
        (dest / "SOUL.md").write_text(soul)
        return "soul-updated"
    source = profiles / SOURCE
    cfg = yaml.safe_load((source / "config.yaml").read_text()) or {}
    cfg.setdefault("agent", {})["reasoning_effort"] = "medium"
    cfg.setdefault("platform_toolsets", {})["api_server"] = []
    cfg["memory"] = {"memory_enabled": False, "user_profile_enabled": False}
    # Suppress X Search here, not only through the source: a source that drops it must not re-enable it.
    agent = cfg["agent"]
    disabled = agent.get("disabled_toolsets") or []
    if "x_search" not in disabled:
        disabled.append("x_search")
    agent["disabled_toolsets"] = disabled
    env = [line for line in (source / ".env").read_text().splitlines() if line.partition("=")[0] == "API_SERVER_KEY"]
    if not env:
        raise ValueError(f"{SOURCE} has no API_SERVER_KEY to copy")
    if not apply:
        return "would-create"
    staging = Path(tempfile.mkdtemp(prefix=".art-director-", dir=profiles))
    try:
        (staging / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
        (staging / "SOUL.md").write_text(soul)
        fd = os.open(staging / ".env", os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write("\n".join(env) + "\n")
        staging.rename(dest)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return "created"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-root", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--update-soul", action="store_true")
    args = parser.parse_args()
    print(provision(args.hermes_root, apply=args.apply, update_soul=args.update_soul))
