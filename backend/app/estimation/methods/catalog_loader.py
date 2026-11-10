"""Method catalogs for mixed-method estimating (Phase 2): coverage taxonomy, benchmark cohorts,
size-unit conversions and method policy.

The four YAML files live beside this module, never in the constants registry, and a run archives
them under ``manifest["method_files"]``. The loader is as strict as the constants registry:
unknown or missing keys raise, numeric fields are quoted strings (a float or int is refused), and
every key an ``includes`` or lane list names must exist in the coverage taxonomy. A Phase 2 archive
may omit both cohort AI-inclusion keys, which then receive their documented unknown defaults. Constant ids a
cohort or conversion names are resolved against the registry by the caller (tests, the engine).
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from typing import Any, Iterable, Literal

import yaml

from app.estimation.policy.loader import Decision, _decision
from app.estimation.registry import RegistryError

CATALOG_FILES = ("coverage.yaml", "cohorts.yaml", "conversions.yaml", "policy.yaml")
KEY_CLASSES = ("functional", "nfr", "delivery", "ai_oversight")
EVIDENCE_STATUSES = ("measured", "published", "inferred", "judgment")
DEVELOPMENT_TYPES = ("new_development", "enhancement")
_COHORT_KEYS = {
    "cohort_id", "source", "source_id", "constants_prefix", "size_unit", "min_constant", "min_inclusive",
    "max_constant", "max_inclusive", "development_type", "effort_level", "includes", "selectable",
    "not_selectable_reason", "priority", "ai_inclusion", "ai_inclusion_basis",
}
_COHORT_AI_KEYS = {"ai_inclusion", "ai_inclusion_basis"}
_BOOL_KEYS = ("min_inclusive", "max_inclusive", "selectable")


class CatalogError(ValueError):
    """A method catalog file breaks its contract; never fall back to a guess."""


@dataclass(frozen=True)
class CoverageKey:
    key: str
    cls: str
    label: str


@dataclass(frozen=True)
class Lane:
    name: str
    required: tuple[str, ...]


@dataclass(frozen=True)
class Cohort:
    cohort_id: str
    source: str
    constants_prefix: str | None
    size_unit: str
    min_constant: str
    min_inclusive: bool
    max_constant: str
    max_inclusive: bool
    development_type: str
    effort_level: str
    includes: tuple[str, ...]
    selectable: bool
    not_selectable_reason: str | None
    priority: int
    source_id: str
    ai_inclusion: Literal["included", "excluded", "unknown"] = "unknown"
    ai_inclusion_basis: str = "not assessed"


@dataclass(frozen=True)
class Conversion:
    from_unit: str
    to_unit: str
    factor_constant: str
    evidence_status: str
    note: str


@dataclass(frozen=True)
class MethodPolicy:
    version: str
    decisions: dict[str, Decision]


@dataclass(frozen=True)
class MethodCatalog:
    version: str
    keys: dict[str, CoverageKey]
    lanes: dict[str, Lane]
    cohorts: tuple[Cohort, ...]
    conversions: dict[tuple[str, str], Conversion]
    policy: MethodPolicy


def catalog_paths() -> list[Any]:
    folder = resources.files("app.estimation.methods").joinpath("catalog")
    return sorted((p for p in folder.iterdir() if p.name.endswith(".yaml")), key=lambda p: p.name)


def _text(value: Any, label: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{label}: must be a non-empty string, got {type(value).__name__} {value!r}")
    return value


def _entry(entry: Any, allowed: set[str], origin: str, required: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise CatalogError(f"{origin}: every entry must be a mapping")
    unknown = sorted(set(entry) - allowed)
    if unknown:
        raise CatalogError(f"{origin}: unknown keys {', '.join(map(str, unknown))}")
    missing = sorted((required if required is not None else allowed) - set(entry))
    if missing:
        raise CatalogError(f"{origin}: missing keys {', '.join(missing)}")
    return entry


def _load_yaml(files: dict[str, Any], name: str, top_keys: set[str]) -> dict[str, Any]:
    if name not in files:
        raise CatalogError(f"catalog file {name} is missing")
    try:
        data = yaml.safe_load(files[name].read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise CatalogError(f"{name}: not valid YAML: {exc}") from exc
    if not isinstance(data, dict) or set(data) != top_keys:
        raise CatalogError(f"{name}: expected a mapping with exactly {', '.join(sorted(top_keys))}")
    _text(data["version"], f"{name}: version")
    return data


def _coverage(data: dict[str, Any]) -> tuple[dict[str, CoverageKey], dict[str, Lane]]:
    origin = "coverage.yaml"
    keys: dict[str, CoverageKey] = {}
    if not isinstance(data["keys"], list):
        raise CatalogError(f"{origin}: keys must be a list")
    for raw in data["keys"]:
        entry = _entry(raw, {"key", "class", "label"}, f"{origin} key")
        key = _text(entry["key"], f"{origin}: key")
        cls = entry["class"]
        if cls not in KEY_CLASSES:
            raise CatalogError(f"{origin}: key {key}: unknown class {cls!r}")
        if not key.startswith(f"{cls}."):
            raise CatalogError(f"{origin}: key {key} must start with its class {cls!r}")
        if key in keys:
            raise CatalogError(f"{origin}: duplicate key {key}")
        keys[key] = CoverageKey(key=key, cls=cls, label=_text(entry["label"], f"{origin}: {key} label"))
    lanes: dict[str, Lane] = {}
    if not isinstance(data["lanes"], list):
        raise CatalogError(f"{origin}: lanes must be a list")
    for raw in data["lanes"]:
        entry = _entry(raw, {"name", "required"}, f"{origin} lane")
        name = _text(entry["name"], f"{origin}: lane name")
        required = entry["required"]
        if not isinstance(required, list) or not all(isinstance(k, str) for k in required):
            raise CatalogError(f"{origin}: lane {name}: required must be a list of keys")
        unknown = [k for k in required if k not in keys]
        if unknown:
            raise CatalogError(f"{origin}: lane {name} requires unknown keys {', '.join(unknown)}")
        if name in lanes:
            raise CatalogError(f"{origin}: duplicate lane {name}")
        lanes[name] = Lane(name=name, required=tuple(required))
    return keys, lanes


def _expand(includes: Any, keys: dict[str, CoverageKey], label: str) -> tuple[str, ...]:
    if not isinstance(includes, list) or not all(isinstance(i, str) for i in includes):
        raise CatalogError(f"{label}: includes must be a list of coverage keys")
    out: list[str] = []
    for item in includes:
        if item.endswith(".*"):
            expanded = [k for k, v in keys.items() if v.cls == item[:-2]]
            if not expanded:
                raise CatalogError(f"{label}: includes {item} matches no coverage key")
        elif item in keys:
            expanded = [item]
        else:
            raise CatalogError(f"{label}: includes unknown coverage key {item}")
        out.extend(k for k in expanded if k not in out)
    return tuple(out)


def _cohorts(data: dict[str, Any], keys: dict[str, CoverageKey]) -> tuple[Cohort, ...]:
    if not isinstance(data["cohorts"], list):
        raise CatalogError("cohorts.yaml: cohorts must be a list")
    cohorts: list[Cohort] = []
    for raw in data["cohorts"]:
        entry = _entry(raw, _COHORT_KEYS, "cohorts.yaml cohort", required=_COHORT_KEYS - _COHORT_AI_KEYS)
        present_ai_keys = _COHORT_AI_KEYS & set(entry)
        if len(present_ai_keys) == 1:
            raise CatalogError("cohorts.yaml cohort: ai_inclusion and ai_inclusion_basis must appear together")
        cid = _text(entry["cohort_id"], "cohorts.yaml: cohort_id")
        label = f"cohorts.yaml: cohort {cid}"
        if any(c.cohort_id == cid for c in cohorts):
            raise CatalogError(f"{label}: duplicate cohort_id")
        for key in _BOOL_KEYS:
            if not isinstance(entry[key], bool):
                raise CatalogError(f"{label}: {key} must be true or false")
        priority = entry["priority"]
        if not isinstance(priority, str) or not priority.isdigit():
            raise CatalogError(f"{label}: priority must be a quoted whole number, got {priority!r}")
        if entry["development_type"] not in DEVELOPMENT_TYPES:
            raise CatalogError(f"{label}: unknown development_type {entry['development_type']!r}")
        ai_inclusion = entry.get("ai_inclusion", "unknown")
        if ai_inclusion not in ("included", "excluded", "unknown"):
            raise CatalogError(f"{label}: unknown ai_inclusion {ai_inclusion!r}")
        reason = _text(entry["not_selectable_reason"], f"{label}: not_selectable_reason", allow_none=True)
        if entry["selectable"] == (reason is not None):
            raise CatalogError(f"{label}: a cohort has a not_selectable_reason exactly when it is not selectable")
        cohorts.append(Cohort(
            cohort_id=cid,
            source=_text(entry["source"], f"{label}: source"),
            constants_prefix=_text(entry["constants_prefix"], f"{label}: constants_prefix", allow_none=True),
            size_unit=_text(entry["size_unit"], f"{label}: size_unit"),
            min_constant=_text(entry["min_constant"], f"{label}: min_constant"),
            min_inclusive=entry["min_inclusive"],
            max_constant=_text(entry["max_constant"], f"{label}: max_constant"),
            max_inclusive=entry["max_inclusive"],
            development_type=entry["development_type"],
            effort_level=_text(entry["effort_level"], f"{label}: effort_level"),
            includes=_expand(entry["includes"], keys, label),
            selectable=entry["selectable"],
            not_selectable_reason=reason,
            priority=int(priority),
            source_id=_text(entry["source_id"], f"{label}: source_id"),
            ai_inclusion=ai_inclusion,
            ai_inclusion_basis=_text(entry.get("ai_inclusion_basis", "not assessed"), f"{label}: ai_inclusion_basis"),
        ))
    return tuple(cohorts)


def _conversions(data: dict[str, Any]) -> dict[tuple[str, str], Conversion]:
    if not isinstance(data["conversions"], list):
        raise CatalogError("conversions.yaml: conversions must be a list")
    out: dict[tuple[str, str], Conversion] = {}
    for raw in data["conversions"]:
        entry = _entry(raw, {"from", "to", "factor_constant", "evidence_status", "note"}, "conversions.yaml entry")
        pair = (_text(entry["from"], "conversions.yaml: from"), _text(entry["to"], "conversions.yaml: to"))
        if pair[0] == pair[1]:
            raise CatalogError(f"conversions.yaml: {pair[0]} to {pair[1]} is the identity and needs no entry")
        if pair in out:
            raise CatalogError(f"conversions.yaml: duplicate conversion {pair[0]} to {pair[1]}")
        if entry["evidence_status"] not in EVIDENCE_STATUSES:
            raise CatalogError(f"conversions.yaml: unknown evidence_status {entry['evidence_status']!r}")
        out[pair] = Conversion(
            from_unit=pair[0], to_unit=pair[1],
            factor_constant=_text(entry["factor_constant"], "conversions.yaml: factor_constant"),
            evidence_status=entry["evidence_status"], note=_text(entry["note"], "conversions.yaml: note"),
        )
    return out


def _policy(data: dict[str, Any]) -> MethodPolicy:
    if not isinstance(data["decisions"], list):
        raise CatalogError("policy.yaml: decisions must be a list")
    decisions: dict[str, Decision] = {}
    for raw in data["decisions"]:
        try:
            decision = _decision(raw, "policy.yaml")
        except RegistryError as exc:
            raise CatalogError(str(exc)) from exc
        if decision.id in decisions:
            raise CatalogError(f"policy.yaml: duplicate decision {decision.id}")
        decisions[decision.id] = decision
    return MethodPolicy(version=data["version"], decisions=decisions)


def load_catalog(paths: Iterable[Any] | None = None) -> MethodCatalog:
    files = {p.name: p for p in (catalog_paths() if paths is None else paths)}
    unexpected = sorted(set(files) - set(CATALOG_FILES))
    if unexpected:
        raise CatalogError(f"unexpected catalog files {', '.join(unexpected)}")
    coverage = _load_yaml(files, "coverage.yaml", {"version", "keys", "lanes"})
    cohorts = _load_yaml(files, "cohorts.yaml", {"version", "cohorts"})
    conversions = _load_yaml(files, "conversions.yaml", {"version", "conversions"})
    policy = _load_yaml(files, "policy.yaml", {"version", "decisions"})
    keys, lanes = _coverage(coverage)
    return MethodCatalog(
        version="+".join(d["version"] for d in (policy, coverage, cohorts, conversions)),
        keys=keys,
        lanes=lanes,
        cohorts=_cohorts(cohorts, keys),
        conversions=_conversions(conversions),
        policy=_policy(policy),
    )
