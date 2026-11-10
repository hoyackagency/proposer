#!/usr/bin/env python3
"""Build or check a Hermes root from Proposer's declared harness (hermes/profiles.yaml).

    python hermes/bootstrap.py [--check|--apply] [--hermes-root PATH] [--api-key-file PATH] [--secrets-file PATH]
                               [--only NAME ...] [--no-systemd] [--no-gateway-check] [--gateway-url URL]
                               [--gateway-source PATH] [--manifest PATH] [--repo PATH]

Steps, each planned first and applied only when nothing is blocked:
  1. Profiles. --check (the default) writes nothing and prints, per profile, what --apply would do and a diff of
     config.yaml, SOUL.md and the .env key names. --apply creates missing profiles (built in a staging dir, renamed
     into place) and updates drifted ones. An update rewrites only the files that drifted, one after another (each
     replaced atomically, the set not); config.yaml and SOUL.md are first backed up as <file>.bak-<UTC timestamp>,
     so an interrupted update can be recovered by hand.
  2. Root config: the declared keys (gateway.multiplex_profiles) merged into <root>/config.yaml, other keys kept.
     The gateway enables its API server from API_SERVER_KEY in the root .env; a missing name blocks (only names are
     read from that file). With --no-systemd (a container) the profiles' key is also written into the root .env, the
     only place a multiplexing gateway reads its own key from, and it may come from the process environment.
  3. The message-cap patch: MAX_NORMALIZED_TEXT_LENGTH in the api_server.py the gateway imports, 65_536 -> 1 MiB.
     Idempotent; a changed upstream line blocks. --gateway-source names that file when it is not found under the
     root (a container image's install tree).
  4. systemd user units (hermes/systemd/): the gateway, the manifest service and timer, the rotation watcher and
     the Codex failover timer. Skipped with
     --no-systemd. The gateway restarts only when a profile, the root config, the patch or a unit changed; with
     --no-systemd (a container, whose gateway starts after the bootstrap) nothing is restarted.
  5. The manifest: verify_adversarial_profiles.py attests every declared profile (after the restart).
  6. The gateway check: GET /p/<profile>/v1/models for each profile, when nothing is pending. Then, for each profile
     that declares stale_timeout_seconds, the budget the running gateway resolves must be the declared one: Hermes's own
     resolver is run by the gateway process's interpreter and venv with HERMES_HOME at the profile (a failure to run it
     blocks; it is never read as "no budget"). That needs the gateway's pid from systemd, so --no-systemd skips it, and
     so does a blocked gateway check (one note; the gateway lines already exit 2).
     Hermes's config loader keeps its own last-known-good copy of each profile's config.yaml when it loads it (as it
     does for the gateway), so this step is not quite write-free even under --check.

Each profile's .env (mode 0600) holds API_SERVER_KEY from --api-key-file (else, with --no-systemd, from the process
environment: a container's secret) plus the profile's declared extra keys, each taken from --secrets-file, else from
the profile's existing .env (so a key rotated in the secrets file reaches every profile). A missing key blocks its profile; nothing is invented. A changed value or a mode
other than 0600 is drift too. Values are never printed: diffs show env lines as KEY=<set> or KEY=<changed>, and
secret-looking values in config.yaml (api keys, tokens, headers, env maps) as <set>. auth.json is only checked
for existence.

Exit codes: 0 nothing to do or the apply succeeded; 1 changes pending (--check); 2 blocked (missing keys, a
placeholder soul, a missing soul file, an unreadable key file, a config.yaml that does not parse, an unknown --only
name, no Hermes root, a changed cap line, an incomplete manifest, a gateway that does not serve a profile or does not
resolve a declared stale budget).
A run blocked while planning (steps 1-4) applies nothing. The manifest and gateway steps run after the apply, so a
failure there exits 2 with the applied changes kept: with --only, the manifest still attests every declared profile,
and one outside --only that cannot be attested fails it. Fix that profile and re-run.
"""

import argparse
import dataclasses
import difflib
import hashlib
import importlib.util
import json
import os
import re
import stat
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import yaml

if __package__ in (None, ""):  # run as a script: make the repo root importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes import harness  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SYSTEMD = Path(__file__).resolve().parent / "systemd"
# The repo layout (and the Hermes image's /opt/proposer) keeps it under backend/scripts; the backend image flattens
# backend/ into /app, so there it is /app/scripts beside /app/hermes.
VERIFY_SCRIPT = next((path for path in (REPO / "backend" / "scripts" / "verify_adversarial_profiles.py",
                                        REPO / "scripts" / "verify_adversarial_profiles.py") if path.is_file()),
                     REPO / "backend" / "scripts" / "verify_adversarial_profiles.py")

API_KEY = "API_SERVER_KEY"
PLACEHOLDER = "PLACEHOLDER"
ENV_MODE = 0o600
MASK = "<set>"
# A string under a key containing one of these prints as <set>. So does every value under a headers or env map,
# and every argument of a command (an MCP server's args can carry a --token value).
SECRET_MARKERS = ("key", "token", "secret", "password", "authorization", "cookie")
SECRET_MAPS = ("headers", "env", "args")
NON_SECRET_KEYS = frozenset({"model", "key_env", "keybindings"})


class Blocked(Exception):
    """The run cannot plan safely (an unreadable key or secrets file); main reports it and exits 2."""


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
    # Which files differ from the declaration (all True for a create). An update rewrites only these.
    config_drift: bool = True
    soul_drift: bool = True
    env_drift: bool = True
    # Root-level steps (root config, the cap patch, the units): each file to write, path -> text.
    files: dict = dataclasses.field(default_factory=dict, repr=False)
    # Where those files' backups go (None: beside each file).
    backup_dir: Path | None = None


def _read_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of an env file ({} when absent). Values are kept as written and only ever written back."""
    if not path.is_file():
        return {}
    try:
        text = path.read_text()
    except OSError as error:
        raise Blocked(f"cannot read {path}: {error.strerror}") from None
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        values[key.strip()] = value
    return values


def _load_yaml(path: Path) -> dict:
    """A parsed config.yaml. A file that does not parse blocks the run; the parser's message is not shown, since it
    quotes source lines that may hold a secret."""
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError:
        raise Blocked(f"cannot parse {path}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise Blocked(f"cannot parse {path}: not a mapping")
    return data


def _env_names(path: Path) -> set[str]:
    """The KEY names an env file sets (empty when absent). Values are read past, never kept."""
    if not path.is_file():
        return set()
    try:
        text = path.read_text()
    except OSError as error:
        raise Blocked(f"cannot read {path}: {error.strerror}") from None
    names = set()
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            names.add(line.removeprefix("export ").split("=", 1)[0].strip())
    return names


def _env_lines(env: dict[str, str], changed=frozenset()) -> list[str]:
    return [f"{key}={'<changed>' if key in changed else MASK}\n" for key in sorted(env)]


def _secret_key(key) -> bool:
    name = str(key).lower()
    return name not in NON_SECRET_KEYS and any(marker in name for marker in SECRET_MARKERS)


def _mask_secrets(value, mask_all: bool = False):
    """A copy of a parsed config safe to print: secret-looking strings and everything under headers/env become <set>."""
    if isinstance(value, list):
        return [_mask_secrets(item, mask_all) if isinstance(item, (dict, list)) else (MASK if mask_all else item)
                for item in value]
    if not isinstance(value, dict):
        return value
    masked = {}
    for key, item in value.items():
        under_map = mask_all or str(key).lower() in SECRET_MAPS
        if isinstance(item, (dict, list)):
            masked[key] = _mask_secrets(item, under_map or _secret_key(key))
        elif item is not None and (under_map or (_secret_key(key) and isinstance(item, str))):
            masked[key] = MASK
        else:
            masked[key] = item
    return masked


def _config_lines(config: dict | None) -> list[str]:
    return _lines(yaml.safe_dump(_mask_secrets(config), sort_keys=True)) if config is not None else []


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
    existing_config = _load_yaml(config_path) if config_path.is_file() else None
    existing_soul = (dest / "SOUL.md").read_text() if (dest / "SOUL.md").is_file() else ""
    existing_env = _read_env(dest / ".env")
    env_mode = stat.S_IMODE((dest / ".env").stat().st_mode) if (dest / ".env").is_file() else ENV_MODE
    config = harness.render_config(spec, existing_config)

    env: dict[str, str] = {}
    missing: list[str] = []
    if api_key:
        env[API_KEY] = api_key
    else:
        missing.append(API_KEY)
    for key in spec.extra_env:
        # The secrets file wins, so a key rotated there reaches existing profiles (shown as KEY=<changed>); the
        # profile's own .env only fills in a key the secrets file does not set.
        value = secrets.get(key) or existing_env.get(key)
        if value:
            env[key] = value
        else:
            missing.append(key)

    reasons = []
    if missing:
        reasons.append(f"missing keys: {', '.join(missing)}")
    if soul.lstrip().startswith(PLACEHOLDER):
        reasons.append(f"soul for {spec.name} is a placeholder")

    # Parsed YAML is compared, so key order and formatting are not drift; the diff dumps both sides sorted, with
    # secret-looking values masked (render_config drops mcp_servers and fallbacks, which may carry headers/keys).
    config_drift = existing_config != config
    soul_drift = existing_soul != soul
    changed = frozenset(key for key in set(existing_env) & set(env) if existing_env[key] != env[key])
    env_drift = set(existing_env) != set(env) or bool(changed) or env_mode != ENV_MODE
    diff = ""
    if config_drift:
        config_diff = _diff("config.yaml", _config_lines(existing_config), _config_lines(config))
        diff += config_diff or "--- config.yaml: masked values differ\n"
    if soul_drift:
        diff += _diff("SOUL.md", _lines(existing_soul), _lines(soul))
    if env_drift:
        diff += _diff(".env", _env_lines(existing_env), _env_lines(env, changed))
        if env_mode != ENV_MODE:
            diff += f".env mode {env_mode:04o} -> {ENV_MODE:04o}\n"

    if reasons:
        kind = "blocked"
    elif not dest.exists():
        kind = "create"
    elif config_drift or soul_drift or env_drift:
        kind = "update"
    else:
        kind = "ok"
    return Change(spec.name, kind, diff, missing, reasons, config, soul, env, config_drift, soul_drift, env_drift)


def api_server_key(api_key_file: Path, environ=None) -> str | None:
    """API_SERVER_KEY from the key file, else (a container, which passes its process environment) from `environ`."""
    return _read_env(Path(api_key_file)).get(API_KEY) or (environ or {}).get(API_KEY) or None


def plan_profiles(root: Path, spec: harness.HarnessSpec, api_key_file: Path, secrets_file: Path,
                  environ=None) -> list[Change]:
    """One Change per declared profile. Reads the profiles' existing files; writes nothing. `environ` (containers
    only) supplies API_SERVER_KEY when the key file does not."""
    api_key = api_server_key(api_key_file, environ)
    secrets = _read_env(Path(secrets_file))
    return [_plan_one(Path(root), profile, api_key, secrets) for profile in spec.profiles.values()]


def _write_private(path: Path, text: str) -> None:
    """Write a 0600 file atomically: the temp file is created 0600, so the values are never world-readable."""
    fd, tmp = tempfile.mkstemp(prefix=".env-", dir=path.parent)
    try:
        os.fchmod(fd, ENV_MODE)
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _write_env(path: Path, values: dict[str, str]) -> None:
    _write_private(path, "".join(f"{key}={value}\n" for key, value in values.items()))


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
    if change.config_drift:
        _write_text(dest / "config.yaml", yaml.safe_dump(change.config, sort_keys=False))
    if change.soul_drift:
        _write_text(dest / "SOUL.md", change.soul)
    if change.env_drift:
        _write_env(dest / ".env", change.env)


def _backup(path: Path, stamp: str, directory: Path | None = None) -> Path:
    """Copy `path` to <name>.bak-<stamp> beside it (or in `directory`), adding -1, -2 ... if that name is taken: a
    backup is never overwritten. Returns the backup's path."""
    directory = Path(directory) if directory is not None else path.parent
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{path.name}.bak-{stamp}"
    n = 0
    while target.exists():
        n += 1
        target = directory / f"{path.name}.bak-{stamp}-{n}"
    shutil.copy2(path, target)
    return target


def apply_profiles(changes: list[Change], root: Path) -> None:
    """Create and update profiles. Refuses (writing nothing) if any change is blocked."""
    blocked = [change.profile for change in changes if change.kind == "blocked"]
    if blocked:
        raise ValueError(f"blocked profiles: {', '.join(blocked)}")
    profiles = Path(root) / "profiles"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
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
            # .env is not backed up: no extra copies of secrets.
            for name, drift in (("config.yaml", change.config_drift), ("SOUL.md", change.soul_drift)):
                if drift and (dest / name).is_file():
                    _backup(dest / name, stamp)
            _write_profile(dest, change)


# --- Root-level steps: each plans one Change whose `files` the shared apply writes (backing up what it replaces).


def _write_files(change: Change) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    for path, text in change.files.items():
        path = Path(path)
        if path.is_file():
            print(f"backup   {_backup(path, stamp, change.backup_dir)}")
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_text(path, text)


def apply_files(changes: list[Change]) -> None:
    """Write the files of every create or update. Refuses (writing nothing) if any change is blocked."""
    blocked = [change.profile for change in changes if change.kind == "blocked"]
    if blocked:
        raise ValueError(f"blocked: {', '.join(blocked)}")
    for change in changes:
        if change.kind in ("create", "update"):
            _write_files(change)


def _merge(base: dict, overlay: dict) -> dict:
    merged = dict(base)
    for key, value in overlay.items():
        # A non-mapping where the declaration has a mapping (gateway: on) is replaced: that is drift, an update.
        current = merged.get(key) if isinstance(merged.get(key), dict) else {}
        merged[key] = _merge(current, value) if isinstance(value, dict) else value
    return merged


def ensure_root(root: Path, spec: harness.HarnessSpec, environ=None) -> Change:
    """The root config.yaml with the declared keys merged in (other keys kept), and the root .env check: the gateway
    enables its API server platform from env names (API_SERVER_KEY) in the root .env, so a missing name blocks.
    Only names are read from that file. A container passes its process environment as `environ`: a non-empty name
    there counts too, because plan_root_key writes it into the root .env in the same run."""
    root = Path(root)
    path = root / "config.yaml"
    existing = _load_yaml(path) if path.is_file() else None
    config = _merge(existing or {}, spec.root.config)
    names = _env_names(root / ".env") | {name for name, value in (environ or {}).items() if value}
    missing = [name for name in spec.root.api_server_env if name not in names]
    nor = "" if environ is None else "; nor does the environment"
    reasons = [f"root .env does not set {', '.join(missing)}{nor} (the gateway's API server needs it)"
               ] if missing else []
    drift = existing != config
    diff = (_diff("config.yaml", _config_lines(existing), _config_lines(config)) or
            "--- config.yaml: masked values differ\n") if drift else ""
    kind = "blocked" if missing else "create" if existing is None else "update" if drift else "ok"
    files = {path: yaml.safe_dump(config, sort_keys=False)} if drift else {}
    return Change("root config", kind, diff, missing, reasons, files=files)


def plan_root_key(root: Path, key: str | None) -> Change:
    """A container's API_SERVER_KEY (the one its profiles get) into the root .env. A multiplexing gateway reads its own
    key only from that file (its secret scope never falls back to the process environment), and upstream's image
    writes a random one there on first boot. Every other line is kept as written; the value is never printed."""
    path = Path(root) / ".env"
    if not key:
        return Change("root .env", "ok")
    text = path.read_text() if path.is_file() else ""
    current = _read_env(path).get(API_KEY)
    if current == key:
        return Change("root .env", "ok")
    kept = [line for line in _lines(text) if
            line.strip().removeprefix("export ").split("=", 1)[0].strip() != API_KEY or line.lstrip().startswith("#")]
    if kept and not kept[-1].endswith("\n"):
        kept[-1] += "\n"
    before = _env_lines({API_KEY: current}) if current else []
    diff = _diff(".env", before, _env_lines({API_KEY: key}, frozenset({API_KEY}) if current else frozenset()))
    return Change("root .env", "update" if path.is_file() else "create", diff,
                  files={path: "".join(kept) + f"{API_KEY}={key}\n"})


def apply_root_key(changes: list[Change]) -> None:
    """Write the root .env 0600 and atomically, with no backup: no extra copies of secrets."""
    for change in changes:
        for path, text in change.files.items():
            _write_private(Path(path), text)


UPSTREAM_CAP = 65_536
CAP_CHANGED = "Hermes changed the message-cap line; update hermes/bootstrap.py"
_CAP_ASSIGNMENT = re.compile(r"^MAX_NORMALIZED_TEXT_LENGTH\s*=.*$", re.MULTILINE)
_CAP_VALUE = re.compile(r"^MAX_NORMALIZED_TEXT_LENGTH\s*=\s*([0-9][0-9_]*)\s*(?:#.*)?$")


def patched_cap_line(cap: int = 1_048_576) -> str:
    return f"MAX_NORMALIZED_TEXT_LENGTH = {cap:_}  # Proposer patch (hermes/bootstrap.py): was 65_536 (64 KB)"


def patch_cap(source: Path, cap: int = 1_048_576, backup_dir: Path | None = None) -> Change:
    """Raise the gateway's per-message text cap (upstream 65_536, which truncates prompts silently) to `cap`.

    Idempotent: a file that already assigns `cap` is ok, whatever its comment says. Anything other than exactly one
    whole-line integer assignment of 65_536 or `cap` is blocked: Hermes changed and this patch must be re-checked.
    The backup goes to `backup_dir` (the bootstrap passes <hermes-root>/backups), not into the Hermes source tree."""
    name = "message cap"
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= UPSTREAM_CAP:
        return Change(name, "blocked", reasons=[f"the cap must be an integer above {UPSTREAM_CAP}, not {cap!r}"])
    source = Path(source)
    if not source.is_file():
        return Change(name, "blocked", reasons=[f"no gateway source at {source}"])
    text = source.read_text()
    lines = _CAP_ASSIGNMENT.findall(text)
    match = _CAP_VALUE.match(lines[0]) if len(lines) == 1 else None
    value = int(match.group(1).replace("_", "")) if match else None
    if value == cap:
        return Change(name, "ok")
    if value != UPSTREAM_CAP:
        return Change(name, "blocked", reasons=[f"{CAP_CHANGED} ({source})"])
    patched = _CAP_ASSIGNMENT.sub(lambda _: patched_cap_line(cap), text)
    return Change(name, "update", _diff(source.name, _lines(text), _lines(patched)), files={source: patched},
                  backup_dir=backup_dir)


def run_command(argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Every subprocess the bootstrap starts goes through here (the tests replace it). `env`, when given, is the whole
    environment of the command (None: this process's)."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=300, check=False, env=env)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    result = run_command(["systemctl", "--user", *args])
    if result.returncode != 0:
        raise RuntimeError(f"systemctl --user {' '.join(args)} failed: {(result.stderr or '').strip()}")
    return result


def _verify_module():
    """backend/scripts/verify_adversarial_profiles.py, loaded from its file (it is a host script, not a package)."""
    spec = importlib.util.spec_from_file_location("verify_adversarial_profiles", VERIFY_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _gateway_pid() -> int | None:
    try:
        out = run_command(["systemctl", "--user", "show", "hermes-gateway.service", "-p", "MainPID", "--value"])
        return int(out.stdout.strip()) or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def gateway_source(root: Path, pid: int | None = None) -> Path | None:
    """The api_server.py the gateway imports, found as verify_adversarial_profiles.py finds it: with a running
    gateway (pid), the checkout its launcher puts first on sys.path; else <root>/hermes-agent. None when unsure."""
    return _verify_module().gateway_source(Path(root), None, pid)


UNITS = {
    "hermes-gateway.service": "hermes-gateway.service.in",
    "proposer-review-manifest.service": "proposer-review-manifest.service.in",
    "proposer-review-manifest.timer": "proposer-review-manifest.timer",
    "proposer-model-rotation.service": "proposer-model-rotation.service.in",
    "proposer-model-rotation.path": "proposer-model-rotation.path.in",
    "proposer-codex-failover.service": "proposer-codex-failover.service.in",
    "proposer-codex-failover.timer": "proposer-codex-failover.timer",
}
_UNIT_PATH = re.compile(r'^Environment="PATH=([^"]*)"$', re.MULTILINE)
_UNIT_ENV = re.compile(r'^(Environment="?[A-Za-z_][A-Za-z0-9_]*=)[^\n]*$', re.MULTILINE)


def _mask_unit(text: str) -> str:
    """A unit safe to print: every Environment= value becomes <set> (a unit can carry a key in its environment)."""
    return _UNIT_ENV.sub(lambda found: f"{found.group(1)}{MASK}" + ('"' if found.group(1).startswith('Environment="') else ""),
                         text)


def _unit_path(root: Path, installed: Path) -> str:
    """The gateway's PATH: an installed unit's PATH is the machine's and is kept; a new unit gets Hermes's node and
    tool dirs ahead of this process's PATH."""
    if installed.is_file():
        found = _UNIT_PATH.search(installed.read_text())
        if found:
            return found.group(1)
    dirs = [root / "hermes-agent" / "node_modules" / ".bin", root / "node" / "bin",
            *sorted((root / "tools").glob("*/bin"))]
    entries = [str(d) for d in dirs] + os.environ.get("PATH", "").split(os.pathsep)
    return ":".join(dict.fromkeys(entry for entry in entries if entry))


def render_units(root: Path, unit_dir: Path, python: str, repo: Path = REPO) -> dict[str, str]:
    root = Path(root)
    values = {"@HERMES_ROOT@": str(root), "@PYTHON@": str(python), "@REPO@": str(repo),
              "@PATH@": _unit_path(root, Path(unit_dir) / "hermes-gateway.service")}
    units = {}
    for name, template in UNITS.items():
        text = (SYSTEMD / template).read_text()
        for placeholder, value in values.items():
            text = text.replace(placeholder, value)
        units[name] = text
    return units


def install_units(root: Path, unit_dir: Path, python: str, repo: Path = REPO) -> Change:
    """The gateway, the manifest timer, the model-rotation watcher and the Codex failover timer (planned; apply_units
    writes)."""
    unit_dir = Path(unit_dir)
    files, diff, created = {}, "", 0
    for name, text in render_units(root, unit_dir, python, repo).items():
        path = unit_dir / name
        existing = path.read_text() if path.is_file() else None
        if existing != text:
            files[path] = text
            created += existing is None
            diff += (_diff(name, _lines(_mask_unit(existing or "")), _lines(_mask_unit(text))) or
                     f"--- {name}: masked values differ\n")
    kind = "ok" if not files else "create" if created == len(UNITS) else "update"
    return Change("systemd units", kind, diff, files=files)


def apply_units(changes: list[Change]) -> None:
    apply_files(changes)
    if any(change.kind in ("create", "update") for change in changes):
        _systemctl("daemon-reload")
        _systemctl("enable", "hermes-gateway.service")
        # Enabled, not started: main starts it after writing the manifest, so a first timer run cannot race that write.
        _systemctl("enable", "proposer-review-manifest.timer")
        # Starts the watcher only. It does not restart the gateway until a rotation request arrives.
        _systemctl("enable", "--now", "proposer-model-rotation.path")
        # An active path unit does not re-arm on enable, so an upgraded watcher would keep its old PathModified watch.
        if any(path.name.startswith("proposer-model-rotation.") for change in changes for path in change.files):
            _systemctl("restart", "proposer-model-rotation.path")
        # Reads only (hermes usage, auth list, GET presets); it applies a preset through the API like the screen.
        _systemctl("enable", "--now", "proposer-codex-failover.timer")
        # Like the watcher: an active timer keeps its old schedule after daemon-reload until restarted (NEXT n/a).
        if any(path.name.startswith("proposer-codex-failover.") for change in changes for path in change.files):
            _systemctl("restart", "proposer-codex-failover.timer")


STATE_QUEUE_DIRS = ("requests", "results")
STATE_MODE = 0o700


def ensure_state_dirs(state: Path) -> None:
    """hermes/state, state/requests and state/results: real directories owned by this (the host) user, mode 0700.
    Root in the backend container ignores the mode, so it can still write requests; nobody else on the host can. The
    model-rotation watcher refuses any of them that is a symlink or owned by someone else."""
    for folder in (Path(state), *(Path(state) / name for name in STATE_QUEUE_DIRS)):
        if folder.is_symlink():
            raise OSError(f"{folder} is a symlink; remove it, then run the bootstrap again")
        folder.mkdir(mode=STATE_MODE, exist_ok=True)
        info = folder.lstat()
        if info.st_uid != os.getuid():
            raise OSError(f"{folder} is owned by uid {info.st_uid}; chown it to this user, then run the bootstrap again")
        if info.st_mode & 0o777 != STATE_MODE:
            folder.chmod(STATE_MODE)


def restart_gateway() -> None:
    _systemctl("restart", "hermes-gateway.service")


MANIFEST_MAX_AGE_SECONDS = 24 * 3600  # Proposer's freshness rule (hermes_client.MANIFEST_MAX_AGE_SECONDS)


def default_manifest(root: Path) -> Path:
    """Non-secret, in its own directory: the backend mounts the directory (a file bind mount would keep the inode
    that the verify script's atomic replace leaves behind, and serve a manifest that goes stale)."""
    return Path(root) / "proposer-manifest" / "review-profiles.json"


def _sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def plan_manifest(root: Path, spec: harness.HarnessSpec, output: Path) -> Change:
    """Whether the nonsecret manifest attests every declared profile as it is on disk now."""
    output = Path(output)
    if not output.is_file():
        return Change("manifest", "create", reasons=[f"no manifest at {output}"])
    try:
        manifest = json.loads(output.read_text())
        age = time.time() - float(manifest["verified_at"])
        records = manifest["profiles"]
        if not isinstance(records, dict):
            raise TypeError("profiles is not a mapping")
    except (OSError, ValueError, KeyError, TypeError):
        return Change("manifest", "update", reasons=["unreadable"])
    reasons = ["older than 24 h"] if age > MANIFEST_MAX_AGE_SECONDS else []
    for name in spec.profiles:
        record = records.get(name)
        directory = Path(root) / "profiles" / name
        if not isinstance(record, dict):
            reasons.append(f"{name} not attested")
        elif (record.get("config_sha256") != _sha(directory / "config.yaml")
              or record.get("persona_sha256") != _sha(directory / "SOUL.md")):
            reasons.append(f"{name} changed since attested")
    return Change("manifest", "update" if reasons else "ok", reasons=reasons)


def write_manifest(root: Path, spec_path: Path, python: str, output: Path,
                   gateway_source: Path | None = None) -> subprocess.CompletedProcess:
    """Run verify_adversarial_profiles.py, as the manifest unit does, to attest every declared profile."""
    # 0755: the manifest is non-secret and the backend container (another uid) reads it through a directory mount.
    Path(output).parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    source = ["--gateway-source", str(gateway_source)] if gateway_source is not None else []
    return run_command([str(python), str(VERIFY_SCRIPT), "--hermes-root", str(root), "--output", str(output),
                        "--spec", str(spec_path), *source])


def check_gateway(base: str, key: str | None, profiles, wait: float = 0, timeout: float = 10) -> list[Change]:
    """GET <base>/p/<profile>/v1/models for each profile: ok on 200, else blocked. An unreachable gateway is one
    blocked Change named gateway (retried for up to `wait` seconds, for a gateway that is starting). The key is sent
    as a bearer token and never printed."""
    base = base.rstrip("/")
    if not key:
        return [Change("gateway", "blocked", reasons=[f"no {API_KEY} to call the gateway with"])]
    changes = []
    deadline = time.monotonic() + wait
    for name in profiles:
        request = urllib.request.Request(f"{base}/p/{name}/v1/models", headers={"Authorization": f"Bearer {key}"})
        while True:
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    status = response.status
                break
            except urllib.error.HTTPError as error:
                status = error.code
                break
            except (urllib.error.URLError, OSError) as error:
                if time.monotonic() < deadline:
                    time.sleep(2)
                    continue
                reason = getattr(error, "reason", None) or error
                return [Change("gateway", "blocked", reasons=[f"gateway not reachable at {base}: {reason}"])]
        changes.append(Change(f"gateway /p/{name}", "ok" if status == 200 else "blocked",
                              reasons=[] if status == 200 else [f"HTTP {status} from /p/{name}/v1/models"]))
    return changes


PROC = Path("/proc")
_SITE_PACKAGES = re.compile(r"/\S*site-packages")
# What the gateway's own Python runs (-I: no PYTHON* variables, no working directory on sys.path). The checkout and
# the venv go on sys.path, so Hermes's resolver sees the modules the gateway sees. That resolver swallows every
# exception and answers None, so a venv that cannot load Hermes's config would read as "no budget": importing
# hermes_cli.config first turns that into a traceback and a non-zero exit. The values arrive as arguments, never
# spliced into the code.
_RESOLVE_STALE_BUDGET = (
    "import sys; hermes_agent, site_packages, provider, model = sys.argv[1:5]; "
    "sys.path[:0] = [hermes_agent, site_packages]; import hermes_cli.config; "
    "from hermes_cli.timeouts import get_provider_stale_timeout; "
    "print(repr(get_provider_stale_timeout(provider, model)))")


def resolve_stale_budget(hermes_root: Path, profile: str, provider: str, model: str, pid: int) -> float | None:
    """The stale budget in seconds the running gateway resolves for `provider` and `model` under `profile`, or None
    when Hermes resolves none. It is Hermes's own hermes_cli.timeouts.get_provider_stale_timeout, run by the
    interpreter of process `pid` (the gateway) with that process's venv on sys.path and HERMES_HOME at the profile.
    The environment is PATH, HOME and HERMES_HOME only, so nothing exported to this shell can redirect Hermes (its
    loader keeps its own last-known-good copy of the profile's config.yaml, as it does for the gateway). Whatever
    stops it from answering (no such process, no venv, a failed run, an answer that is not a number) raises Blocked:
    None must only ever mean "no budget"."""
    process = PROC / str(pid)
    try:
        interpreter = os.readlink(process / "exe")
        maps = (process / "maps").read_bytes().decode("utf-8", "replace")  # a mapped file's name need not be UTF-8
    except OSError as error:
        raise Blocked(f"cannot read the gateway process {pid} under {PROC}: {error.strerror or error}") from None
    site_packages = _SITE_PACKAGES.search(maps)
    if site_packages is None:
        raise Blocked(f"no site-packages in the gateway's memory map ({process / 'maps'}): "
                      "its Python environment is unknown")
    root = Path(hermes_root)
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(Path.home()),
           "HERMES_HOME": str(root / "profiles" / profile)}
    # -B: the check must not write .pyc files into the Hermes checkout.
    argv = [interpreter, "-I", "-B", "-c", _RESOLVE_STALE_BUDGET, str(root / "hermes-agent"), site_packages.group(),
            provider, model]
    try:
        result = run_command(argv, env)
    except (OSError, subprocess.SubprocessError) as error:
        raise Blocked(f"cannot run the gateway's Python {interpreter}: "
                      f"{getattr(error, 'strerror', None) or type(error).__name__}") from None
    if result.returncode != 0:
        tail = (result.stderr.strip().splitlines() or [""])[-1].strip()[:300]
        raise Blocked(f"the gateway's Python exited {result.returncode}" + (f": {tail}" if tail else ""))
    answer = (result.stdout.strip().splitlines() or [""])[-1].strip()  # the last line: Hermes may print before it
    if answer == "None":
        return None
    try:
        return float(answer)
    except ValueError:
        raise Blocked(f"unreadable answer from the gateway's Python: {answer[:80]!r}") from None


def check_stale_budgets(hermes_root: Path, spec: harness.HarnessSpec, pid: int | None) -> list[Change]:
    """One Change per profile that declares a stale budget: ok when the gateway (process `pid`) resolves exactly the
    declared value, else blocked with what it resolved. Without a process every declaring profile is blocked, and a
    resolver that cannot answer blocks with its own reason: an inability to look is never read as "resolved None"."""
    changes = []
    for name, profile in spec.profiles.items():
        want = profile.stale_timeout_seconds
        if want is None:
            continue
        label = f"stale budget {name}"
        if pid is None:
            changes.append(Change(label, "blocked", reasons=["no running gateway to resolve against"]))
            continue
        try:
            got = resolve_stale_budget(hermes_root, name, profile.provider, profile.model, pid)
        except Blocked as error:
            changes.append(Change(label, "blocked", reasons=[str(error)]))
            continue
        changes.append(Change(label, "ok") if got == want
                       else Change(label, "blocked", reasons=[f"resolved {got}, declared {want}"]))
    return changes


def _hermes_version(root: Path) -> str | None:
    """The running gateway's code_version from <root>/gateway_state.json, or None."""
    try:
        return str(json.loads((Path(root) / "gateway_state.json").read_text())["code_version"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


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
    parser.add_argument("--no-systemd", action="store_true",
                        help="no systemd (containers): skip the units and the gateway restart")
    parser.add_argument("--no-gateway-check", action="store_true", help="skip GET /p/<profile>/v1/models")
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8642")
    parser.add_argument("--unit-dir", type=Path, default=Path.home() / ".config" / "systemd" / "user")
    parser.add_argument("--python", default=sys.executable, help="the Python (with PyYAML) the manifest unit runs")
    parser.add_argument("--repo", type=Path,
                        help="the checkout the manifest unit runs the verify script from (default: this bootstrap's "
                             "own checkout; run it from the main checkout, never a worktree)")
    parser.add_argument("--manifest", type=Path, help="default <hermes-root>/proposer-manifest/review-profiles.json")
    parser.add_argument("--gateway-source", type=Path,
                        help="the api_server.py the gateway imports (default: found from the running gateway or under "
                             "<hermes-root>/hermes-agent)")
    parser.add_argument("--gateway-wait", type=float, default=90, help=argparse.SUPPRESS)
    parser.add_argument("--spec", type=Path, default=harness.DEFAULT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.api_key_file = args.api_key_file or args.hermes_root / "secrets" / "proposer-ceo-api.env"
    args.secrets_file = args.secrets_file or args.hermes_root / "secrets" / "hermes-profiles.env"
    args.manifest = args.manifest or default_manifest(args.hermes_root)
    args.repo_given, args.repo = args.repo is not None, args.repo or REPO
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    if not args.hermes_root.is_dir():
        print(f"blocked  no Hermes root at {args.hermes_root}")
        return 2
    # Only a named --repo is checked: the default is this checkout (in the backend image, a flattened /app).
    if args.repo_given and not args.no_systemd and not (args.repo / "backend" / "scripts" / "verify_adversarial_profiles.py").is_file():
        print(f"blocked  --repo {args.repo} is not a Proposer checkout (no backend/scripts/verify_adversarial_profiles.py)")
        return 2
    try:
        full = spec = harness.load(args.spec)
    except ValueError as error:  # a bad or misplaced override file: say which, never a traceback
        print(f"blocked  {error}")
        return 2
    if args.only:
        unknown = sorted(set(args.only) - set(spec.profiles))
        if unknown:
            print(f"blocked  --only names undeclared profiles: {', '.join(unknown)}")
            return 2
        spec = dataclasses.replace(spec, profiles={n: p for n, p in spec.profiles.items() if n in args.only})

    version = _hermes_version(args.hermes_root)
    print(f"hermes   {version or 'version unknown'} (declared {full.hermes_version})")
    pid = None if args.no_systemd else _gateway_pid()
    source = (args.gateway_source if args.gateway_source.is_file() else None) if args.gateway_source else \
        gateway_source(args.hermes_root, pid)
    where_source = f"at {args.gateway_source}" if args.gateway_source else f"under {args.hermes_root}"
    # A container (no systemd) gets API_SERVER_KEY as a secret in its environment, not only in files.
    environ = dict(os.environ) if args.no_systemd else None

    # Each step plans its changes, then applies them. The gateway loads what the first four write, so a change in any
    # of them restarts it; the manifest is written after the restart (it attests the cap the running gateway has).
    steps = [
        ("profiles", lambda: plan_profiles(args.hermes_root, spec, args.api_key_file, args.secrets_file, environ),
         lambda changes: apply_profiles(changes, args.hermes_root)),
        ("root", lambda: [ensure_root(args.hermes_root, full, environ)], apply_files),
        *([("root key", lambda: [plan_root_key(args.hermes_root, api_server_key(args.api_key_file, environ))],
            apply_root_key)] if environ is not None else []),
        ("cap", lambda: [patch_cap(source, full.root.message_cap, args.hermes_root / "backups") if source else Change(
            "message cap", "blocked", reasons=[f"no gateway source found {where_source}; is Hermes installed?"])],
         apply_files),
    ]
    if not args.no_systemd:
        steps.append(("units", lambda: [install_units(args.hermes_root, args.unit_dir, args.python, args.repo)],
                      apply_units))
    planned = []
    for name, plan, apply in steps:
        try:
            changes = plan()
        except (FileNotFoundError, Blocked) as error:
            print(f"blocked  {error}")
            return 2
        planned.append((name, changes, apply))
    manifest = plan_manifest(args.hermes_root, spec, args.manifest)

    every = [change for _, changes, _ in planned for change in changes]
    units_changed = any(change.kind in ("create", "update") for name, changes, _ in planned if name == "units"
                        for change in changes)
    blocked = any(change.kind == "blocked" for change in every)
    changed = any(change.kind in ("create", "update") for change in every)
    pending = changed or manifest.kind != "ok"
    _report(every + [manifest], show_diff=not args.apply or blocked)
    if not (args.hermes_root / "auth.json").exists():  # existence only: its contents are never read
        providers = sorted({profile.provider for profile in spec.profiles.values()})
        print(f"next: sign in to each provider ({', '.join(providers)}); no auth.json under {args.hermes_root}")
    if blocked:
        print("blocked: nothing applied")
        return 2
    if args.apply:
        if not args.no_systemd:
            try:
                ensure_state_dirs(harness.overrides_path(args.spec).parent)
            except OSError as error:
                print(f"blocked  {error}")
                return 2
        try:
            for _, changes, apply in planned:
                apply(changes)
            if changed and args.no_systemd:
                print("the gateway loads these changes when it starts")
            elif changed:
                restart_gateway()
                print("restarted hermes-gateway.service")
        except RuntimeError as error:  # a systemctl call failed (its stderr, never a secret)
            print(f"blocked  {error}")
            return 2
        if pending:
            result = write_manifest(args.hermes_root, args.spec, args.python, args.manifest, args.gateway_source)
            print("".join(f"    {line}\n" for line in f"{result.stdout}{result.stderr}".strip().splitlines()), end="")
            if units_changed:
                try:
                    _systemctl("start", "proposer-review-manifest.timer")
                except RuntimeError as error:
                    print(f"blocked  {error}")
                    return 2
            if result.returncode != 0:
                # Name an override that was written but never applied, rather than only an exit code.
                pending_names = harness.pending_overrides(args.hermes_root, full, harness.load(
                    args.spec, apply_overrides=False))
                for name in pending_names:
                    print(f"blocked  manifest: {harness.PENDING_OVERRIDE_MESSAGE.format(name)}")
                if not pending_names:
                    print(f"blocked  manifest: verify_adversarial_profiles.py exited {result.returncode}")
                return 2
        print("applied" if pending else "nothing to do")

    code = 1 if pending and not args.apply else 0
    if args.no_gateway_check:
        return code
    if code:
        print("gateway  check skipped: changes pending")
        return code
    if args.apply and changed and args.no_systemd:
        return code  # the gateway has not loaded the changes yet
    api_key = api_server_key(args.api_key_file, environ)
    wait = args.gateway_wait if args.apply and changed else 0
    gateway = check_gateway(args.gateway_url, api_key, spec.profiles, wait=wait)
    _report(gateway, show_diff=False)
    budgets = []
    if args.no_systemd:  # no systemd names the gateway's process, so there is nothing to resolve against
        print("stale budget  check skipped: --no-systemd (no gateway process to resolve against)")
    elif any(change.kind == "blocked" for change in gateway):
        # A gateway that does not answer, or does not serve every profile, has nothing trustworthy to resolve against:
        # one note instead of a derivative "blocked" line per declared budget. The run still exits 2 on the gateway lines.
        print("stale budget  check skipped: the gateway check is blocked (fix it and re-run --check)")
    else:  # the pid read before an apply is the old process once the gateway restarted: ask again, now that it answers
        budgets = check_stale_budgets(args.hermes_root, spec, _gateway_pid())
        _report(budgets, show_diff=False)
    return 2 if any(change.kind == "blocked" for change in gateway + budgets) else code


if __name__ == "__main__":
    sys.exit(main())
