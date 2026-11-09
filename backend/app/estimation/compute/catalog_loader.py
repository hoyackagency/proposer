"""Strict loader for archived compute prices; production ships no asserted prices."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from importlib import resources
from typing import Any, Iterable

import yaml

CATALOG_FILES = ("prices.yaml",)
PRICE_KEYS = {
    "price_id", "version", "provider", "model", "unit", "price_per_unit", "currency",
    "effective_from", "effective_to", "basis", "billing_role", "bundle_id", "note",
}


class ComputeCatalogError(ValueError):
    """A compute-price catalog breaks its contract; never invent a missing price."""


@dataclass(frozen=True)
class ComputePrice:
    price_id: str
    version: str
    provider: str
    model: str | None
    unit: str
    price_per_unit: Decimal
    currency: str
    effective_from: str
    effective_to: str | None
    basis: str
    billing_role: str
    bundle_id: str | None
    note: str


@dataclass(frozen=True)
class ComputePriceCatalog:
    version: str
    prices: dict[str, ComputePrice]


def catalog_paths() -> list[Any]:
    folder = resources.files("app.estimation.compute").joinpath("catalog")
    return sorted((p for p in folder.iterdir() if p.name.endswith(".yaml")), key=lambda p: p.name)


def _text(value: Any, label: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ComputeCatalogError(f"{label}: must be a non-empty string, got {type(value).__name__} {value!r}")
    return value


def _price(value: Any, label: str) -> Decimal:
    if not isinstance(value, str):
        raise ComputeCatalogError(f"{label}: price_per_unit must be a quoted decimal string, got {value!r}")
    try:
        price = Decimal(value)
    except InvalidOperation as exc:
        raise ComputeCatalogError(f"{label}: price_per_unit {value!r} is not a decimal") from exc
    if not price.is_finite() or price < 0:
        raise ComputeCatalogError(f"{label}: price_per_unit must be finite and non-negative")
    return price


def load_compute_prices(paths: Iterable[Any] | None = None) -> ComputePriceCatalog:
    supplied = list(catalog_paths() if paths is None else paths)
    files = {path.name: path for path in supplied}
    if len(files) != len(supplied):
        raise ComputeCatalogError("duplicate compute catalog filenames")
    unexpected = sorted(set(files) - set(CATALOG_FILES))
    if unexpected:
        raise ComputeCatalogError(f"unexpected compute catalog files {', '.join(unexpected)}")
    if "prices.yaml" not in files:
        raise ComputeCatalogError("catalog file prices.yaml is missing")
    try:
        data = yaml.safe_load(files["prices.yaml"].read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ComputeCatalogError(f"prices.yaml: not valid YAML: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"version", "prices"}:
        raise ComputeCatalogError("prices.yaml: expected exactly version and prices")
    version = _text(data["version"], "prices.yaml: version")
    if not isinstance(data["prices"], list):
        raise ComputeCatalogError("prices.yaml: prices must be a list")

    prices: dict[str, ComputePrice] = {}
    for raw in data["prices"]:
        if not isinstance(raw, dict):
            raise ComputeCatalogError("prices.yaml: every price must be a mapping")
        unknown = sorted(set(raw) - PRICE_KEYS)
        missing = sorted(PRICE_KEYS - set(raw))
        if unknown:
            raise ComputeCatalogError(f"prices.yaml price: unknown keys {', '.join(unknown)}")
        if missing:
            raise ComputeCatalogError(f"prices.yaml price: missing keys {', '.join(missing)}")
        price_id = _text(raw["price_id"], "prices.yaml: price_id")
        label = f"prices.yaml: price {price_id}"
        if price_id in prices:
            raise ComputeCatalogError(f"{label}: duplicate price_id")
        currency = _text(raw["currency"], f"{label}: currency")
        if len(currency) != 3 or not currency.isalpha() or currency != currency.upper():
            raise ComputeCatalogError(f"{label}: currency must be a three-letter uppercase code")
        prices[price_id] = ComputePrice(
            price_id=price_id,
            version=_text(raw["version"], f"{label}: version"),
            provider=_text(raw["provider"], f"{label}: provider"),
            model=_text(raw["model"], f"{label}: model", allow_none=True),
            unit=_text(raw["unit"], f"{label}: unit"),
            price_per_unit=_price(raw["price_per_unit"], label),
            currency=currency,
            effective_from=_text(raw["effective_from"], f"{label}: effective_from"),
            effective_to=_text(raw["effective_to"], f"{label}: effective_to", allow_none=True),
            basis=_text(raw["basis"], f"{label}: basis"),
            billing_role=_text(raw["billing_role"], f"{label}: billing_role"),
            bundle_id=_text(raw["bundle_id"], f"{label}: bundle_id", allow_none=True),
            note=_text(raw["note"], f"{label}: note"),
        )
    return ComputePriceCatalog(version=version, prices=prices)
