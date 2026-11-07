#!/usr/bin/env python3
"""Generate a nonsecret host attestation; does not alter Hermes profiles or credentials.

Run with Hermes' Python (PyYAML required), then mount only the output file read-only
as HERMES_REVIEW_MANIFEST_FILE. Gateway runtime model identity is verified separately.
The manifest's `gateway` section records the running gateway's per-message text cap
(MAX_NORMALIZED_TEXT_LENGTH in its api_server.py), which Proposer refuses to exceed.
Every profile declared in hermes/profiles.yaml is attested. The reviewer profiles must
match their declared models; the others (the specialists and the art-director) get the
same isolation checks and record the model their config.yaml names. A declared profile
that is missing or cannot be attested is left out with a warning and the command exits 1
after the manifest is written (python hermes/bootstrap.py --apply provisions it).
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import yaml

# hermes/ sits at the repo root on the host and at /app/hermes in the image: walk up until it is found.
_REPO = next((p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").is_file()), None)
if _REPO is not None and str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
from hermes import harness  # noqa: E402

SCHEMA_VERSION = "1.2"


def _isolation_accepted(cfg, root_config):
    """No API-server tools, X Search disabled, memory and user profile off, no fallback model or provider."""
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
    return (
        cfg.get("platform_toolsets", {}).get("api_server") == []
        and "x_search" in cfg.get("agent", {}).get("disabled_toolsets", [])
        and memory.get("memory_enabled") is False
        and memory.get("user_profile_enabled") is False
        and not fallback
    )


def _record(cfg, config_bytes, persona, context_tokens):
    return {
        "model": cfg.get("model", {}).get("default"),
        "context_tokens": context_tokens,
        "tools_enabled": False,
        "memory_enabled": False,
        "fallback_enabled": False,
        "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "persona_sha256": hashlib.sha256(persona).hexdigest(),
        "reasoning_effort": cfg.get("agent", {}).get("reasoning_effort"),
        "max_turns": cfg.get("agent", {}).get("max_turns"),
    }


def verify(root, context_tokens, spec=None, *, declared=None):
    """The manifest alone; attest() also says which declared profiles could not be attested."""
    return attest(root, context_tokens, spec, declared=declared)[0]


def attest(root, context_tokens, spec=None, *, declared=None):
    """(manifest, problems) for every profile declared in `spec` (default hermes/profiles.yaml).

    Every reviewer must pass with its declared model, or ValueError is raised and no manifest is made. Any other
    declared profile never stops the manifest: one that is missing or cannot be attested is left out with a warning on
    stderr and listed in problems as (name, reason), so the command can exit non-zero after the manifest is written.

    With `declared` (the bare declaration; loaded with the default spec), a profile whose override was written but
    never applied (a failed rotation, a hand edit) is named as such instead of as a bare model mismatch: a reviewer
    stops the manifest with that message, any other profile is left out with it as the reason."""
    if spec is None:
        spec, declared = harness.load(), harness.load(apply_overrides=False)
    pending = set(harness.pending_overrides(root, spec, declared)) if declared is not None else set()
    pending_reviewers = [p.name for p in spec.profiles.values() if p.kind == "reviewer" and p.name in pending]
    if pending_reviewers:
        raise ValueError(harness.pending_override_message(pending_reviewers))
    try:
        root_config = yaml.safe_load((root / "config.yaml").read_text()) or {}
    except yaml.YAMLError:
        raise ValueError(f"{root / 'config.yaml'} is not valid YAML") from None
    reviewers = [p for p in spec.profiles.values() if p.kind == "reviewer"]
    profiles = {}
    for reviewer in reviewers:
        name = reviewer.name
        directory = root / "profiles" / name
        if not directory.is_dir():
            raise ValueError(f"{name}: not provisioned under {directory.parent}")
        config_bytes = (directory / "config.yaml").read_bytes()
        persona = (directory / "SOUL.md").read_bytes()
        try:
            cfg = yaml.safe_load(config_bytes) or {}
        except yaml.YAMLError:  # the parser's message quotes source lines, which may hold a secret
            raise ValueError(f"{name}: config.yaml is not valid YAML") from None
        if not isinstance(cfg, dict) or not isinstance(cfg.get("model", {}), dict):
            raise ValueError(f"{name}: config.yaml is not a mapping with a model section")
        if cfg.get("model", {}).get("default") != reviewer.model or not _isolation_accepted(cfg, root_config):
            raise ValueError(
                f"{name}: model, tool, memory or fallback isolation is not accepted"
            )
        profiles[name] = _record(cfg, config_bytes, persona, context_tokens)
    # --context-tokens is verified for the reviewer models only.
    verified_models = {reviewer.model for reviewer in reviewers}
    problems = []
    for declared in spec.profiles.values():
        if declared.kind == "reviewer":
            continue
        name = declared.name
        if name in pending:
            reason = harness.PENDING_OVERRIDE_MESSAGE.format(name)
            print(f"warning: {reason}; not attested", file=sys.stderr)
            problems.append((name, reason))
            continue
        directory = root / "profiles" / name
        if not directory.is_dir():
            reason = "not provisioned"
            print(f"warning: {name}: {reason} under {directory.parent}; not attested", file=sys.stderr)
            problems.append((name, reason))
            continue
        try:
            profiles[name] = _writer_record(directory, root_config, context_tokens, verified_models)
        except Exception as exc:
            reason = _writer_problem(exc)
            print(f"warning: {name}: {reason}; not attested", file=sys.stderr)
            problems.append((name, reason))
    return {"schema_version": SCHEMA_VERSION, "verified_at": time.time(), "profiles": profiles}, problems


def _writer_record(directory, root_config, context_tokens, verified_models):
    """A non-reviewer profile's record, or an error saying why it cannot be attested. Its model is recorded, not
    asserted."""
    config_bytes = (directory / "config.yaml").read_bytes()
    persona = (directory / "SOUL.md").read_bytes()
    cfg = yaml.safe_load(config_bytes) or {}
    if not isinstance(cfg, dict):
        raise ValueError("config.yaml is not a mapping")
    model = cfg.get("model")
    actual = model.get("default") if isinstance(model, dict) else None
    if not isinstance(actual, str) or not actual.strip():
        raise ValueError("config.yaml names no model default")
    if not _isolation_accepted(cfg, root_config):
        raise ValueError("tool, memory or fallback isolation is not accepted")
    # --context-tokens was verified for the four reviewer models only; a writer on another model records none.
    return _record(cfg, config_bytes, persona, context_tokens if actual in verified_models else None)


def _writer_problem(exc):
    """One line saying why a non-reviewer profile was not attested."""
    if isinstance(exc, FileNotFoundError):
        return f"{Path(exc.filename).name} is missing" if exc.filename else "a profile file is missing"
    if isinstance(exc, yaml.YAMLError):
        return "config.yaml is not valid YAML"
    return str(exc) or type(exc).__name__


# The source root the gateway's launcher puts first on sys.path; the service's command line reads
# `python3 -I -c "... sys.path.insert(0, '<root>') ..." gateway run`. The environments under installs/ only supply
# the venv (the .so files /proc/<pid>/maps names), not the source, so the maps would attest the wrong file.
_LAUNCHER_ROOT = re.compile(r"""sys\.path\.insert\(0,\s*['"]([^'"]+)['"]\)""")
# One whole-line integer assignment (a trailing comment allowed). An expression such as _env_int(...) or 64 * 1024
# cannot be read from the source, and two assignments do not say which one the process runs: both are None.
_CAP_LINE = re.compile(r"^MAX_NORMALIZED_TEXT_LENGTH\s*=\s*([0-9][0-9_]*)\s*(?:#.*)?$", re.MULTILINE)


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


def _process_started_at(pid: int) -> float | None:
    """When the process started, in seconds since the epoch: the boot time (btime in /proc/stat) plus its start
    time in clock ticks (field 22 of /proc/<pid>/stat). None when it cannot be determined, for any reason."""
    try:
        btime = next(
            int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime ")
        )
        stat = Path(f"/proc/{pid}/stat").read_text()
        # Field 2 (comm) is parenthesised and may contain spaces; count from the field after its closing paren.
        after_comm = stat[stat.rindex(")") + 1 :].split()
        ticks = int(after_comm[22 - 3])
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except Exception:
        return None


def gateway_source(hermes_root: Path, explicit: Path | None = None, main_pid: int | None = None) -> Path | None:
    """The api_server.py the running gateway loads, or None when it cannot be named with confidence.

    An explicit path wins (None when it is not a file, so a wrong override is not papered over). With a running
    gateway (main_pid) only the root its launcher put first on sys.path counts: the last sys.path.insert(0, ...)
    in its command line (each insert goes in front of the earlier ones). A command line naming no root, or a root
    without gateway/platforms/api_server.py, is None rather than a guess. Only without a gateway process is
    hermes_root/hermes-agent (the git checkout the launcher normally names) used."""
    if explicit is not None:
        return explicit if explicit.is_file() else None
    if main_pid:
        roots = _LAUNCHER_ROOT.findall(_process_cmdline(main_pid))
        if not roots:
            return None
        root = Path(roots[-1])
    else:
        root = hermes_root / "hermes-agent"
    candidate = root / "gateway" / "platforms" / "api_server.py"
    return candidate if candidate.is_file() else None


def api_server_text_cap(path: Path) -> int | None:
    """MAX_NORMALIZED_TEXT_LENGTH as the file states it: exactly one whole-line integer assignment, else None."""
    try:
        matches = _CAP_LINE.findall(path.read_text())
    except OSError:
        return None
    return int(matches[0].replace("_", "")) if len(matches) == 1 else None


def attest_gateway(hermes_root: Path, explicit: Path | None = None) -> dict:
    """Nonsecret facts about the running gateway that Proposer must respect: the per-message text cap.

    The value is null whenever it cannot be vouched for: no source can be named, or the gateway is running and the
    file is newer than the process (or the process start time is unknown), since the process may still run the
    old constant until it restarts. Nothing here may abort the manifest the reviewer profiles need: any failure
    records null for both fields."""
    unknown = {"api_server_max_normalized_text_length": None, "api_server_source": None}
    try:
        pid = _gateway_main_pid()
        source = gateway_source(hermes_root, explicit, pid)
        if source is None:
            return unknown
        value = api_server_text_cap(source)
        if pid:
            started = _process_started_at(pid)
            if started is None or source.stat().st_mtime > started:
                value = None
        return {"api_server_max_normalized_text_length": value, "api_server_source": str(source)}
    except Exception:
        return unknown


def _write_atomically(path: Path, text: str) -> None:
    """Replace `path` in one step, so a reader (Proposer, a concurrent timer run) never sees half a manifest."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def main(argv=None):
    """Write the manifest; 1 when a declared profile is missing or could not be attested (the manifest is still
    written, unless a reviewer failed), else 0."""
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
    parser.add_argument("--spec", type=Path, default=harness.DEFAULT, help="the declared profile set")
    args = parser.parse_args(argv)
    if args.context_tokens < 4096:
        parser.error("Verify a context window of at least 4096 tokens")
    try:
        manifest, problems = attest(args.hermes_root, args.context_tokens, harness.load(args.spec),
                                    declared=harness.load(args.spec, apply_overrides=False))
    except yaml.YAMLError:  # never str(exc): the parser's message quotes source lines
        print("error: a config.yaml is not valid YAML; no manifest written", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:  # a reviewer failed (these messages carry no file text)
        print(f"error: {exc}; no manifest written", file=sys.stderr)
        return 1
    manifest["gateway"] = attest_gateway(args.hermes_root, args.gateway_source)
    _write_atomically(args.output, json.dumps(manifest, indent=2) + "\n")
    print(
        f"Validated {len(manifest['profiles'])} profiles; nonsecret manifest saved to {args.output}. HTTP route acceptance remains required."
        f" Gateway message cap: {manifest['gateway']['api_server_max_normalized_text_length']}."
    )
    if problems:
        print(
            "error: declared profiles not attested: " + ", ".join(f"{name} ({reason})" for name, reason in problems),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
