"""Codex outage failover: Proposer's Codex profiles move onto Grok while the Codex account is spent, and back after.

Run on the Hermes host by proposer-codex-failover.timer every five minutes. Standard library only, like
rotate_request.py, so it runs with whatever Python ran the bootstrap.

Each run:

1. reads the Codex account limits with `hermes usage --provider openai-codex --json` (an account read, never a model
   call) and the credential pool with `hermes auth list openai-codex`;
2. reads the preset in place from the live API (`GET /api/v1/llm/model-presets`);
3. decides (`decide`, pure) with the state file `hermes/state/codex-failover.json`:
   - Codex is spent (a usage window at 100% and at most one Codex credential not marked rate-limited: the usage read
     covers the credential Hermes resolves first, the others are known only by their marks) and `codex-outage` is
     not in place: apply `codex-outage`, remembering the preset to put back;
   - Codex has recovered (every window below --recover-below, after at least --min-dwell-minutes on Grok) and
     `codex-outage` is still in place: apply the remembered preset;
   - the preset was changed by hand during a failover: forget the failover and change nothing;
4. applies through `POST /api/v1/llm/model-presets/apply`, so the API's and the host watcher's in-flight checks still
   hold: a 409 (work running, a rotation pending) is retried on the next run.

Anything it cannot read means no change (fail closed). One JSON line per run on stdout, for the journal; it never
prints a credential, an account id or an e-mail address.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

OUTAGE_PRESET = "codex-outage"
FALLBACK_PRESET = "standard"
PROVIDER = "openai-codex"
STATE_NAME = "codex-failover.json"
COMMAND_TIMEOUT_SECONDS = 90
HTTP_TIMEOUT_SECONDS = 20
# `hermes auth list` rows: "  #2  label  oauth  id=57b9ad priority=1 device_code rate-limited usage_limit_reached ..."
_CREDENTIAL_ROW = re.compile(r"^\s+#\d+\s+\S")
_MARKED = re.compile(r"\b(rate-limited|exhausted)\b")


@dataclass(frozen=True)
class Usage:
    """The Codex account windows: the highest used_percent and the latest resets_at (ISO text or None)."""
    max_used_percent: float
    resets_at: str | None


@dataclass(frozen=True)
class Pool:
    credentials: int
    unmarked: int


@dataclass(frozen=True)
class Presets:
    active: str | None
    closest: str
    names: frozenset[str]


@dataclass(frozen=True)
class Decision:
    action: str  # "none", "apply" or "forget"
    reason: str
    preset: str | None = None
    state: dict = field(default_factory=dict)


# --- parsing (pure) -------------------------------------------------------------------------------------------------

def parse_usage(text: str) -> Usage:
    """`hermes usage --json` output -> Usage. ValueError on anything unexpected (no windows, an unavailable reason)."""
    document = json.loads(text)
    if not isinstance(document, dict) or document.get("provider") != PROVIDER:
        raise ValueError("usage document is not for openai-codex")
    if document.get("unavailable_reason"):
        raise ValueError("usage unavailable")
    windows = document.get("windows")
    if not isinstance(windows, list) or not windows:
        raise ValueError("usage document has no windows")
    used, resets = [], []
    for window in windows:
        value = window.get("used_percent") if isinstance(window, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("usage window without used_percent")
        used.append(float(value))
        if isinstance(window.get("resets_at"), str):
            resets.append(window["resets_at"])
    return Usage(max(used), max(resets) if resets else None)


def parse_pool(text: str) -> Pool:
    """`hermes auth list openai-codex` output -> Pool. ValueError when no credential row is found."""
    rows = [line for line in text.splitlines() if _CREDENTIAL_ROW.match(line)]
    if not rows:
        raise ValueError("no openai-codex credentials listed")
    return Pool(len(rows), sum(1 for line in rows if not _MARKED.search(line)))


def parse_presets(text: str) -> Presets:
    document = json.loads(text)
    names = frozenset(p["name"] for p in document.get("presets", [])
                      if isinstance(p, dict) and isinstance(p.get("name"), str))
    closest = document.get("closest")
    if not isinstance(closest, str) or not names:
        raise ValueError("model-presets answer without presets or closest")
    active = document.get("active")
    return Presets(active if isinstance(active, str) else None, closest, names)


# --- the decision (pure) --------------------------------------------------------------------------------------------

def spent(usage: Usage, pool: Pool) -> bool:
    return usage.max_used_percent >= 100.0 and pool.unmarked <= 1


def decide(usage: Usage, pool: Pool, presets: Presets, state: dict, now: float, *,
           recover_below: float = 90.0, min_dwell_seconds: float = 1800.0) -> Decision:
    """What this run does. `state` is the saved file ({} when absent); the returned state is what to save next."""
    if OUTAGE_PRESET not in presets.names:
        return Decision("none", f"preset {OUTAGE_PRESET} is not declared", state=state)
    mode = state.get("mode")
    if mode == "restoring":
        target = state.get("restore_to")
        if presets.active == target:
            return Decision("none", f"restored {target}", state={})
        if presets.active != OUTAGE_PRESET:
            return Decision("forget", f"preset changed by hand to {presets.active or 'custom'} during the restore",
                            state={})
        if spent(usage, pool):
            return Decision("none", "codex spent again; staying on the outage preset",
                            state={**state, "mode": "failover", "switched_at": now})
        # The restore was refused (409) or is still queued: ask again.
        return Decision("apply", "restore not in place yet", target, state)
    if mode != "failover":
        if not spent(usage, pool):
            return Decision("none", "codex available", state={})
        if presets.active == OUTAGE_PRESET:
            # Someone already chose it by hand: theirs to undo, so nothing is remembered.
            return Decision("none", f"codex spent; {OUTAGE_PRESET} already in place", state={})
        previous = presets.active or presets.closest
        return Decision("apply", "codex spent", OUTAGE_PRESET, {
            "mode": "failover", "previous_preset": previous, "previous_exact": presets.active is not None,
            "switched_at": now, "codex_resets_at": usage.resets_at})
    # In failover.
    if presets.active != OUTAGE_PRESET:
        if state.get("applied"):
            return Decision("forget", f"preset changed by hand to {presets.active or 'custom'} during the failover",
                            state={})
        if not spent(usage, pool):
            return Decision("forget", "codex recovered before the outage preset landed", state={})
        # Our apply has not landed yet (refused with 409, or still queued): ask again.
        return Decision("apply", "codex spent; the outage preset is not in place yet", OUTAGE_PRESET,
                        {**state, "codex_resets_at": usage.resets_at})
    state = {**state, "applied": True, "codex_resets_at": usage.resets_at}
    if usage.max_used_percent >= recover_below:
        return Decision("none", "codex still spent", state=state)
    if now - float(state.get("switched_at") or 0) < min_dwell_seconds:
        return Decision("none", "codex recovered; waiting out the minimum dwell", state=state)
    previous = state.get("previous_preset")
    target = previous if previous in presets.names and previous != OUTAGE_PRESET else FALLBACK_PRESET
    return Decision("apply", "codex recovered", target, {**state, "mode": "restoring", "restore_to": target})


# --- side effects ---------------------------------------------------------------------------------------------------

def _run(argv: list[str]) -> str:
    env = {**os.environ, "NO_COLOR": "1"}
    done = subprocess.run(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS, env=env, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"{Path(argv[0]).name} {argv[1]} exited {done.returncode}")
    return done.stdout


def _api_key_module():
    # By path, beside this file, like rotate_request.py: no package and no sys.path change.
    import importlib.util

    spec = importlib.util.spec_from_file_location("_proposer_codex_failover_api_key", Path(__file__).with_name("api_key.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _http(method: str, url: str, body: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", **_api_key_module().auth_headers()}
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def load_state(path: Path) -> dict:
    if path.is_symlink():
        raise OSError(f"{path} is a symlink")
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    return state if isinstance(state, dict) else {}


def save_state(path: Path, state: dict) -> None:
    if not state:
        if path.exists() and not path.is_symlink():
            path.unlink()
        return
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(state, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def run_once(args: argparse.Namespace, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    state_path = Path(args.repo) / "hermes" / "state" / STATE_NAME
    if not state_path.parent.is_dir() or state_path.parent.is_symlink():
        return {"ok": False, "action": "none", "reason": f"{state_path.parent} is not a real directory"}
    api = args.api_base.rstrip("/") + "/api/v1/llm"
    try:
        usage = parse_usage(args.usage_json if args.usage_json is not None else
                            _run([args.hermes, "usage", "--provider", PROVIDER, "--json"]))
        pool = parse_pool(args.pool_text if args.pool_text is not None else
                          _run([args.hermes, "auth", "list", PROVIDER]))
        status, text = _http("GET", f"{api}/model-presets")
        if status != 200:
            raise RuntimeError(f"model-presets answered {status}")
        presets = parse_presets(text)
        state = load_state(state_path)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, urllib.error.URLError) as exc:
        return {"ok": False, "action": "none", "reason": f"could not read: {type(exc).__name__}: {exc}"}

    decision = decide(usage, pool, presets, state, now, recover_below=args.recover_below,
                      min_dwell_seconds=args.min_dwell_minutes * 60)
    report = {"ok": True, "action": decision.action, "reason": decision.reason, "preset": decision.preset,
              "active": presets.active, "codex_used_percent": usage.max_used_percent,
              "codex_resets_at": usage.resets_at, "pool_unmarked": pool.unmarked, "at": _iso(now)}
    if decision.action == "apply" and not args.dry_run:
        status, text = _http("POST", f"{api}/model-presets/apply", {"preset": decision.preset})
        report["apply_status"] = status
        if status == 202:
            try:
                report["request_id"] = json.loads(text).get("id")
            except ValueError:
                pass
        else:
            # 409 (work in flight, a rotation pending) or a refusal: keep the intent, ask again next run.
            report["apply_detail"] = text[:300]
    if not args.dry_run:
        save_state(state_path, decision.state)
    report["dry_run"] = bool(args.dry_run)
    return report


def keep(repo: str) -> dict:
    """Make the failover the owner's own choice: forget it, so the next run treats codex-outage (if in place) as chosen
    by hand and never puts the previous preset back. Switch away later from Models & review."""
    path = Path(repo) / "hermes" / "state" / STATE_NAME
    state = load_state(path)
    if not state:
        return {"ok": True, "action": "keep", "reason": "no automatic failover to keep; nothing to do"}
    save_state(path, {})
    return {"ok": True, "action": "keep", "reason": f"kept; {state.get('previous_preset')} will not be restored",
            "forgot": state}


def status(repo: str) -> dict:
    state = load_state(Path(repo) / "hermes" / "state" / STATE_NAME)
    return {"ok": True, "action": "status", "failover": state or None}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--hermes", default=shutil.which("hermes") or str(Path.home() / ".local/bin/hermes"))
    parser.add_argument("--api-base", default="http://127.0.0.1:8000")
    parser.add_argument("--recover-below", type=float, default=90.0,
                        help="switch back once every Codex window is below this used percent (default 90)")
    parser.add_argument("--min-dwell-minutes", type=float, default=30.0,
                        help="stay on Grok at least this long before switching back (default 30)")
    parser.add_argument("--dry-run", action="store_true", help="decide and print; apply nothing, save nothing")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--keep", action="store_true",
                      help="stay on the current preset: forget the automatic failover so it is never undone")
    mode.add_argument("--status", action="store_true", help="print the saved failover state and exit")
    # Synthetic runs (R7): fixed inputs instead of the live hermes reads.
    parser.add_argument("--usage-json", help=argparse.SUPPRESS)
    parser.add_argument("--pool-text", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = keep(args.repo) if args.keep else status(args.repo) if args.status else run_once(args)
    print(json.dumps(report, sort_keys=True))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
