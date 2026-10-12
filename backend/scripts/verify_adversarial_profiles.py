#!/usr/bin/env python3
"""Generate a nonsecret host attestation; does not alter Hermes profiles or credentials.

Run with Hermes' Python (PyYAML required), then mount only the output file read-only
as HERMES_REVIEW_MANIFEST_FILE. Gateway runtime model identity is verified separately.
"""

import argparse
import hashlib
import json
from pathlib import Path
import time
import yaml


def verify(root, context_tokens):
    root_config = yaml.safe_load((root / "config.yaml").read_text()) or {}
    profiles = {}
    for family, model in [
        ("sol", "gpt-5.6-sol"),
        ("astra", "gpt-6-astra"),
        ("deepseek", "deepseek-v4.1-flash"),
        ("grok", "grok-4.6"),
    ]:
        for role in ["ceo", "cfo", "coo", "cto"]:
            name = f"adversary-{role}-{family}"
            directory = root / "profiles" / name
            config_bytes = (directory / "config.yaml").read_bytes()
            persona = (directory / "SOUL.md").read_bytes()
            cfg = yaml.safe_load(config_bytes) or {}
            actual = cfg.get("model", {}).get("default")
            tools = cfg.get("platform_toolsets", {}).get("api_server")
            memory = cfg.get("memory", {})
            fallback = any(
                cfg.get(k, root_config.get(k))
                for k in [
                    "fallback_model",
                    "fallback_models",
                    "fallback_provider",
                    "fallback_providers",
                ]
            )
            if (
                actual != model
                or tools != []
                or "x_search" not in cfg.get("agent", {}).get("disabled_toolsets", [])
                or memory.get("memory_enabled") is not False
                or memory.get("user_profile_enabled") is not False
                or fallback
            ):
                raise ValueError(
                    f"{name}: model, tool, memory or fallback isolation is not accepted"
                )
            profiles[name] = {
                "model": actual,
                "context_tokens": context_tokens,
                "tools_enabled": False,
                "memory_enabled": False,
                "fallback_enabled": False,
                "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
                "persona_sha256": hashlib.sha256(persona).hexdigest(),
                "reasoning_effort": cfg.get("agent", {}).get("reasoning_effort"),
                "max_turns": cfg.get("agent", {}).get("max_turns"),
            }
    return {"schema_version": "1.0", "verified_at": time.time(), "profiles": profiles}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-root", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--context-tokens",
        type=int,
        required=True,
        help="Smallest independently verified context window among the four deployed models",
    )
    args = parser.parse_args()
    if args.context_tokens < 4096:
        parser.error("Verify a context window of at least 4096 tokens")
    manifest = verify(args.hermes_root, args.context_tokens)
    args.output.write_text(json.dumps(manifest, indent=2) + "\n")
    print(
        f"Validated {len(manifest['profiles'])} profiles; nonsecret manifest saved to {args.output}. HTTP route acceptance remains required."
    )
