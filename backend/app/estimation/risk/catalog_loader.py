"""Strict loader for provisional Monte Carlo and quote policy."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from importlib import resources
from typing import Any, Iterable

import yaml

CATALOG_FILES = ("policy.yaml",)
POLICY_KEYS = {
    "version", "algorithm", "default_trials", "max_trials", "quantile_rule", "convergence_batches",
    "convergence_rule", "convergence_threshold", "allocation_rule", "quote_version",
    "default_quote_percentile", "uncertainty_display",
}
DEFAULT_CONVERGENCE_RULE = "ten_batch_relative_spread.v1"
DEFAULT_UNCERTAINTY_DISPLAY = (
    "Modeled percentiles under stated assumptions; provisional Hoyack model policy, not calibrated "
    "forecast accuracy; measured coverage not assessed."
)


class RiskCatalogError(ValueError):
    """A risk policy breaks its contract; never fall back to implicit simulation policy."""


@dataclass(frozen=True)
class RiskPolicy:
    version: str
    algorithm: str
    default_trials: int
    max_trials: int
    quantile_rule: str
    convergence_batches: int
    convergence_threshold: Decimal
    allocation_rule: str
    quote_version: str
    default_quote_percentile: int
    convergence_rule: str = DEFAULT_CONVERGENCE_RULE
    uncertainty_display: str = DEFAULT_UNCERTAINTY_DISPLAY


def catalog_paths() -> list[Any]:
    folder = resources.files("app.estimation.risk").joinpath("catalog")
    return sorted((p for p in folder.iterdir() if p.name.endswith(".yaml")), key=lambda p: p.name)


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RiskCatalogError(f"{label}: must be a non-empty string, got {type(value).__name__} {value!r}")
    return value


def _integer(value: Any, label: str) -> int:
    if not isinstance(value, str) or not value.isdigit():
        raise RiskCatalogError(f"{label}: must be a quoted whole number, got {value!r}")
    number = int(value)
    if number <= 0:
        raise RiskCatalogError(f"{label}: must be greater than zero")
    return number


def _threshold(value: Any, label: str) -> Decimal:
    if not isinstance(value, str):
        raise RiskCatalogError(f"{label}: must be a quoted decimal string, got {value!r}")
    try:
        threshold = Decimal(value)
    except InvalidOperation as exc:
        raise RiskCatalogError(f"{label}: {value!r} is not a decimal") from exc
    if not threshold.is_finite() or threshold <= 0:
        raise RiskCatalogError(f"{label}: must be finite and greater than zero")
    return threshold


def load_risk_policy(paths: Iterable[Any] | None = None) -> RiskPolicy:
    supplied = list(catalog_paths() if paths is None else paths)
    files = {path.name: path for path in supplied}
    if len(files) != len(supplied):
        raise RiskCatalogError("duplicate risk catalog filenames")
    unexpected = sorted(set(files) - set(CATALOG_FILES))
    if unexpected:
        raise RiskCatalogError(f"unexpected risk catalog files {', '.join(unexpected)}")
    if "policy.yaml" not in files:
        raise RiskCatalogError("catalog file policy.yaml is missing")
    try:
        data = yaml.safe_load(files["policy.yaml"].read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise RiskCatalogError(f"policy.yaml: not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise RiskCatalogError("policy.yaml: expected a mapping")
    unknown = sorted(set(data) - POLICY_KEYS)
    missing = sorted(POLICY_KEYS - set(data))
    if unknown:
        raise RiskCatalogError(f"policy.yaml: unknown keys {', '.join(unknown)}")
    if missing:
        raise RiskCatalogError(f"policy.yaml: missing keys {', '.join(missing)}")

    default_trials = _integer(data["default_trials"], "policy.yaml: default_trials")
    max_trials = _integer(data["max_trials"], "policy.yaml: max_trials")
    batches = _integer(data["convergence_batches"], "policy.yaml: convergence_batches")
    if default_trials > max_trials:
        raise RiskCatalogError("policy.yaml: default_trials may not exceed max_trials")
    if default_trials % batches:
        raise RiskCatalogError("policy.yaml: default_trials must be divisible by convergence_batches")
    percentile = _integer(data["default_quote_percentile"], "policy.yaml: default_quote_percentile")
    if percentile not in (50, 70, 80):
        raise RiskCatalogError("policy.yaml: default_quote_percentile must be 50, 70 or 80")
    return RiskPolicy(
        version=_text(data["version"], "policy.yaml: version"),
        algorithm=_text(data["algorithm"], "policy.yaml: algorithm"),
        default_trials=default_trials,
        max_trials=max_trials,
        quantile_rule=_text(data["quantile_rule"], "policy.yaml: quantile_rule"),
        convergence_batches=batches,
        convergence_rule=_text(data["convergence_rule"], "policy.yaml: convergence_rule"),
        convergence_threshold=_threshold(data["convergence_threshold"], "policy.yaml: convergence_threshold"),
        allocation_rule=_text(data["allocation_rule"], "policy.yaml: allocation_rule"),
        quote_version=_text(data["quote_version"], "policy.yaml: quote_version"),
        default_quote_percentile=percentile,
        uncertainty_display=_text(data["uncertainty_display"], "policy.yaml: uncertainty_display"),
    )
