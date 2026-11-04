"""Provisional Phase 1 method policy (defensible-estimation spec 17.4, Phase 0).

Every decision is recorded as ``provisional`` with a rationale; an unresolved
question carries an ``open_item`` instead of being silently settled. The loader
refuses unknown or missing keys, like the constants registry.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import yaml

from app.estimation.registry import RegistryError

DECISION_KEYS = {"id", "value", "status", "rationale", "open_item"}
REQUIRED_DECISIONS = (
    "gate_mode", "purposes", "actor_model", "retention", "counting_edition", "default_quote_lane",
)


@dataclass(frozen=True)
class Decision:
    id: str
    value: str
    status: Literal["provisional"]
    rationale: str
    open_item: str | None = None


@dataclass(frozen=True)
class Phase1Policy:
    gate_mode: Literal["observe"]
    actor_model: Literal["unauthenticated_channel"]
    retention_note: str
    decisions: tuple[Decision, ...]
    purposes: tuple[str, ...] = ("indicative", "budget", "commitment")


def _decision(entry: Any, origin: str) -> Decision:
    if not isinstance(entry, dict):
        raise RegistryError(f"{origin}: every decision must be a mapping")
    label = entry.get("id", "?")
    missing = [k for k in ("id", "value", "status", "rationale") if k not in entry]
    if missing:
        raise RegistryError(f"{origin}: decision {label} is missing {', '.join(missing)}")
    unknown = sorted(set(entry) - DECISION_KEYS)
    if unknown:
        raise RegistryError(f"{origin}: decision {label} has unknown keys {', '.join(unknown)}")
    if entry["status"] != "provisional":
        raise RegistryError(f"{origin}: decision {label}: Phase 1 decisions are provisional, got {entry['status']!r}")
    for key in ("id", "value", "rationale"):
        if not isinstance(entry[key], str) or not entry[key].strip():
            raise RegistryError(f"{origin}: decision {label}: {key} must be a non-empty string")
    return Decision(
        id=entry["id"], value=entry["value"], status="provisional",
        rationale=entry["rationale"], open_item=entry.get("open_item"),
    )


def load_policy(path: Path | Any | None = None) -> Phase1Policy:
    if path is None:
        path = resources.files("app.estimation.policy").joinpath("phase1.yaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or set(data) != {"decisions"} or not isinstance(data["decisions"], list):
        raise RegistryError(f"{path}: expected a mapping with only a 'decisions' list")
    decisions = tuple(_decision(entry, str(path)) for entry in data["decisions"])
    by_id = {d.id: d for d in decisions}
    if len(by_id) != len(decisions):
        raise RegistryError(f"{path}: duplicate decision id")
    absent = [key for key in REQUIRED_DECISIONS if key not in by_id]
    if absent:
        raise RegistryError(f"{path}: missing decisions {', '.join(absent)}")
    if by_id["gate_mode"].value != "observe":
        raise RegistryError(f"{path}: gate_mode must be 'observe' in Phase 1")
    if by_id["actor_model"].value != "unauthenticated_channel":
        raise RegistryError(f"{path}: actor_model must be 'unauthenticated_channel' in Phase 1")
    purposes = tuple(p.strip() for p in by_id["purposes"].value.split(","))
    return Phase1Policy(
        gate_mode="observe",
        actor_model="unauthenticated_channel",
        retention_note=by_id["retention"].value,
        decisions=decisions,
        purposes=purposes,
    )
