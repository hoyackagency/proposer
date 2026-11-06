"""Model rotation: the request queue under hermes/state/ and the one code path that applies a request.

Standard library and yaml only, so the host watcher (rotate_request.py) runs it with whatever Python ran the
bootstrap. The backend loads this file by path (llm_roles.open_hermes_module) and uses the same functions.

    state/requests/<id>.json   written by the backend (the container runs as root), one at a time
    state/results/<id>.json    written by the host: {"state": "running"}, then the final result
    state/profile-overrides.yaml   written by the host only, after its checks

Every file is written to a temporary name in the same folder and renamed, so a reader never sees half a file. A
request is deleted once it has a final result, whatever the outcome, so the path unit's DirectoryNotEmpty= trigger
clears. Result messages never carry a secret value: credential checks name keys, and bootstrap output is filtered.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REQUESTS = "requests"
RESULTS = "results"
OVERRIDES_NAME = "profile-overrides.yaml"
FIELDS = ("model", "provider", "base_url", "reasoning_effort")
LIMITS = {"model": 200, "provider": 200, "base_url": 500, "reasoning_effort": 50}
MAX_PROFILES = 26
# Below the watcher unit's TimeoutStartSec=900, so systemd never kills a run before it writes the final result.
APPLY_TIMEOUT_SECONDS = 600
# A "running" result older than this, with its request still queued, belongs to a run that was killed.
STALE_RUNNING_SECONDS = 1200
# A temporary file older than this was left by a writer that died before its rename.
STALE_TEMP_SECONDS = 300
BUSY_MESSAGE = "a rotation is already pending"
HEADER = (
    "# Model bindings for selected Hermes profiles, written by a model rotation on the Hermes host.\n"
    "# Shipped defaults stay in hermes/profiles.yaml. Rotate from Models & review, or edit this file and run\n"
    "#   python hermes/bootstrap.py --apply --only <profile>...\n"
)
_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SECRET_WORDS = ("api_key", "token", "bearer", "secret", "password")
_SIBLINGS: dict[str, object] = {}


class RotationBusy(Exception):
    """A request is already queued or running."""


class UnknownRequest(LookupError):
    """No request or result has this id."""


class RotationError(Exception):
    """A rotation was refused or failed. The message is safe to show; `status` is the HTTP-style code."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


# --- the sibling modules, loaded by path so neither caller needs hermes/ on sys.path ---------------------------------

def _sibling(name: str):
    if name not in _SIBLINGS:
        spec = importlib.util.spec_from_file_location(f"_proposer_rotation_{name}", HERE / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _SIBLINGS[name] = module
    return _SIBLINGS[name]


def harness():
    return _sibling("harness")


def credentials():
    return _sibling("credentials")


def declaration_path(repo: Path) -> Path:
    return Path(repo) / "hermes" / "profiles.yaml"


def load_spec(repo: Path, *, apply_overrides: bool = True):
    """The declaration of the checkout at `repo`, with state/profile-overrides.yaml merged unless told not to."""
    return harness().load(declaration_path(repo), apply_overrides=apply_overrides)


# --- the queue ------------------------------------------------------------------------------------------------------

def is_request_name(name: str) -> bool:
    """A queued request's file name. Temporary files start with a dot and end in .tmp."""
    return name.endswith(".json") and not name.startswith(".")


def submit(state: Path, payload: dict) -> str:
    """Queue one rotation as requests/<uuid>.json, written atomically. RotationBusy when one is already queued.

    The check and the write hold an exclusive lock on the requests folder, so two submits at once admit exactly one.
    """
    requests = Path(state) / REQUESTS
    _ensure_shared_dir(requests)
    request_id = str(uuid.uuid4())
    handle = os.open(requests, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if pending(state):
            raise RotationBusy(BUSY_MESSAGE)
        _write_json(requests / f"{request_id}.json", {"id": request_id, **payload})
    finally:
        os.close(handle)
    return request_id


def pending(state: Path) -> bool:
    requests = Path(state) / REQUESTS
    if not requests.is_dir():
        return False
    return any(is_request_name(entry.name) for entry in requests.iterdir())


def status(state: Path, request_id: str) -> dict:
    """{"state": "queued"}, {"state": "running"}, or the final result. UnknownRequest for anything else."""
    if not isinstance(request_id, str) or not _ID.match(request_id):
        raise UnknownRequest(request_id)
    found = _read_json(Path(state) / RESULTS / f"{request_id}.json")
    if isinstance(found, dict) and found.get("state") == "done":
        return {key: found.get(key) for key in ("state", "ok", "status", "message")}
    if isinstance(found, dict) and found.get("state") == "running":
        return {"state": "running"}
    if (Path(state) / REQUESTS / f"{request_id}.json").is_file():
        return {"state": "queued"}
    raise UnknownRequest(request_id)


def process_next(state: Path, hermes_root: Path, repo: Path, *, apply, in_flight) -> dict | None:
    """Apply the oldest queued request and return its final result. None when nothing can be processed now.

    `apply(names, hermes_root, repo) -> str` applies the written overrides (bootstrap_apply restarts the gateway) and
    raises on failure. `in_flight() -> list[str]` names LLM work a gateway restart would cut; any entry refuses.
    """
    state = Path(state)
    requests, results = state / REQUESTS, state / RESULTS
    if not requests.is_dir():
        return None
    _sweep_temporaries(requests)
    path = _oldest(requests)
    if path is None:
        return None
    request_id = path.stem
    result_path = results / f"{request_id}.json"
    results.mkdir(parents=True, exist_ok=True)
    if not _claim(result_path):
        return _already_claimed(path, result_path)
    try:
        try:
            final = _process(path, state, Path(hermes_root), Path(repo), apply, in_flight)
        except Exception as exc:  # the watcher must record every failure instead of leaving the UI polling
            final = _result(False, 502, f"The rotation failed: {_safe(str(exc)) or type(exc).__name__}")
        _write_json(result_path, final)
    finally:
        _unlink(path)
    return final


# --- one request ----------------------------------------------------------------------------------------------------

def _process(path: Path, state: Path, hermes_root: Path, repo: Path, apply, in_flight) -> dict:
    try:
        raw = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _result(False, 400, "The rotation request could not be read (empty, half-written or not JSON).")
    try:
        request = parse_request(raw)
    except RotationError as exc:
        return _result(False, exc.status, str(exc))
    try:
        declaration = load_spec(repo, apply_overrides=False)
        load_spec(repo)  # an unreadable override file, or one in the legacy place, refuses before anything changes
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return _result(False, 500, _safe(str(exc)) or "hermes/profiles.yaml could not be read")
    names = request["profiles"]
    unknown = [name for name in names if name not in declaration.profiles]
    if unknown:
        return _result(False, 422, "Unknown profile: " + ", ".join(unknown))
    refused = credentials().refusal(request["provider"], names, hermes_root)
    if refused:
        return _result(False, 422, refused)
    busy = [str(item) for item in (in_flight() or [])]
    if busy:
        return _result(False, 409, "Rotate the model after this finishes: " + "; ".join(busy))
    snapshot = snapshot_overrides(state)
    write_overrides(state, declaration, request)
    try:
        message = apply(names, hermes_root, repo)
    except Exception as exc:
        restore_overrides(state, snapshot)
        code = exc.status if isinstance(exc, RotationError) else 502
        return _result(False, code, _safe(str(exc)) or "The gateway was not updated.")
    return _result(True, 200, str(message or "Rotated."))


def parse_request(raw) -> dict:
    """The request's profiles and four binding fields, cleaned as the API schema cleans them. RotationError 400."""
    if not isinstance(raw, dict):
        raise RotationError("The rotation request must be a JSON object.", 400)
    unknown = sorted(str(key) for key in raw if key not in ("id", "profiles", *FIELDS))
    if unknown:
        raise RotationError(f"The rotation request has unknown fields: {', '.join(unknown)}", 400)
    profiles = raw.get("profiles")
    if not isinstance(profiles, list) or not all(isinstance(name, str) for name in profiles):
        raise RotationError("The rotation request's profiles must be a list of profile names.", 400)
    cleaned = list(dict.fromkeys(name.strip() for name in profiles if name.strip()))
    if not cleaned or len(cleaned) > MAX_PROFILES:
        raise RotationError(f"The rotation request's profiles must name 1 to {MAX_PROFILES} profiles.", 400)
    request = {"profiles": cleaned}
    for field in FIELDS:
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > LIMITS[field]:
            raise RotationError(f"The rotation request's {field} must be a non-empty string "
                                f"of at most {LIMITS[field]} characters.", 400)
        request[field] = value.strip()
    return request


# --- the override file ----------------------------------------------------------------------------------------------

def overrides_file(state: Path) -> Path:
    return Path(state) / OVERRIDES_NAME


def read_overrides(state: Path) -> dict:
    path = overrides_file(state)
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{OVERRIDES_NAME} must be a mapping of profile names")
    return data


def write_overrides(state: Path, declaration, request: dict) -> None:
    """Set the binding on the request's profiles only. A binding equal to the declaration drops that entry; an empty
    mapping removes the file."""
    current = read_overrides(state)
    binding = {field: request[field] for field in FIELDS}
    for name in request["profiles"]:
        declared = {field: getattr(declaration.profiles[name], field) for field in FIELDS}
        if binding == declared:
            current.pop(name, None)
        else:
            current[name] = dict(binding)
    path = overrides_file(state)
    if not current:
        _unlink(path)
        return
    _write_bytes(path, (HEADER + yaml.safe_dump(current, sort_keys=True)).encode())


def snapshot_overrides(state: Path) -> bytes | None:
    """The override file's exact bytes, or None when it is absent."""
    path = overrides_file(state)
    return path.read_bytes() if path.is_file() else None


def restore_overrides(state: Path, snapshot: bytes | None) -> None:
    path = overrides_file(state)
    if snapshot is None:
        _unlink(path)
    else:
        _write_bytes(path, snapshot)


# --- the default apply ----------------------------------------------------------------------------------------------

def bootstrap_apply(names: list[str], hermes_root: Path, repo: Path) -> str:
    """bootstrap --apply --only <names>. Restarts the gateway. RotationError 502 when the apply does not succeed."""
    hermes = Path(repo) / "hermes"
    argv = [sys.executable, str(hermes / "bootstrap.py"), "--apply", "--only", *names,
            "--hermes-root", str(hermes_root), "--spec", str(hermes / "profiles.yaml")]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=APPLY_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RotationError(f"The gateway was not updated. {exc}", 502) from exc
    if done.returncode != 0:
        raise RotationError(f"The gateway was not updated. {_tail(done.stdout + done.stderr)}".strip(), 502)
    return f"Rotated {', '.join(names)}. The gateway restarted."


# --- files ----------------------------------------------------------------------------------------------------------

def _result(ok: bool, code: int, message: str) -> dict:
    return {"state": "done", "ok": ok, "status": code, "message": message}


def _oldest(requests: Path) -> Path | None:
    found = []
    for entry in requests.iterdir():
        if entry.name.startswith(".") or not entry.is_file():
            continue
        try:
            found.append((entry.stat().st_mtime_ns, entry.name, entry))
        except FileNotFoundError:
            continue
    return min(found)[2] if found else None


def _claim(result_path: Path) -> bool:
    """Write {"state": "running"} only if no result exists yet: a hard link fails on an existing name, so two
    processors (the host watcher and a backend that owns the gateway) never both apply one request."""
    temporary = _temporary(result_path)
    temporary.write_text(json.dumps({"state": "running"}))
    try:
        os.link(temporary, result_path)
        return True
    except FileExistsError:
        return False
    finally:
        _unlink(temporary)


def _already_claimed(path: Path, result_path: Path) -> dict | None:
    """A result exists for this request. A final one: drop the leftover request. A running one: another process has
    it, unless it is so old that its run was killed, in which case finalise it so the queue drains."""
    found = _read_json(result_path)
    if isinstance(found, dict) and found.get("state") == "done":
        _unlink(path)
        return None
    try:
        age = time.time() - result_path.stat().st_mtime
    except FileNotFoundError:
        return None
    if age < STALE_RUNNING_SECONDS:
        return None
    final = _result(False, 500, "The rotation was interrupted before it finished. Check "
                                "systemctl --user status hermes-gateway, then rotate again.")
    try:
        _write_json(result_path, final)
    finally:
        _unlink(path)
    return final


def _sweep_temporaries(requests: Path) -> None:
    now = time.time()
    for entry in requests.iterdir():
        if entry.name.startswith(".") and entry.name.endswith(".tmp"):
            try:
                if now - entry.stat().st_mtime > STALE_TEMP_SECONDS:
                    entry.unlink()
            except FileNotFoundError:
                continue


def _ensure_shared_dir(path: Path) -> None:
    """The folder exists and anyone may create and delete files in it: the root container writes requests, and the
    host user's watcher deletes them. The bootstrap creates it on the host first, owned by that user."""
    if not path.is_dir():
        path.mkdir(parents=True, exist_ok=True)
    if path.stat().st_mode & 0o777 != 0o777:
        try:
            path.chmod(0o777)
        except PermissionError:
            pass  # owned by someone else, who set its mode; the write below says whether it is usable


def _temporary(path: Path) -> Path:
    return path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = _temporary(path)
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        _unlink(temporary)


def _write_json(path: Path, body: dict) -> None:
    _write_bytes(path, json.dumps(body).encode())


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _safe(text: str) -> str:
    """Drop any line that mentions a secret word; a refusal or bootstrap message names keys, never values."""
    return "\n".join(line for line in (text or "").splitlines()
                     if not any(word in line.lower() for word in _SECRET_WORDS)).strip()


def _tail(text: str) -> str:
    return "\n".join(_safe(text).splitlines()[-20:])
