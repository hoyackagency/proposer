"""Rotate selected Hermes profiles onto one model when that provider's credentials are already saved.

The Docker backend cannot restart the host gateway. It writes hermes/rotation-inbox/request.json and waits.
proposer-model-rotation.path on the Hermes host runs the apply. A process that can see the user systemd bus
applies directly.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from app.schemas.model_bindings import SaveBindings
from app.services.hermes_credentials import refusal
from app.services.model_bindings import BindingsError, _directory, _loads, list_bindings, save_bindings

INBOX = "rotation-inbox"
APPLY_TIMEOUT_SECONDS = 300


def gateway_controllable() -> bool:
    """True when this process can restart the host user gateway."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "hermes-gateway.service"],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "active"


def hermes_root() -> Path:
    return Path(os.environ.get("HERMES_ROOT", Path.home() / ".hermes"))


def rotate(payload: SaveBindings, *, directory: Path, root: Path, apply) -> dict:
    """Write the selected overrides and apply them. A missing credential writes nothing."""
    _require_known(payload, directory)
    message = refusal(payload.provider, list(payload.profiles), root)
    if message:
        raise BindingsError(message)
    saved = save_bindings(payload, directory)
    outcome = apply(list(payload.profiles), root, directory)
    saved["rotation"] = {"applied": True, "message": outcome}
    saved["saved_command"] = ""
    return saved


def submit_rotation(payload: SaveBindings, *, directory: Path | None = None, root: Path | None = None, apply=None) -> dict:
    """Apply now when this process owns the gateway. Otherwise hand the payload to the host watcher."""
    directory = directory or _directory()
    root = root or hermes_root()
    _require_known(payload, directory)
    if gateway_controllable():
        return rotate(payload, directory=directory, root=root, apply=apply or apply_with_bootstrap)
    return queue_and_wait(payload, directory=directory)


def apply_with_bootstrap(names: list[str], root: Path, directory: Path) -> str:
    """bootstrap --apply --only. Restarts the gateway. Raises BindingsError when the apply does not succeed."""
    script = directory / "bootstrap.py"
    argv = [
        sys.executable, str(script), "--apply", "--only", *names,
        "--hermes-root", str(root), "--spec", str(directory / "profiles.yaml"),
    ]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=APPLY_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BindingsError(f"The gateway was not updated. {exc}", 502) from exc
    detail = _tail(result.stdout + result.stderr)
    if result.returncode != 0:
        raise BindingsError(f"The gateway was not updated. {detail}".strip(), 502)
    return f"Rotated {', '.join(names)}. The gateway restarted."


def queue_and_wait(payload: SaveBindings, *, directory: Path, timeout: float = APPLY_TIMEOUT_SECONDS, sleep=time.sleep) -> dict:
    """Ask the host watcher to rotate. The override file is written by that watcher, after its credential check."""
    inbox = directory / INBOX
    inbox.mkdir(parents=True, exist_ok=True)
    request_id = str(uuid.uuid4())
    request = inbox / "request.json"
    result_path = inbox / "result.json"
    # Write in place so the path unit, which watches this inode, sees the change.
    _write_json(request, {"id": request_id, **payload.model_dump()})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = _read_json(result_path)
        if isinstance(found, dict) and found.get("id") == request_id:
            if found.get("ok"):
                body = list_bindings(directory)
                body["rotation"] = {"applied": True, "message": str(found.get("message") or "Rotated.")}
                body["saved_command"] = ""
                return body
            status = found.get("status")
            raise BindingsError(str(found.get("message") or "The rotation was refused."), status if isinstance(status, int) else 422)
        sleep(0.25)
    raise BindingsError(
        "The Hermes host did not apply the rotation. proposer-model-rotation.path is not running.",
        503,
    )


def _require_known(payload: SaveBindings, directory: Path) -> None:
    declaration, _merged = _loads(directory)
    unknown = [name for name in payload.profiles if name not in declaration.profiles]
    if unknown:
        raise BindingsError("Unknown profile: " + ", ".join(unknown))


def _write_json(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


def _read_json(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def _tail(text: str) -> str:
    lines = []
    for line in (text or "").splitlines():
        lowered = line.lower()
        if any(word in lowered for word in ("api_key", "token", "bearer", "secret", "password")):
            continue
        lines.append(line)
    return "\n".join(lines[-20:])
