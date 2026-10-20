#!/usr/bin/env python3
"""Build or check a Hermes root from Proposer's declared profile set (hermes/profiles.yaml).

    python hermes/bootstrap.py [--check|--apply] [--hermes-root PATH] [--api-key-file PATH] [--secrets-file PATH]
                               [--only NAME ...]

--check (the default) writes nothing and prints, per profile, what --apply would do and a diff of config.yaml,
SOUL.md and the .env key names. --apply creates missing profiles (built in a staging dir, renamed into place) and
updates drifted ones (config.yaml and SOUL.md are backed up as <file>.bak-<UTC timestamp> first).

Each profile's .env (mode 0600) holds API_SERVER_KEY from --api-key-file plus the profile's declared extra keys,
each taken from the profile's existing .env, else from --secrets-file. A missing key blocks its profile; nothing is
invented. Values are never printed: diffs show env lines as KEY=<set>.

Exit codes: 0 nothing to do or the apply succeeded; 1 changes pending (--check); 2 blocked (missing keys, a
placeholder soul, a missing soul file, an unknown --only name or no Hermes root). A blocked run applies nothing.
"""

import argparse
import dataclasses
import difflib
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

if __package__ in (None, ""):  # run as a script: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes import harness  # noqa: E402

API_KEY = "API_SERVER_KEY"
PLACEHOLDER = "PLACEHOLDER"


@dataclasses.dataclass
class Change:
    """What the bootstrap would do to one profile. The rendered files ride along for apply; env values never print."""

    profile: str
    kind: str  # create | update | ok | blocked
    diff: str = ""
    missing_keys: list[str] = dataclasses.field(default_factory=list)
    reasons: list[str] = dataclasses.field(default_factory=list)
    config: dict = dataclasses.field(default_factory=dict, repr=False)
    soul: str = dataclasses.field(default="", repr=False)
    env: dict = dataclasses.field(default_factory=dict, repr=False, compare=False)


def _read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of an env file ({} when absent). Values are kept as written and only ever written back."""
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        values[key.strip()] = value
    return values


def _masked(keys) -> list[str]:
    return [f"{key}=<set>\n" for key in sorted(keys)]


def _lines(text: str) -> list[str]:
    return text.splitlines(keepends=True) if text else []


def _diff(name: str, before: list[str], after: list[str]) -> str:
    return "".join(difflib.unified_diff(before, after, f"a/{name}", f"b/{name}"))


def _plan_one(root: Path, spec: harness.ProfileSpec, api_key: str | None, secrets: dict[str, str]) -> Change:
    if not spec.soul.is_file():
        raise FileNotFoundError(f"soul for {spec.name} is missing: {spec.soul}")
    soul = harness.soul_text(spec)
    dest = root / "profiles" / spec.name
    config_path = dest / "config.yaml"
    existing_config = (yaml.safe_load(config_path.read_text()) or {}) if config_path.is_file() else None
    existing_soul = (dest / "SOUL.md").read_text() if (dest / "SOUL.md").is_file() else ""
    existing_env = _read_env(dest / ".env")
    config = harness.render_config(spec, existing_config)

    env: dict[str, str] = {}
    missing: list[str] = []
    if api_key:
        env[API_KEY] = api_key
    else:
        missing.append(API_KEY)
    for key in spec.extra_env:
        value = existing_env.get(key) or secrets.get(key)
        if value:
            env[key] = value
        else:
            missing.append(key)

    reasons = []
    if missing:
        reasons.append(f"missing keys: {', '.join(missing)}")
    if soul.lstrip().startswith(PLACEHOLDER):
        reasons.append(f"soul for {spec.name} is a placeholder")

    # Parsed YAML is compared, so key order and formatting are not drift; the diff dumps both sides sorted.
    config_drift = existing_config != config
    soul_drift = existing_soul != soul
    env_drift = set(existing_env) != set(env)
    diff = ""
    if config_drift:
        before = _lines(yaml.safe_dump(existing_config, sort_keys=True)) if existing_config is not None else []
        diff += _diff("config.yaml", before, _lines(yaml.safe_dump(config, sort_keys=True)))
    if soul_drift:
        diff += _diff("SOUL.md", _lines(existing_soul), _lines(soul))
    if env_drift:
        diff += _diff(".env", _masked(existing_env), _masked(env))

    if reasons:
        kind = "blocked"
    elif not dest.exists():
        kind = "create"
    elif config_drift or soul_drift or env_drift:
        kind = "update"
    else:
        kind = "ok"
    return Change(spec.name, kind, diff, missing, reasons, config, soul, env)


def plan_profiles(root: Path, spec: harness.HarnessSpec, api_key_file: Path, secrets_file: Path) -> list[Change]:
    """One Change per declared profile. Reads the profiles' existing files; writes nothing."""
    api_key = _read_env(Path(api_key_file)).get(API_KEY)
    secrets = _read_env(Path(secrets_file))
    return [_plan_one(Path(root), profile, api_key, secrets) for profile in spec.profiles.values()]


def _write_env(path: Path, values: dict[str, str]) -> None:
    """Write a 0600 .env atomically: the temp file is created 0600, so the values are never world-readable."""
    fd, tmp = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write("".join(f"{key}={value}\n" for key, value in values.items()))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _write_text(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644  # mkstemp's 0600 would tighten a config.yaml
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _write_profile(dest: Path, change: Change) -> None:
    _write_text(dest / "config.yaml", yaml.safe_dump(change.config, sort_keys=False))
    _write_text(dest / "SOUL.md", change.soul)
    _write_env(dest / ".env", change.env)


def apply_profiles(changes: list[Change], root: Path) -> None:
    """Create and update profiles. Refuses (writing nothing) if any change is blocked."""
    blocked = [change.profile for change in changes if change.kind == "blocked"]
    if blocked:
        raise ValueError(f"blocked profiles: {', '.join(blocked)}")
    profiles = Path(root) / "profiles"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for change in changes:
        dest = profiles / change.profile
        if change.kind == "create":
            profiles.mkdir(parents=True, exist_ok=True)
            # Built aside and renamed in one step: a failure leaves no half-made profile for the gateway to load.
            staging = Path(tempfile.mkdtemp(prefix=f".{change.profile}-", dir=profiles))
            try:
                _write_profile(staging, change)
                staging.rename(dest)
            finally:
                if staging.exists():
                    shutil.rmtree(staging)
        elif change.kind == "update":
            for name in ("config.yaml", "SOUL.md"):  # .env is not backed up: no extra copies of secrets
                if (dest / name).is_file():
                    shutil.copy2(dest / name, dest / f"{name}.bak-{stamp}")
            _write_profile(dest, change)


def _report(changes: list[Change], show_diff: bool) -> None:
    for change in changes:
        print(f"{change.kind:<8} {change.profile}" + (f"  ({'; '.join(change.reasons)})" if change.reasons else ""))
        if show_diff and change.diff:
            print("".join(f"    {line}" for line in change.diff.splitlines(keepends=True)), end="")


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="report what --apply would do (the default)")
    mode.add_argument("--apply", action="store_true", help="create and update the profiles")
    parser.add_argument("--hermes-root", type=Path, default=Path.home() / ".hermes")
    parser.add_argument("--api-key-file", type=Path, help="default <hermes-root>/secrets/proposer-ceo-api.env")
    parser.add_argument("--secrets-file", type=Path, help="default <hermes-root>/secrets/hermes-profiles.env")
    parser.add_argument("--only", nargs="+", action="extend", metavar="NAME", help="limit the run to these profiles")
    parser.add_argument("--spec", type=Path, default=harness.DEFAULT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.api_key_file = args.api_key_file or args.hermes_root / "secrets" / "proposer-ceo-api.env"
    args.secrets_file = args.secrets_file or args.hermes_root / "secrets" / "hermes-profiles.env"
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    if not args.hermes_root.is_dir():
        print(f"blocked  no Hermes root at {args.hermes_root}")
        return 2
    spec = harness.load(args.spec)
    if args.only:
        unknown = sorted(set(args.only) - set(spec.profiles))
        if unknown:
            print(f"blocked  --only names undeclared profiles: {', '.join(unknown)}")
            return 2
        spec = dataclasses.replace(spec, profiles={n: p for n, p in spec.profiles.items() if n in args.only})

    # Each step plans its changes, then applies them. Later steps (root config, the cap patch, systemd, the
    # manifest) append here.
    steps = [
        ("profiles", lambda: plan_profiles(args.hermes_root, spec, args.api_key_file, args.secrets_file),
         lambda changes: apply_profiles(changes, args.hermes_root)),
    ]
    planned = []
    for name, plan, apply in steps:
        try:
            changes = plan()
        except FileNotFoundError as error:
            print(f"blocked  {error}")
            return 2
        planned.append((name, changes, apply))

    every = [change for _, changes, _ in planned for change in changes]
    blocked = any(change.kind == "blocked" for change in every)
    pending = any(change.kind in ("create", "update") for change in every)
    _report(every, show_diff=not args.apply or blocked)
    if blocked:
        print("blocked: nothing applied")
        return 2
    if not args.apply:
        return 1 if pending else 0
    for _, changes, apply in planned:
        apply(changes)
    print("applied" if pending else "nothing to do")
    return 0


if __name__ == "__main__":
    sys.exit(main())
