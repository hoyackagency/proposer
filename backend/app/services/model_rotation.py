"""Queue a model rotation for the Hermes host, and read its status. The backend never writes the override file.

The request goes to hermes/state/requests/<id>.json, the one folder the container may write. On the Hermes host
proposer-model-rotation.path runs hermes/rotate_request.py, which checks the request again, writes the override file
and applies it. A backend process that can restart the host gateway itself (one running on the host, not in Docker)
processes the request in the background through the same hermes/rotation.py code path.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from app.schemas.model_bindings import SaveBindings
from app.services import llm_roles
from app.services.model_bindings import BindingsError, _directory, _loads


def _rotation():
    module = llm_roles.open_hermes_module("rotation")
    if module is None:
        raise BindingsError("hermes/rotation.py was not found", 503)
    return module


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


def submit_rotation(payload: SaveBindings, *, directory: Path | None = None) -> tuple[str, list[str]]:
    """Queue the rotation and return (its id, warnings). 422 for an unknown profile, an endpoint profiles.yaml does
    not declare, or a reviewer onto a model without a verified context window; 409 while another rotation is
    pending."""
    directory = directory or _directory()
    warnings = _require_allowed(payload, directory)
    rotation = _rotation()
    try:
        return rotation.submit(directory / "state", payload.model_dump()), warnings
    except rotation.RotationBusy as exc:
        raise BindingsError(str(exc), 409) from exc
    except rotation.StateMissing as exc:
        raise BindingsError(str(exc), 503) from exc
    except OSError as exc:
        raise BindingsError(
            "Cannot write hermes/state/requests. The backend needs ./hermes/state/requests mounted writable.", 503,
        ) from exc


def rotation_status(request_id: str, *, directory: Path | None = None) -> dict:
    """{"state": "queued" | "running"} or the final {"state": "done", "ok", "status", "message"}. 404 when unknown."""
    directory = directory or _directory()
    rotation = _rotation()
    try:
        return rotation.status(directory / "state", request_id)
    except rotation.UnknownRequest as exc:
        raise BindingsError("Unknown rotation request", 404) from exc


def process_directly(in_flight, *, directory: Path | None = None, root: Path | None = None) -> dict | None:
    """Apply the oldest queued request here, as the host watcher would. Only for a process that owns the gateway."""
    directory = directory or _directory()
    rotation = _rotation()
    return rotation.process_next(
        directory / "state", root or hermes_root(), directory.parent,
        apply=rotation.bootstrap_apply, in_flight=in_flight,
    )


def _require_allowed(payload: SaveBindings, directory: Path) -> list[str]:
    """The rotation's warnings, or BindingsError 422. The host checks the same rules again (hermes/rotation.py)."""
    declaration, merged = _loads(directory)
    unknown = [name for name in payload.profiles if name not in declaration.profiles]
    if unknown:
        raise BindingsError("Unknown profile: " + ", ".join(unknown))
    harness, _default = llm_roles.open_harness()
    refused = harness.rotation_refusal(declaration, payload.profiles, payload.provider, payload.base_url,
                                       payload.model)
    if refused:
        raise BindingsError(refused)
    return harness.rotation_warnings(merged, payload.profiles, payload.model)
