"""Strict loader for the versioned AI-assumption catalog."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from importlib import resources
from typing import Any, Iterable, Literal

import yaml

CATALOG_FILES = ("assumptions.yaml",)
PARAMETER_TYPES = ("throughput_multiplier", "time_ratio")
EVIDENCE_STATUSES = ("measured", "published", "inferred", "judgment")
APPLICABILITY_STATUSES = ("unreviewed", "reviewed_scenario", "approved_for_offer")
ASSUMPTION_KEYS = {
    "assumption_id", "version", "parameter_type", "original_metric", "effect", "uncertainty",
    "source", "study_dates", "population", "tool", "harness", "model", "task_class",
    "measurement_boundary", "evidence_status", "evidence_strength", "default_applicability",
}


class AiCatalogError(ValueError):
    """An AI catalog breaks its contract; never substitute an assumed effect."""


@dataclass(frozen=True)
class AiAssumption:
    assumption_id: str
    version: str
    parameter_type: Literal["throughput_multiplier", "time_ratio"]
    original_metric: str
    effect: Decimal
    uncertainty: str
    source: str
    study_dates: str
    population: str
    tool: str
    harness: str
    model: str
    task_class: str
    measurement_boundary: tuple[str, ...]
    evidence_status: Literal["measured", "published", "inferred", "judgment"]
    evidence_strength: str
    default_applicability: Literal["unreviewed", "reviewed_scenario", "approved_for_offer"]


@dataclass(frozen=True)
class AiCatalog:
    version: str
    assumptions: dict[str, AiAssumption]


def catalog_paths() -> list[Any]:
    folder = resources.files("app.estimation.ai").joinpath("catalog")
    return sorted((p for p in folder.iterdir() if p.name.endswith(".yaml")), key=lambda p: p.name)


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AiCatalogError(f"{label}: must be a non-empty string, got {type(value).__name__} {value!r}")
    return value


def _effect(value: Any, label: str) -> Decimal:
    if not isinstance(value, str):
        raise AiCatalogError(f"{label}: effect must be a quoted decimal string, got {value!r}")
    try:
        effect = Decimal(value)
    except InvalidOperation as exc:
        raise AiCatalogError(f"{label}: effect {value!r} is not a decimal") from exc
    if not effect.is_finite() or effect <= 0:
        raise AiCatalogError(f"{label}: effect must be finite and greater than zero")
    return effect


def _boundary(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(key, str) and key.strip() for key in value):
        raise AiCatalogError(f"{label}: measurement_boundary must be a list of coverage keys")
    if len(set(value)) != len(value):
        raise AiCatalogError(f"{label}: measurement_boundary contains duplicate coverage keys")
    return tuple(value)


def load_ai_catalog(paths: Iterable[Any] | None = None) -> AiCatalog:
    supplied = list(catalog_paths() if paths is None else paths)
    files = {path.name: path for path in supplied}
    if len(files) != len(supplied):
        raise AiCatalogError("duplicate AI catalog filenames")
    unexpected = sorted(set(files) - set(CATALOG_FILES))
    if unexpected:
        raise AiCatalogError(f"unexpected AI catalog files {', '.join(unexpected)}")
    if "assumptions.yaml" not in files:
        raise AiCatalogError("catalog file assumptions.yaml is missing")
    try:
        data = yaml.safe_load(files["assumptions.yaml"].read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise AiCatalogError(f"assumptions.yaml: not valid YAML: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"version", "assumptions"}:
        raise AiCatalogError("assumptions.yaml: expected exactly version and assumptions")
    version = _text(data["version"], "assumptions.yaml: version")
    if not isinstance(data["assumptions"], list):
        raise AiCatalogError("assumptions.yaml: assumptions must be a list")

    assumptions: dict[str, AiAssumption] = {}
    for raw in data["assumptions"]:
        if not isinstance(raw, dict):
            raise AiCatalogError("assumptions.yaml: every assumption must be a mapping")
        unknown = sorted(set(raw) - ASSUMPTION_KEYS)
        missing = sorted(ASSUMPTION_KEYS - set(raw))
        if unknown:
            raise AiCatalogError(f"assumptions.yaml assumption: unknown keys {', '.join(unknown)}")
        if missing:
            raise AiCatalogError(f"assumptions.yaml assumption: missing keys {', '.join(missing)}")
        assumption_id = _text(raw["assumption_id"], "assumptions.yaml: assumption_id")
        label = f"assumptions.yaml: assumption {assumption_id}"
        if assumption_id in assumptions:
            raise AiCatalogError(f"{label}: duplicate assumption_id")
        parameter_type = raw["parameter_type"]
        if parameter_type not in PARAMETER_TYPES:
            raise AiCatalogError(f"{label}: unknown parameter_type {parameter_type!r}")
        evidence_status = raw["evidence_status"]
        if evidence_status not in EVIDENCE_STATUSES:
            raise AiCatalogError(f"{label}: unknown evidence_status {evidence_status!r}")
        applicability = raw["default_applicability"]
        if applicability not in APPLICABILITY_STATUSES:
            raise AiCatalogError(f"{label}: unknown default_applicability {applicability!r}")
        assumptions[assumption_id] = AiAssumption(
            assumption_id=assumption_id,
            version=_text(raw["version"], f"{label}: version"),
            parameter_type=parameter_type,
            original_metric=_text(raw["original_metric"], f"{label}: original_metric"),
            effect=_effect(raw["effect"], label),
            uncertainty=_text(raw["uncertainty"], f"{label}: uncertainty"),
            source=_text(raw["source"], f"{label}: source"),
            study_dates=_text(raw["study_dates"], f"{label}: study_dates"),
            population=_text(raw["population"], f"{label}: population"),
            tool=_text(raw["tool"], f"{label}: tool"),
            harness=_text(raw["harness"], f"{label}: harness"),
            model=_text(raw["model"], f"{label}: model"),
            task_class=_text(raw["task_class"], f"{label}: task_class"),
            measurement_boundary=_boundary(raw["measurement_boundary"], label),
            evidence_status=evidence_status,
            evidence_strength=_text(raw["evidence_strength"], f"{label}: evidence_strength"),
            default_applicability=applicability,
        )
    return AiCatalog(version=version, assumptions=assumptions)
