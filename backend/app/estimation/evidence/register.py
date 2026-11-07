"""Evidence source register (defensible-estimation spec section 19, Phase 0).

One record per source the estimator's constants or the spec rely on: what was
actually accessed, how deeply, under what usage rights, and whether a practitioner
has reviewed it. Like the constants registry, the loader refuses anything off
contract (unknown or missing keys, unknown enums); it never guesses an edition,
a URL or a retrieval date.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import yaml

from app.estimation.registry import RegistryError

ACCESS_DEPTHS = frozenset({"full", "partial", "abstract", "catalog", "not_retrieved"})
REVIEW_STATUSES = frozenset({"unreviewed", "reviewed", "practitioner_reviewed"})
REQUIRED_KEYS = (
    "source_id", "title", "publisher", "url", "edition", "retrieved_on",
    "access_depth", "usage_rights", "review_status", "applicability_note",
)


@dataclass(frozen=True)
class SourceVersion:
    source_id: str
    title: str
    publisher: str
    url: str | None
    edition: str
    retrieved_on: date | None
    access_depth: Literal["full", "partial", "abstract", "catalog", "not_retrieved"]
    usage_rights: str
    review_status: Literal["unreviewed", "reviewed", "practitioner_reviewed"]
    applicability_note: str


def _build(entry: Any, origin: str) -> SourceVersion:
    if not isinstance(entry, dict):
        raise RegistryError(f"{origin}: every source must be a mapping")
    label = entry.get("source_id", "?")
    missing = [key for key in REQUIRED_KEYS if key not in entry]
    if missing:
        raise RegistryError(f"{origin}: source {label} is missing {', '.join(missing)}")
    unknown = sorted(set(entry) - set(REQUIRED_KEYS))
    if unknown:
        raise RegistryError(f"{origin}: source {label} has unknown keys {', '.join(unknown)}")
    for key in ("source_id", "title", "publisher", "edition", "usage_rights", "applicability_note"):
        if not isinstance(entry[key], str) or not entry[key].strip():
            raise RegistryError(f"{origin}: source {label}: {key} must be a non-empty string")
    if entry["url"] is not None and not isinstance(entry["url"], str):
        raise RegistryError(f"{origin}: source {label}: url must be a string or null")
    retrieved = entry["retrieved_on"]
    if retrieved is not None and not (isinstance(retrieved, date) and not hasattr(retrieved, "hour")):
        raise RegistryError(f"{origin}: source {label}: retrieved_on must be a date or null")
    if entry["access_depth"] not in ACCESS_DEPTHS:
        raise RegistryError(f"{origin}: source {label}: unknown access_depth {entry['access_depth']!r}")
    if entry["review_status"] not in REVIEW_STATUSES:
        raise RegistryError(f"{origin}: source {label}: unknown review_status {entry['review_status']!r}")
    if entry["access_depth"] == "not_retrieved" and (
        entry["review_status"] != "unreviewed" or retrieved is not None
    ):
        raise RegistryError(f"{origin}: source {label}: a not_retrieved source cannot be reviewed or dated")
    return SourceVersion(**{key: entry[key] for key in REQUIRED_KEYS})


def load_sources(path: Path | Any | None = None) -> dict[str, SourceVersion]:
    """The committed source register keyed by ``source_id`` (or the file given)."""
    if path is None:
        path = resources.files("app.estimation.evidence").joinpath("sources.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or set(data) != {"sources"} or not isinstance(data["sources"], list):
        raise RegistryError(f"{path}: expected a mapping with only a 'sources' list")
    out: dict[str, SourceVersion] = {}
    for entry in data["sources"]:
        source = _build(entry, str(path))
        if source.source_id in out:
            raise RegistryError(f"{path}: duplicate source_id {source.source_id!r}")
        out[source.source_id] = source
    return out
