#!/usr/bin/env python3
"""Generate a nonsecret host attestation; does not alter Hermes profiles or credentials.

Run with Hermes' Python (PyYAML required), then mount only the output file read-only
as HERMES_REVIEW_MANIFEST_FILE. Gateway runtime model identity is verified separately.
The manifest's `gateway` section records the running gateway's per-message text cap
(MAX_NORMALIZED_TEXT_LENGTH in its api_server.py), which Proposer refuses to exceed.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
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
    return {"schema_version": "1.1", "verified_at": time.time(), "profiles": profiles}


# The source root the gateway's launcher puts first on sys.path; the service's command line reads
# `python3 -I -c "... sys.path.insert(0, '<root>') ..." gateway run`. The environments under installs/ only supply
# the venv (the .so files /proc/<pid>/maps names), not the source, so the maps would attest the wrong file.
_LAUNCHER_ROOT = re.compile(r"""sys\.path\.insert\(0,\s*['"]([^'"]+)['"]\)""")
_CAP_LINE = re.compile(r"^MAX_NORMALIZED_TEXT_LENGTH\s*=\s*([0-9_]+)", re.MULTILINE)


def _gateway_main_pid() -> int | None:
    """The hermes-gateway user service's main process, or None when it is not running."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", "hermes-gateway.service", "-p", "MainPID", "--value"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout.strip()
        return int(out) or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _process_cmdline(pid: int) -> str:
    """The process's command line with its NUL separators replaced by spaces, or "" when it cannot be read."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return " ".join(part for part in raw.decode("utf-8", "replace").split("\0") if part)


def gateway_source(hermes_root: Path, explicit: Path | None = None, main_pid: int | None = None) -> Path | None:
    """The api_server.py the running gateway loads. An explicit path wins (None when it is not a file, so a wrong
    override is not papered over). Otherwise the source root the gateway process's launcher put first on sys.path,
    then hermes_root/hermes-agent (the git checkout the launcher normally names): the first of those roots holding
    gateway/platforms/api_server.py, else None."""
    if explicit is not None:
        return explicit if explicit.is_file() else None
    roots = []
    pid = main_pid if main_pid is not None else _gateway_main_pid()
    if pid:
        match = _LAUNCHER_ROOT.search(_process_cmdline(pid))
        if match:
            roots.append(Path(match.group(1)))
    roots.append(hermes_root / "hermes-agent")
    for root in roots:
        candidate = root / "gateway" / "platforms" / "api_server.py"
        if candidate.is_file():
            return candidate
    return None


def api_server_text_cap(path: Path) -> int | None:
    """MAX_NORMALIZED_TEXT_LENGTH as written in the file, or None when absent or unreadable."""
    try:
        match = _CAP_LINE.search(path.read_text())
    except OSError:
        return None
    return int(match.group(1).replace("_", "")) if match else None


def attest_gateway(hermes_root: Path, explicit: Path | None = None) -> dict:
    """Nonsecret facts about the running gateway that Proposer must respect: the per-message text cap."""
    source = gateway_source(hermes_root, explicit)
    return {
        "api_server_max_normalized_text_length": api_server_text_cap(source) if source else None,
        "api_server_source": str(source) if source else None,
    }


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
    parser.add_argument(
        "--gateway-source",
        type=Path,
        default=None,
        help="api_server.py of the running gateway; found through the service's process by default",
    )
    args = parser.parse_args()
    if args.context_tokens < 4096:
        parser.error("Verify a context window of at least 4096 tokens")
    manifest = verify(args.hermes_root, args.context_tokens)
    manifest["gateway"] = attest_gateway(args.hermes_root, args.gateway_source)
    args.output.write_text(json.dumps(manifest, indent=2) + "\n")
    print(
        f"Validated {len(manifest['profiles'])} profiles; nonsecret manifest saved to {args.output}. HTTP route acceptance remains required."
        f" Gateway message cap: {manifest['gateway']['api_server_max_normalized_text_length']}."
    )
