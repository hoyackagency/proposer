"""Model rotation: the request queue under hermes/state/ and the one code path that applies a request.

Standard library and yaml only, so the host watcher (rotate_request.py) runs it with whatever Python ran the
bootstrap. The backend loads this file by path (llm_roles.open_harness's lookup) and uses the same functions.

    state/requests/<uuid>.json     written by the backend (the container runs as root), one at a time
    state/results/<uuid>.json      written by the host: {"state": "running"}, then the final result
    state/profile-overrides.yaml   written by the host only, after its checks
    state/role-prompt-sizes.json   written by the host (role_prompt_sizes.py output); read for a preset's window check

A request is either one binding for named profiles, or {"preset": <name>}. A preset is resolved here on the host
only (hermes/presets.py over the declaration); the container sends nothing but its name. It is applied as one
rotation over every profile whose override entry changes, so there is one bootstrap and one rollback.

The bootstrap creates state/, requests/ and results/ on the host, owned by the host user, mode 0700; root in the
container ignores the mode. The container mounts state/ read-only and only requests/ writable. Everything the host
reads there is treated as hostile: each folder must be a real directory owned by this user (never a symlink),
requests are opened with O_NOFOLLOW and only as regular files with a uuid name, nothing is ever followed or recursed
into, and result messages carry no request value beyond validated names. Every file is written to a temporary name in
its own folder and renamed, so a reader never sees half a file. A request is deleted once it has a final result,
whatever the outcome, so the path unit's DirectoryNotEmpty= trigger clears.
"""

from __future__ import annotations

import errno
import fcntl
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REQUESTS = "requests"
RESULTS = "results"
OVERRIDES_NAME = "profile-overrides.yaml"
PROMPT_SIZES_NAME = "role-prompt-sizes.json"
FIELDS = ("model", "provider", "base_url", "reasoning_effort")
IN_FLIGHT_PATH = "/api/v1/llm/in-flight"
IN_FLIGHT_TIMEOUT_SECONDS = 10
UNCONFIRMED = "could not confirm nothing is running"
LIMITS = {"model": 200, "provider": 200, "base_url": 500, "reasoning_effort": 50}
# Values a result message may name: a profile and a provider. Anything else in a request is never echoed.
_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_PROFILES = 26
MAX_REQUEST_BYTES = 64 * 1024
# A rotation runs at most two applies (the apply and its rollback). The watcher unit's TimeoutStartSec=1500 is above
# 2 x 600 s plus slack, so systemd never kills a run before it writes the final result.
APPLY_TIMEOUT_SECONDS = 600
# A "running" result older than this, with its request still queued, belongs to a run that was killed. Above the
# unit's TimeoutStartSec=1500.
STALE_RUNNING_SECONDS = 30 * 60
# A temporary file older than this was left by a writer that died before its rename.
STALE_TEMP_SECONDS = 300
# Final results are kept this long for the UI to read, then pruned.
RESULT_KEEP_SECONDS = 7 * 24 * 3600
BUSY_MESSAGE = "a rotation is already pending"
# The sentence the backend refuses with at submit too (app.services.llm_in_flight.BUSY_PREFIX); a test holds them
# equal.
IN_FLIGHT_PREFIX = "Rotate the model after this finishes: "
STATE_MISSING_MESSAGE = "The Hermes state folder is missing; run python hermes/bootstrap.py --apply on the host"
HEADER = (
    "# Model bindings for selected Hermes profiles, written by a model rotation on the Hermes host.\n"
    "# Shipped defaults stay in hermes/profiles.yaml. Rotate from Models & review, or edit this file and run\n"
    "#   python hermes/bootstrap.py --apply --only <profile>...\n"
)
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# fullmatch only: "$" would also accept a name that ends in a newline.
_ID = re.compile(_UUID)
_REQUEST_NAME = re.compile(_UUID + r"\.json")
# Opening a request never follows a symlink, never blocks on a fifo and never makes a device the controlling terminal.
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
_SECRET_WORDS = ("api_key", "token", "bearer", "secret", "password")
_SIBLINGS: dict[str, object] = {}


class RotationBusy(Exception):
    """A request is already queued or running."""


class StateMissing(Exception):
    """state/requests does not exist: the host bootstrap has not created it."""


class UnsafeState(Exception):
    """A state folder is a symlink, not a directory, or not owned by this user. Nothing is read or written there."""


class UnknownRequest(LookupError):
    """No request or result has this id."""


class RotationError(Exception):
    """A rotation was refused or failed. The message is safe to show; `status` is the HTTP-style code."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


class RotationFailed(RotationError):
    """The bootstrap did not apply a rotation. The override file was restored and the previous models re-applied
    (or the re-apply failed too, and the message says so)."""


# --- the sibling modules, loaded by path so neither caller needs hermes/ on sys.path ---------------------------------

def _sibling(name: str):
    if name not in _SIBLINGS:
        spec = importlib.util.spec_from_file_location(f"_proposer_rotation_{name}", HERE / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        # Registered before it runs: a dataclass looks its module up in sys.modules (presets.py has dataclasses).
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _SIBLINGS[name] = module
    return _SIBLINGS[name]


def harness():
    return _sibling("harness")


def credentials():
    return _sibling("credentials")


def presets():
    return _sibling("presets")


def declaration_path(repo: Path) -> Path:
    return Path(repo) / "hermes" / "profiles.yaml"


def load_spec(repo: Path, *, apply_overrides: bool = True):
    """The declaration of the checkout at `repo`, with state/profile-overrides.yaml merged unless told not to."""
    return harness().load(declaration_path(repo), apply_overrides=apply_overrides)


# --- the queue (the backend side) -----------------------------------------------------------------------------------

def is_request_name(name: str) -> bool:
    """A queued request's file name: <uuid>.json. Temporary files start with a dot and end in .tmp."""
    return bool(_REQUEST_NAME.fullmatch(name))


def submit(state: Path, payload: dict) -> str:
    """Queue one rotation as requests/<uuid>.json, written atomically. RotationBusy when one is already queued;
    StateMissing when requests/ does not exist. It never creates a folder or changes a mode: the host bootstrap owns
    them. The check and the write hold an exclusive lock on the requests folder, so two submits admit exactly one.

    The temporary file is dot-named inside requests/ itself: state/ is read-only in the container, and a rename
    across the two bind mounts would fail. The host watcher sweeps one a killed submit leaves behind.
    """
    requests = Path(state) / REQUESTS
    try:
        handle = os.open(requests, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError as exc:
        raise StateMissing(STATE_MISSING_MESSAGE) from exc
    request_id = str(uuid.uuid4())
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if pending(state):
            raise RotationBusy(BUSY_MESSAGE)
        _write_json(requests / f"{request_id}.json", {"id": request_id, **payload})
    finally:
        os.close(handle)
    return request_id


def pending(state: Path) -> bool:
    """Whether a request is queued: a regular file with a request name. A folder, fifo or socket with such a name
    is not a request, so it can never make every submit busy."""
    requests = Path(state) / REQUESTS
    try:
        names = os.listdir(requests)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return any(is_request_name(name) and _is_regular(requests / name) for name in names)


def status(state: Path, request_id: str) -> dict:
    """{"state": "queued"}, {"state": "running"}, or the final result. UnknownRequest for anything else."""
    if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
        raise UnknownRequest(request_id)
    found = _read_json(Path(state) / RESULTS / f"{request_id}.json")
    if isinstance(found, dict) and found.get("state") == "done":
        return {key: found.get(key) for key in ("state", "ok", "status", "message")}
    if isinstance(found, dict) and found.get("state") == "running":
        return {"state": "running"}
    if _is_regular(Path(state) / REQUESTS / f"{request_id}.json"):
        return {"state": "queued"}
    raise UnknownRequest(request_id)


# --- the host side --------------------------------------------------------------------------------------------------

def check_state(state: Path) -> None:
    """UnsafeState unless state/, requests/ and results/ are each a real directory (lstat: not a symlink) owned by
    this process's user. Run before any work, so nothing is read, deleted or written through a planted link."""
    me = os.getuid()
    for folder in (Path(state), Path(state) / REQUESTS, Path(state) / RESULTS):
        try:
            info = os.lstat(folder)
        except FileNotFoundError as exc:
            raise UnsafeState(f"{folder} is missing; run python hermes/bootstrap.py --apply on the host") from exc
        if not stat.S_ISDIR(info.st_mode):
            raise UnsafeState(f"{folder} is not a directory (a symlink or a file); nothing was read or written")
        if info.st_uid != me:
            raise UnsafeState(f"{folder} is owned by uid {info.st_uid}, not {me}; nothing was read or written")


def api_in_flight(api_base: str, *, timeout: float = IN_FLIGHT_TIMEOUT_SECONDS) -> list[str]:
    """The live API's in-flight list (GET /api/v1/llm/in-flight), for `process_next(in_flight=...)` on the host.

    Fails closed: an unreachable API, a non-200 answer or anything but {"in_flight": [str, ...]} is returned as one
    entry saying the check could not be made, so the rotation is refused rather than restarting a busy gateway."""
    url = api_base.rstrip("/") + IN_FLIGHT_PATH
    try:
        request = urllib.request.Request(url, headers=_sibling("api_key").auth_headers())
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return [f"{UNCONFIRMED} (the API answered {response.status})"]
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return [f"{UNCONFIRMED} (the API answered {error.code})"]
    except (OSError, ValueError) as error:
        return [f"{UNCONFIRMED} (the API at {api_base} did not answer: {type(error).__name__})"]
    items = body.get("in_flight") if isinstance(body, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        return [f"{UNCONFIRMED} (the API's answer was not an in-flight list)"]
    return items


def process_next(state: Path, hermes_root: Path, repo: Path, *, apply, in_flight) -> dict | None:
    """Apply the oldest queued request and return its final result. None when nothing can be processed now.
    UnsafeState (before any work) when a state folder is suspect.

    `apply(names, hermes_root, repo) -> str` applies the written overrides (bootstrap_apply restarts the gateway) and
    raises on failure; apply_rotation then restores the override file and calls it again to restore the old models.
    `in_flight() -> list[str]` names LLM work a gateway restart would cut; any entry refuses.
    """
    state = Path(state)
    check_state(state)
    requests, results = state / REQUESTS, state / RESULTS
    _prune_results(results)
    path = _oldest(requests)
    if path is None:
        return None
    result_path = results / path.name
    try:
        claimed = _claim(result_path)
    except OSError as exc:
        _log(f"rotation: could not write {result_path.name}: {exc}")
        final = _result(False, 500, "The rotation could not record its progress on the Hermes host.")
        _finish(result_path, final)
        _unlink_entry(path)
        return final
    if not claimed:
        return _already_claimed(path, result_path)
    final = None
    try:
        try:
            final = _process(path, state, Path(hermes_root), Path(repo), apply, in_flight)
        except Exception as exc:  # the watcher must record every failure instead of leaving the UI polling
            final = _result(False, 502, f"The rotation failed: {_safe(str(exc)) or type(exc).__name__}")
        _finish(result_path, final)
    finally:
        _unlink_entry(path)
    return final


# --- one request ----------------------------------------------------------------------------------------------------

def _process(path: Path, state: Path, hermes_root: Path, repo: Path, apply, in_flight) -> dict:
    try:
        raw = json.loads(_read_regular(path, MAX_REQUEST_BYTES))
    except (OSError, UnicodeDecodeError, ValueError):
        return _result(False, 400, "The rotation request could not be read (empty, half-written or not JSON).")
    try:
        request = parse_request(raw)
    except RotationError as exc:
        return _result(False, exc.status, str(exc))
    overrides = overrides_file(state)
    if not _absent_or_own_regular(overrides):
        return _result(False, 500, f"state/{OVERRIDES_NAME} is not a regular file owned by the Hermes host user; "
                                   "remove it, then rotate again.")
    try:
        declaration = load_spec(repo, apply_overrides=False)
        load_spec(repo)  # an unreadable override file, or one in the legacy place, refuses before anything changes
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return _result(False, 500, _safe(str(exc)) or "hermes/profiles.yaml could not be read")
    success = None
    if "preset" in request:
        try:
            request, success = _preset_request(state, hermes_root, repo, declaration, request["preset"])
        except RotationError as exc:
            return _result(False, exc.status, str(exc))
        if request is None:
            return _result(True, 200, success)
    else:
        refused = _binding_refusal(declaration, request, hermes_root)
        if refused:
            return _result(False, 422, refused)
    busy = [str(item) for item in (in_flight() or [])]
    if busy:
        return _result(False, 409, in_flight_message(busy))
    try:
        message = apply_rotation(state, hermes_root, repo, request, run_bootstrap=apply, declaration=declaration)
    except RotationFailed as exc:
        return _result(False, exc.status, str(exc))
    return _result(True, 200, success or str(message or "Rotated."))


def _binding_refusal(declaration, request: dict, hermes_root: Path) -> str | None:
    names = request["profiles"]
    unknown = [name for name in names if name not in declaration.profiles]
    if unknown:
        return "Unknown profile: " + ", ".join(unknown)
    # The backend checked these at submit; the request file sat in a folder the container can write, so check again.
    refused = harness().rotation_refusal(declaration, names, request["provider"], request["base_url"],
                                         request["model"])
    if refused:
        return refused
    return credentials().refusal(request["provider"], names, hermes_root)


def _preset_request(state: Path, hermes_root: Path, repo: Path, declaration, name: str) -> tuple[dict | None, str]:
    """(the rotation request for apply_rotation, its success message), or (None, the message) when the preset is
    already in place. RotationError for an unknown preset or a refusal; nothing is written before it returns.

    The request binds every declared profile to the preset's resolution, so a custom override on any profile is
    removed; the message lists those. `profiles` is the profiles whose override entry changes: the bootstrap's
    --only list."""
    module = presets()
    try:
        known = module.load_presets(repo)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise RotationError(_safe(str(exc)) or "hermes/presets.yaml could not be read", 500) from exc
    preset = known.get(name)
    if preset is None:
        raise RotationError("unknown preset", 400)
    bindings = module.resolve(preset, declaration)
    current = read_overrides(state)
    _planned, changed = _plan_overrides(current, declaration, bindings)
    if not changed:
        return None, f"{preset.label} is already active; nothing changed"
    # Only the profiles this preset moves are checked, and a profile returning to its declaration never is: an
    # unchanged profile, or the declaration itself, cannot make a preset unsafe to apply.
    moving = {profile: bindings[profile] for profile in changed
              if {field: bindings[profile][field] for field in FIELDS}
              != {field: getattr(declaration.profiles[profile], field) for field in FIELDS}}
    refused = moving and module.window_refusal(
        moving, dict(declaration.verified_models), _prompt_sizes(state),
        declared={profile: spec.model for profile, spec in declaration.profiles.items()})
    if refused:
        raise RotationError(refused, 422)
    groups: dict[tuple[str, str, str], list[str]] = {}
    for profile in changed:
        fields = bindings[profile]
        groups.setdefault((fields["provider"], fields["base_url"], fields["model"]), []).append(profile)
    for (provider, base_url, model), names in groups.items():
        refused = harness().rotation_refusal(declaration, names, provider, base_url, model)
        if refused:
            raise RotationError(refused, 422)
    by_provider: dict[str, list[str]] = {}
    for profile in changed:
        by_provider.setdefault(bindings[profile]["provider"], []).append(profile)
    for provider, names in by_provider.items():
        refused = credentials().refusal(provider, names, hermes_root)
        if refused:
            raise RotationError(refused, 422)
    # A custom override is an entry no preset would write for that profile.
    resolved = [module.resolve(other, declaration) for other in known.values()]
    custom = [profile for profile in changed
              if profile in current and not any(current[profile] == want[profile] for want in resolved)]
    count = len(changed)
    message = f"{preset.label} applied: {count} profile{'' if count == 1 else 's'} changed"
    if custom:
        message += "; removed custom binding on " + ", ".join(custom)
    return {"profiles": changed, "bindings": bindings}, message


def _prompt_sizes(state: Path) -> dict[str, int]:
    """state/role-prompt-sizes.json as {profile: largest prompt tokens}; {} when absent. Opened without following a
    symlink; anything but a regular file holding that mapping is a RotationError 500."""
    path = Path(state) / PROMPT_SIZES_NAME
    try:
        os.lstat(path)
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(_read_regular(path, MAX_REQUEST_BYTES))
    except (OSError, UnicodeDecodeError, ValueError):
        data = None
    if not isinstance(data, dict) or not all(isinstance(key, str) and type(value) is int and value >= 0
                                             for key, value in data.items()):
        raise RotationError(f"state/{PROMPT_SIZES_NAME} is not a readable JSON mapping of profile to prompt tokens; "
                            "fix or remove it, then apply the preset again.", 500)
    return data


def in_flight_message(items: list[str]) -> str:
    return IN_FLIGHT_PREFIX + "; ".join(items)


def apply_rotation(state: Path, hermes_root: Path, repo: Path, request: dict, *, run_bootstrap,
                   declaration=None) -> str:
    """All or nothing: snapshot the override file (or note it is absent), write the request's overrides (a preset
    request's "bindings" through write_overrides_many, otherwise its one binding), then
    `run_bootstrap(names, hermes_root, repo)` (bootstrap --apply --only <names>). On an exception (a non-zero exit, a
    timeout, anything else) the snapshot is restored byte for byte, the same bootstrap runs again to put the previous
    models back, and RotationFailed is raised; its message names the step that failed. A write that fails before any
    bootstrap ran is only restored, never re-applied. Returns the bootstrap's message on success."""
    declaration = declaration if declaration is not None else load_spec(repo, apply_overrides=False)
    names = request["profiles"]
    snapshot = snapshot_overrides(state)
    try:
        if "bindings" in request:
            write_overrides_many(state, declaration, request["bindings"])
        else:
            write_overrides(state, declaration, request)
    except Exception as exc:
        _restore_quietly(state, snapshot)
        raise RotationFailed(f"Rotation failed: the override file could not be written ({_reason(exc)}); "
                             "nothing was applied", 500) from exc
    try:
        return run_bootstrap(names, hermes_root, repo)
    except Exception as exc:
        failure = exc
    reason = _reason(failure)
    code = failure.status if isinstance(failure, RotationError) else 502
    try:
        restore_overrides(state, snapshot)
    except Exception as exc:
        _log(f"rotation: the override file could not be restored: {_reason(exc)}")
        raise RotationFailed(
            f"Rotation failed and the override file could not be restored ({_reason(exc)}): remove the "
            f"{', '.join(names)} entries from hermes/state/{OVERRIDES_NAME}, then run hermes/bootstrap.py --apply "
            "from the main checkout", code) from failure
    try:
        run_bootstrap(names, hermes_root, repo)
    except Exception as exc:
        _log(f"rotation: the rollback apply failed: {_reason(exc)}")
        raise RotationFailed(f"Rotation failed and the rollback also failed: {reason}; the re-apply failed: "
                             f"{_reason(exc)}; run hermes/bootstrap.py --apply from the main checkout",
                             code) from failure
    raise RotationFailed(f"Rotation failed and was rolled back: {reason}", code) from failure


def _restore_quietly(state: Path, snapshot: bytes | None) -> None:
    try:
        restore_overrides(state, snapshot)
    except Exception as exc:
        _log(f"rotation: the override file could not be restored: {_reason(exc)}")


def parse_request(raw) -> dict:
    """The request's profiles and four binding fields, cleaned as the API schema cleans them; or {"preset": name}
    for a preset request. RotationError 400.

    Messages name the schema's own fields, never a key or a value from the request. Profile names and the provider
    must be plain names, since a refusal names them."""
    if not isinstance(raw, dict):
        raise RotationError("The rotation request must be a JSON object.", 400)
    if "preset" in raw:
        return _parse_preset(raw)
    if any(key not in ("id", "profiles", *FIELDS) for key in raw):
        raise RotationError("The rotation request has fields that are not allowed.", 400)
    profiles = raw.get("profiles")
    if not isinstance(profiles, list) or not all(isinstance(name, str) for name in profiles):
        raise RotationError("The rotation request's profiles must be a list of profile names.", 400)
    cleaned = list(dict.fromkeys(name.strip() for name in profiles if name.strip()))
    if not cleaned or len(cleaned) > MAX_PROFILES:
        raise RotationError(f"The rotation request's profiles must name 1 to {MAX_PROFILES} profiles.", 400)
    if not all(_SAFE_NAME.match(name) for name in cleaned):
        raise RotationError("The rotation request's profiles must be profile names (a-z, 0-9, '.', '_', '-').", 400)
    request = {"profiles": cleaned}
    for field in FIELDS:
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > LIMITS[field]:
            raise RotationError(f"The rotation request's {field} must be a non-empty string "
                                f"of at most {LIMITS[field]} characters.", 400)
        request[field] = value.strip()
    if not _SAFE_NAME.match(request["provider"]):
        raise RotationError("The rotation request's provider must be a provider name (a-z, 0-9, '.', '_', '-').", 400)
    return request


def _parse_preset(raw: dict) -> dict:
    """{"id", "preset"} only: a preset name never travels with a binding, and the name must be a plain name."""
    extra = [key for key in raw if key not in ("id", "preset")]
    if any(key in ("profiles", *FIELDS) for key in extra):
        raise RotationError("The rotation request cannot carry both a preset and binding fields.", 400)
    if extra:
        raise RotationError("The rotation request has fields that are not allowed.", 400)
    name = raw.get("preset")
    if not isinstance(name, str) or not _SAFE_NAME.fullmatch(name):
        raise RotationError("The rotation request's preset must be a preset name (a-z, 0-9, '.', '_', '-').", 400)
    return {"preset": name}


# --- the override file ----------------------------------------------------------------------------------------------

def overrides_file(state: Path) -> Path:
    return Path(state) / OVERRIDES_NAME


def read_overrides(state: Path) -> dict:
    path = overrides_file(state)
    if not _is_regular(path):
        return {}
    data = yaml.safe_load(_read_regular(path)) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{OVERRIDES_NAME} must be a mapping of profile names")
    return data


def write_overrides(state: Path, declaration, request: dict) -> None:
    """Set the binding on the request's profiles only. A queue base_url becomes each profile's own queue URL
    (harness.profile_base_urls), so profiles rotated together never share one profile's /p/<profile> path. A binding
    equal to the declaration drops that entry; an empty mapping removes the file."""
    binding = {field: request[field] for field in FIELDS}
    urls = harness().profile_base_urls(declaration, request["profiles"], request["base_url"])
    write_overrides_many(state, declaration,
                         {name: {**binding, "base_url": urls[name]} for name in request["profiles"]})


def write_overrides_many(state: Path, declaration, bindings: dict[str, dict]) -> list[str]:
    """Set each named profile's binding; profiles not named are left as they are. A binding equal to the declaration
    drops that entry; an empty mapping removes the file. Returns the profiles whose entry was added, changed or
    removed, in the order given."""
    planned, changed = _plan_overrides(read_overrides(state), declaration, bindings)
    path = overrides_file(state)
    if not planned:
        _unlink_entry(path)
    else:
        _write_bytes(path, (HEADER + yaml.safe_dump(planned, sort_keys=True)).encode())
    return changed


def _plan_overrides(current: dict, declaration, bindings: dict[str, dict]) -> tuple[dict, list[str]]:
    """(the override mapping after setting `bindings`, the profiles whose entry changes). Writes nothing."""
    planned = dict(current)
    changed = []
    for name, fields in bindings.items():
        binding = {field: fields[field] for field in FIELDS}
        declared = {field: getattr(declaration.profiles[name], field) for field in FIELDS}
        if binding == declared:
            if name in planned:
                del planned[name]
                changed.append(name)
        elif planned.get(name) != binding:
            planned[name] = binding
            changed.append(name)
    return planned, changed


def snapshot_overrides(state: Path) -> bytes | None:
    """The override file's exact bytes, or None when it is absent. Never through a symlink."""
    path = overrides_file(state)
    return _read_regular(path) if _is_regular(path) else None


def restore_overrides(state: Path, snapshot: bytes | None) -> None:
    path = overrides_file(state)
    if snapshot is None:
        _unlink_entry(path)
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

def _reason(exc: BaseException) -> str:
    return _safe(str(exc)) or type(exc).__name__


def _result(ok: bool, code: int, message: str) -> dict:
    return {"state": "done", "ok": ok, "status": code, "message": message}


def _oldest(requests: Path) -> Path | None:
    """The oldest regular <uuid>.json in requests/. Everything else is left unread: a young temporary file is a
    submit in progress; any other regular file or symlink entry is unlinked (never followed); a directory, fifo,
    socket or device is left in place, never opened or recursed into, and named in one log line per run."""
    found, left = [], []
    now = time.time()
    with os.scandir(requests) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and _REQUEST_NAME.fullmatch(entry.name):
                found.append((info.st_mtime_ns, entry.name))
                continue
            temporary = entry.name.startswith(".") and entry.name.endswith(".tmp")
            if temporary and stat.S_ISREG(info.st_mode) and now - info.st_mtime <= STALE_TEMP_SECONDS:
                continue
            if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                _log(f"rotation: removed {entry.name!r} from requests/ (not a request)")
                _unlink_entry(requests / entry.name)
            else:
                left.append(entry.name)
    if left:
        _log("rotation: left in requests/ (not regular files, never opened): "
             + ", ".join(repr(name) for name in sorted(left)))
    return requests / min(found)[1] if found else None


def _claim(result_path: Path) -> bool:
    """Write {"state": "running"} only if no result exists yet: a hard link fails on an existing name, so two
    processors (the host watcher and a backend that owns the gateway) never both apply one request."""
    temporary = _temporary(result_path)
    _create(temporary, json.dumps({"state": "running"}).encode())
    try:
        os.link(temporary, result_path, follow_symlinks=False)
        return True
    except FileExistsError:
        return False
    finally:
        _unlink_entry(temporary)


def _already_claimed(path: Path, result_path: Path) -> dict | None:
    """A result exists for this request. A final one: drop the leftover request. A running one: another process has
    it, unless it is so old that its run was killed, in which case finalise it so the queue drains. A result entry
    that is not a regular file was not written here: it is unlinked, and the request is retried on the next run."""
    if not _is_regular(result_path):
        _unlink_entry(result_path)
        return None
    found = _read_json(result_path)
    if isinstance(found, dict) and found.get("state") == "done":
        _unlink_entry(path)
        return None
    try:
        age = time.time() - os.lstat(result_path).st_mtime
    except FileNotFoundError:
        return None
    if age < STALE_RUNNING_SECONDS:
        return None
    final = _result(False, 500, "The rotation was interrupted before it finished. Check "
                                "systemctl --user status hermes-gateway, then rotate again.")
    try:
        _finish(result_path, final)
    finally:
        _unlink_entry(path)
    return final


def _finish(result_path: Path, final: dict) -> None:
    """Write the final result; if that fails, try a short terminal one; if that fails too, log it."""
    try:
        _write_json(result_path, final)
        return
    except OSError as exc:
        _log(f"rotation: could not write the result {result_path.name}: {exc}")
    try:
        _write_json(result_path, _result(False, 500, "The rotation result could not be written on the Hermes host."))
    except OSError as exc:
        _log(f"rotation: could not write a fallback result {result_path.name}: {exc}")


def _prune_results(results: Path) -> None:
    now = time.time()
    with os.scandir(results) as entries:
        for entry in entries:
            if not _REQUEST_NAME.fullmatch(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and now - info.st_mtime > RESULT_KEEP_SECONDS:
                _unlink_entry(results / entry.name)


def _is_regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _absent_or_own_regular(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return True
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()


def _read_regular(path: Path, limit: int | None = None) -> bytes:
    """The bytes of a regular file, opened without following a symlink (ELOOP raises OSError), without blocking on a
    fifo and without taking a terminal; anything but a regular file is refused before a byte is read."""
    handle = os.open(path, _READ_FLAGS)
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        with os.fdopen(handle, "rb", closefd=False) as stream:
            data = stream.read(limit + 1) if limit else stream.read()
    finally:
        os.close(handle)
    if limit and len(data) > limit:
        raise ValueError("too large")
    return data


def _temporary(path: Path) -> Path:
    return path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")


def _create(path: Path, data: bytes) -> None:
    """A new file, never through an existing name or a symlink."""
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(handle, "wb") as stream:
        stream.write(data)


def _write_bytes(path: Path, data: bytes) -> None:
    """Atomic: a fresh temporary file beside `path`, renamed over it (a rename replaces a symlink entry, never its
    target)."""
    temporary = _temporary(path)
    try:
        _create(temporary, data)
        os.replace(temporary, path)
    finally:
        _unlink_entry(temporary)


def _write_json(path: Path, body: dict) -> None:
    _write_bytes(path, json.dumps(body).encode())


def _read_json(path: Path):
    try:
        return json.loads(_read_regular(path, MAX_REQUEST_BYTES))
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _unlink_entry(path: Path) -> None:
    """Remove the directory entry itself (a symlink is removed, its target untouched)."""
    try:
        os.unlink(path)
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        pass


def _log(message: str) -> None:
    print(message, file=sys.stderr)


def _safe(text: str) -> str:
    """Drop any line that mentions a secret word; a refusal or bootstrap message names keys, never values."""
    return "\n".join(line for line in (text or "").splitlines()
                     if not any(word in line.lower() for word in _SECRET_WORDS)).strip()


def _tail(text: str) -> str:
    return "\n".join(_safe(text).splitlines()[-20:])
