#!/usr/bin/env python3
"""Create a tool-less Hermes writer profile for Proposer (WS8) from an existing no-tools profile.

The defaults make the proposal-writer profile: gpt-6-astra on openai-codex, reasoning max, max_turns 4, no API-server
or CLI tools, no MCP servers, memory off, X Search disabled, no fallback model, SOUL.md from the repo
(hermes/souls/proposal-writer.md) and a 0600 .env holding only API_SERVER_KEY copied from the source
profile. Another writer (an Ollama or Kimi model) is the same command with --name/--model/--provider/--base-url.
An existing profile is never overwritten; --update-soul rewrites only its SOUL.md. Without --apply nothing is written.
Restart the gateway afterwards: systemctl --user restart hermes-gateway.service
"""

import argparse
import os
import shutil
import tempfile
from pathlib import Path

import yaml

DEFAULT_NAME = "proposal-writer"
DEFAULT_SOURCE = "art-director"
DEFAULT_MODEL = "gpt-6-astra"
DEFAULT_PROVIDER = "openai-codex"
DEFAULT_BASE_URL = "https://chatgpt.com/backend-api/codex"
DEFAULT_REASONING = "max"
REASONING_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
FALLBACK_KEYS = ("fallback_model", "fallback_models", "fallback_provider", "fallback_providers")
# The souls live in hermes/souls/ at the repo root (/app/hermes in the image).
HERMES = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists()) / "hermes"
SOUL = HERMES / "souls" / "proposal-writer.md"


def provision(
    root: Path,
    *,
    apply: bool = False,
    update_soul: bool = False,
    name: str = DEFAULT_NAME,
    source: str = DEFAULT_SOURCE,
    model: str = DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
    base_url: str = DEFAULT_BASE_URL,
    reasoning: str = DEFAULT_REASONING,
    soul_path: Path = SOUL,
) -> str:
    if reasoning not in REASONING_LEVELS:
        raise ValueError(f"reasoning must be one of {', '.join(REASONING_LEVELS)}, not {reasoning!r}")
    profiles = root / "profiles"
    dest = profiles / name
    soul = soul_path.read_text()
    if dest.exists():
        if not update_soul:
            return "exists"
        if not apply:
            return "would-update-soul"
        (dest / "SOUL.md").write_text(soul)
        return "soul-updated"
    source_dir = profiles / source
    cfg = yaml.safe_load((source_dir / "config.yaml").read_text()) or {}
    cfg["model"] = {**(cfg.get("model") or {}), "default": model, "provider": provider, "base_url": base_url}
    agent = cfg.setdefault("agent", {})
    agent["reasoning_effort"] = reasoning
    agent["max_turns"] = 4
    disabled = list(agent.get("disabled_toolsets") or [])
    if "x_search" not in disabled:
        disabled.append("x_search")
    agent["disabled_toolsets"] = disabled
    cfg["platform_toolsets"] = {**(cfg.get("platform_toolsets") or {}), "cli": [], "api_server": []}
    # No MCP server, whatever the source carries: the gateway's /toolsets never lists one, so Proposer's preflight
    # could not see it.
    cfg.pop("mcp_servers", None)
    cfg["memory"] = {"memory_enabled": False, "user_profile_enabled": False}
    # No fallback: an upstream outage fails loudly instead of switching models silently.
    for key in FALLBACK_KEYS:
        cfg.pop(key, None)
        cfg["model"].pop(key, None)
        agent.pop(key, None)
    env = [line for line in (source_dir / ".env").read_text().splitlines() if line.partition("=")[0] == "API_SERVER_KEY"]
    if not env:
        raise ValueError(f"{source} has no API_SERVER_KEY to copy")
    if not apply:
        return "would-create"
    staging = Path(tempfile.mkdtemp(prefix=f".{name}-", dir=profiles))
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
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hermes-root", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--name", default=DEFAULT_NAME)
    parser.add_argument("--source", default=DEFAULT_SOURCE)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--provider", default=DEFAULT_PROVIDER)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--reasoning", default=DEFAULT_REASONING, choices=REASONING_LEVELS)
    parser.add_argument("--soul", type=Path, default=SOUL)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--update-soul", action="store_true")
    args = parser.parse_args()
    print(provision(args.hermes_root, apply=args.apply, update_soul=args.update_soul, name=args.name, source=args.source,
                    model=args.model, provider=args.provider, base_url=args.base_url, reasoning=args.reasoning, soul_path=args.soul))
