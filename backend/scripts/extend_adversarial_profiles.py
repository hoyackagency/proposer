#!/usr/bin/env python3
"""Add the seven CTO/Grok profiles to an existing isolated nine-profile deployment.

Uses the existing reviewer personas and scoped gateway key. OAuth stays in Hermes'
root credential store. Existing profiles only receive an explicit X Search suppression,
with a config backup, because OAuth otherwise auto-enables that tool. Run --apply to write.
"""

import argparse
import os
import shutil
import tempfile
from pathlib import Path

import yaml

CTO_LENS = (
    "Client CTO: technical architecture, integration contracts, data migration, "
    "security controls, reliability, scalability, technical dependencies and "
    "testable acceptance criteria. Verify evidence for performance claims; "
    "never invent certifications or compliance guarantees."
)


def extend(root, apply=False):
    profiles = root / "profiles"
    ceo = profiles / "adversary-ceo-sol"
    lines = (ceo / "SOUL.md").read_text().splitlines()
    lines[2] = CTO_LENS
    cto_soul = "\n".join(lines) + "\n"
    created = []
    for family in ("sol", "astra", "deepseek", "grok"):
        for role in ("ceo", "cfo", "coo", "cto") if family == "grok" else ("cto",):
            name = f"adversary-{role}-{family}"
            dest = profiles / name
            if dest.exists():
                continue
            source = profiles / f"adversary-ceo-{family if family != 'grok' else 'sol'}"
            cfg = yaml.safe_load((source / "config.yaml").read_text())
            cfg.setdefault("agent", {}).setdefault("disabled_toolsets", []).append(
                "x_search"
            )
            if family == "grok":
                cfg["model"] = {
                    "default": "grok-4.6",
                    "provider": "xai-oauth",
                    "base_url": "https://api.x.ai/v1",
                }
            soul = (
                cto_soul
                if role == "cto"
                else (profiles / f"adversary-{role}-sol" / "SOUL.md").read_text()
            )
            allowed = {"API_SERVER_KEY"}
            if family == "deepseek":
                allowed.add("OLLAMA_API_KEY")
            env = [
                line
                for line in (source / ".env").read_text().splitlines()
                if line.partition("=")[0] in allowed
            ]
            if not any(line.startswith("API_SERVER_KEY=") for line in env):
                raise ValueError(f"Missing scoped gateway key for {name}")
            if apply:
                staging = Path(
                    tempfile.mkdtemp(prefix=".review-profile-", dir=profiles)
                )
                try:
                    (staging / "config.yaml").write_text(
                        yaml.safe_dump(cfg, sort_keys=False)
                    )
                    (staging / "SOUL.md").write_text(soul)
                    fd = os.open(
                        staging / ".env", os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600
                    )
                    with os.fdopen(fd, "w") as f:
                        f.write("\n".join(env) + "\n")
                    staging.rename(dest)
                finally:
                    if staging.exists():
                        shutil.rmtree(staging)
            created.append(name)
    if apply:
        for family in ("sol", "astra", "deepseek", "grok"):
            for role in ("ceo", "cfo", "coo", "cto"):
                path = profiles / f"adversary-{role}-{family}" / "config.yaml"
                cfg = yaml.safe_load(path.read_text())
                disabled = cfg.setdefault("agent", {}).setdefault(
                    "disabled_toolsets", []
                )
                if "x_search" not in disabled:
                    backup = path.with_name("config.yaml.before-cto")
                    if not backup.exists():
                        shutil.copy2(path, backup)
                    disabled.append("x_search")
                    path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return created


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-root", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    names = extend(args.hermes_root, args.apply)
    print(("Created: " if args.apply else "Would create: ") + ", ".join(names))
