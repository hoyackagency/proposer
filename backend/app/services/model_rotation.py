"""Queue a model rotation for the Hermes host, and read its status. The backend never writes the override file.

The request goes to hermes/state/requests/<id>.json, the one folder the container may write. On the Hermes host
proposer-model-rotation.path runs hermes/rotate_request.py, which checks the request again, writes the override file
and applies it. A backend process that can restart the host gateway itself (one running on the host, not in Docker)
processes the request in the background through the same hermes/rotation.py code path.

A preset (hermes/presets.yaml) is queued by name only and resolved on the host; list_presets shows what each would
change now.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

from app.schemas.model_bindings import ApplyPreset, SaveBindings
from app.services import llm_roles
from app.services.model_bindings import BindingsError, _directory, _fields, _loads


def _rotation():
    module = llm_roles.open_hermes_module("rotation")
    if module is None:
        raise BindingsError("hermes/rotation.py was not found", 503)
    return module


def _presets():
    module = llm_roles.open_hermes_module("presets")
    if module is None:
        raise BindingsError("hermes/presets.py was not found", 503)
    return module


def _load_presets(directory: Path) -> tuple[object, dict]:
    module = _presets()
    try:
        return module, module.load_presets(directory.parent)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise BindingsError(str(exc) or "hermes/presets.yaml could not be read", 500) from exc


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


def rotation_pending(directory: Path | None = None) -> bool:
    """Whether a model rotation request is queued for the host (hermes/state/requests). The write and review workers
    start no new work while one is (spec B5), so nothing starts after the host's in-flight check and runs across the
    gateway restart. False when the declaration, rotation.py or the state folder is absent, or it cannot be read."""
    try:
        directory = directory or _directory()
    except BindingsError:
        return False
    state = directory / "state"
    module = llm_roles.open_hermes_module("rotation")
    if module is None or not state.is_dir():
        return False
    try:
        return bool(module.pending(state))
    except OSError:
        return False


HELD = "model rotation pending"  # the held field of a queued write or review that a pending rotation holds


def held() -> str | None:
    """HELD while a model rotation is pending, else None: read-time only, for work that is queued and not started."""
    return HELD if rotation_pending() else None


class HoldLog:
    """Logs a worker's rotation hold on state change only: one WARNING when it starts holding, one INFO when the hold
    ends. A hold that is never logged (the host watcher down) would look like plain queued work forever."""

    def __init__(self, logger, worker: str) -> None:
        self.logger, self.worker, self.holding = logger, worker, False

    def update(self, pending: bool) -> bool:
        if pending and not self.holding:
            self.logger.warning("%s holding new work: a model rotation is pending", self.worker)
        elif self.holding and not pending:
            self.logger.info("%s hold ended: the model rotation was taken; new work starts again", self.worker)
        self.holding = pending
        return pending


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


def submit_preset(payload: ApplyPreset, *, directory: Path | None = None) -> str:
    """Queue {"preset": name} and return its id. 422 for a name hermes/presets.yaml does not declare; 409 while
    another rotation is pending. The host resolves the preset and checks everything again."""
    directory = directory or _directory()
    _module, known = _load_presets(directory)
    if payload.preset not in known:
        raise BindingsError("unknown preset", 422)
    rotation = _rotation()
    try:
        return rotation.submit(directory / "state", {"preset": payload.preset})
    except rotation.RotationBusy as exc:
        raise BindingsError(str(exc), 409) from exc
    except rotation.StateMissing as exc:
        raise BindingsError(str(exc), 503) from exc
    except OSError as exc:
        raise BindingsError(
            "Cannot write hermes/state/requests. The backend needs ./hermes/state/requests mounted writable.", 503,
        ) from exc


def list_presets(*, directory: Path | None = None) -> dict:
    """{"presets": [{name, label, description, changes: [{profile, from, to}]}], "active", "closest"}. `changes` is
    what applying that preset would change now, against the merged (declared plus override) bindings."""
    directory = directory or _directory()
    declaration, merged = _loads(directory)
    module, known = _load_presets(directory)
    current = {name: _fields(profile) for name, profile in merged.profiles.items()}
    exact, closest = module.active(declaration, current, known)
    rows = []
    for name, preset in known.items():
        wanted = module.resolve(preset, declaration)
        changes = [{"profile": profile, "from": current.get(profile), "to": fields}
                   for profile, fields in wanted.items() if current.get(profile) != fields]
        rows.append({"name": name, "label": preset.label, "description": preset.description, "changes": changes})
    return {"presets": rows, "active": exact, "closest": closest}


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
