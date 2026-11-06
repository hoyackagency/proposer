"""Per-profile Hermes model bindings.

Shipped defaults stay in hermes/profiles.yaml. The Models screen writes hermes/profile-overrides.yaml for the
profiles the operator selected. Bootstrap on the Hermes host applies those profiles. This module does not restart
the gateway.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from app.schemas.model_bindings import SaveBindings
from app.services import hermes_client, llm_roles

JOB_LABELS = (
    ("estimator", "Estimate"),
    ("pricing", "Price"),
    ("writer", "Write"),
    ("sizer", "Planning size"),
    ("gov", "Gov"),
    ("revision", "Revise"),
    ("auditor", "Audit"),
    ("layout", "Layout"),
    ("art", "Art direction"),
    ("judge", "Cover judge"),
)
FAMILY_ORDER = ("sol", "astra", "deepseek", "grok")
LENS_ORDER = ("ceo", "cfo", "coo", "cto")
FAMILY_LABELS = {"sol": "Sol", "astra": "Astra", "deepseek": "DeepSeek", "grok": "Grok"}
FIELDS = ("model", "provider", "base_url", "reasoning_effort")
HEADER = (
    "# Model bindings for selected Hermes profiles. Shipped defaults stay in profiles.yaml.\n"
    "# Apply on the Hermes host, with no review running:\n"
    "#   python hermes/bootstrap.py --check --only <profile>...\n"
    "#   python hermes/bootstrap.py --apply --only <profile>...\n"
)


class BindingsError(Exception):
    """The override file cannot be read or written. The message is safe to show."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def apply_command(names: list[str]) -> str:
    """The host commands that check and apply exactly these profiles. Empty when there is nothing to apply."""
    if not names:
        return ""
    listed = " ".join(names)
    return (
        f"python hermes/bootstrap.py --check --only {listed}\n"
        f"python hermes/bootstrap.py --apply --only {listed}"
    )


def _directory() -> Path:
    _harness, directory = llm_roles.open_harness()
    if directory is None:
        raise BindingsError("hermes/profiles.yaml was not found")
    return directory


def _loads(directory: Path):
    harness, _default = llm_roles.open_harness()
    if harness is None:
        raise BindingsError("hermes/profiles.yaml was not found")
    try:
        declaration = harness.load(directory / "profiles.yaml", apply_overrides=False)
        merged = harness.load(directory / "profiles.yaml")
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise BindingsError(str(exc) or "profile-overrides.yaml could not be read") from exc
    return declaration, merged


def _fields(profile) -> dict[str, str]:
    return {field: getattr(profile, field) for field in FIELDS}


def _override_entry(raw: dict, name: str) -> dict[str, str] | None:
    entry = raw.get(name)
    if not isinstance(entry, dict):
        return None
    values = {field: entry[field] for field in FIELDS if isinstance(entry.get(field), str) and entry[field].strip()}
    return values or None


def _read_override_file(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise BindingsError(str(exc) or "profile-overrides.yaml could not be read") from exc
    if not isinstance(data, dict):
        raise BindingsError("profile-overrides.yaml must be a mapping of profile names")
    return data


def list_bindings(directory: Path | None = None) -> dict:
    """Every writing job and every review seat, with the declaration, the override, and the manifest model."""
    directory = directory or _directory()
    declaration, merged = _loads(directory)
    raw = _read_override_file(directory / "profile-overrides.yaml")
    rows = []
    for role, label in JOB_LABELS:
        name = next(profile.name for profile in declaration.profiles.values() if role in profile.roles)
        rows.append(_row(name, "writing", label, role, None, None, declaration, merged, raw))
    for family in FAMILY_ORDER:
        for lens in LENS_ORDER:
            name = f"adversary-{lens}-{family}"
            job = f"{lens.upper()} · {FAMILY_LABELS[family]}"
            rows.append(_row(name, "panel", job, None, lens, family, declaration, merged, raw))
    names = [row["name"] for row in rows if row["override"]]
    return {"profiles": rows, "override_names": names, "apply_command": apply_command(names)}


def _row(name, section, job, role, lens, family, declaration, merged, raw) -> dict:
    declared = declaration.profiles[name]
    effective = merged.profiles[name]
    record = hermes_client.manifest_profile(name)
    manifest_model = record.get("model") if isinstance(record, dict) else None
    manifest_effort = record.get("reasoning_effort") if isinstance(record, dict) else None
    return {
        "name": name,
        "section": section,
        "job": job,
        "role": role,
        "lens": lens,
        "family": family,
        "declared": _fields(declared),
        "override": _override_entry(raw, name),
        "effective": _fields(effective),
        "manifest_model": manifest_model if isinstance(manifest_model, str) and manifest_model.strip() else None,
        "manifest_reasoning_effort": manifest_effort if isinstance(manifest_effort, str) and manifest_effort.strip() else None,
    }


def save_bindings(payload: SaveBindings, directory: Path | None = None) -> dict:
    """Write the binding onto the named profiles only. A binding equal to the declaration drops that override."""
    directory = directory or _directory()
    declaration, _merged = _loads(directory)
    unknown = [name for name in payload.profiles if name not in declaration.profiles]
    if unknown:
        raise BindingsError("Unknown profile: " + ", ".join(unknown))
    path = directory / "profile-overrides.yaml"
    current = _read_override_file(path)
    binding = {field: getattr(payload, field) for field in FIELDS}
    for name in payload.profiles:
        declared = _fields(declaration.profiles[name])
        if binding == declared:
            current.pop(name, None)
        else:
            current[name] = dict(binding)
    _write(path, current)
    result = list_bindings(directory)
    result["saved_command"] = apply_command(list(payload.profiles))
    return result


def _write(path: Path, current: dict) -> None:
    try:
        if not current:
            if path.is_file():
                path.unlink()
            return
        text = HEADER + yaml.safe_dump(current, sort_keys=True)
        temporary = path.with_suffix(".yaml.tmp")
        temporary.write_text(text)
        temporary.replace(path)
    except OSError as exc:
        raise BindingsError(
            "Cannot write hermes/profile-overrides.yaml. The backend needs the hermes directory mounted writable.",
            status=503,
        ) from exc


