"""Model presets: declared in hermes/presets.yaml, resolved over the profiles.yaml declaration.

Standard library and yaml only, loaded by path like rotation.py. `resolve` and `active` take a loaded declaration
(harness.HarnessSpec) whose `.profiles[name]` has the FIELDS as attributes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import yaml

FIELDS = ("model", "provider", "base_url", "reasoning_effort")
PRESETS_NAME = "presets.yaml"
DEFAULT_PRESET = "standard"


@dataclass(frozen=True)
class Rule:
    match: dict
    set: dict


@dataclass(frozen=True)
class Preset:
    name: str
    label: str
    description: str
    rules: tuple[Rule, ...]


def _fields(value, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{where} must be a non-empty mapping")
    for key, item in value.items():
        if key not in FIELDS:
            raise ValueError(f"{where}: unknown field {key!r} (allowed: {', '.join(FIELDS)})")
        if not isinstance(item, str) or not item:
            raise ValueError(f"{where}.{key} must be a non-empty string")
    return dict(value)


def load_presets(repo: Path) -> dict[str, Preset]:
    """The presets declared in <repo>/hermes/presets.yaml, by name."""
    path = Path(repo) / "hermes" / PRESETS_NAME
    data = yaml.safe_load(path.read_text()) or {}
    raw = data.get("presets")
    if not isinstance(raw, dict) or DEFAULT_PRESET not in raw:
        raise ValueError(f"{path} must declare presets including {DEFAULT_PRESET!r}")
    presets: dict[str, Preset] = {}
    for name, body in raw.items():
        where = f"preset {name!r}"
        if not isinstance(body, dict):
            raise ValueError(f"{where} must be a mapping")
        rules = []
        for index, rule in enumerate(body.get("rules") or []):
            if not isinstance(rule, dict):
                raise ValueError(f"{where} rule {index} must be a mapping")
            rules.append(Rule(_fields(rule.get("match"), f"{where} rule {index} match"),
                              _fields(rule.get("set"), f"{where} rule {index} set")))
        presets[str(name)] = Preset(str(name), str(body.get("label") or name), str(body.get("description") or ""),
                                    tuple(rules))
    return presets


def resolve(preset: Preset, declaration) -> dict[str, dict[str, str]]:
    """Profile name -> its four bound fields under `preset`, for every declared profile."""
    out: dict[str, dict[str, str]] = {}
    for name, profile in declaration.profiles.items():
        fields = {field: getattr(profile, field) for field in FIELDS}
        declared = dict(fields)
        for rule in preset.rules:
            if all(declared[key] == value for key, value in rule.match.items()):
                fields.update(rule.set)
        out[name] = fields
    return out


def active(declaration, merged: dict[str, dict[str, str]], presets: dict[str, Preset]) -> tuple[str | None, str]:
    """(the preset `merged` equals exactly, or None; the closest preset by fewest differing profiles, ties to standard)."""
    def distance(preset: Preset) -> int:
        want = resolve(preset, declaration)
        return sum(1 for name, fields in want.items() if {f: merged.get(name, {}).get(f) for f in FIELDS} != fields)

    scores = {name: distance(preset) for name, preset in presets.items()}
    exact = next((name for name, score in scores.items() if score == 0), None)
    closest = min(scores, key=lambda n: (scores[n], n != DEFAULT_PRESET))
    return exact, closest


WINDOW_HEADROOM = 1.25


def window_refusal(bindings: dict[str, dict], verified: dict[str, int], largest_prompt: dict[str, int], *,
                   declared: dict[str, str] | None = None) -> str | None:
    """A message naming the first profile whose bound model has no verified window, or one too small; None when every
    binding fits. With a ledger figure the window must hold the largest prompt plus 25% headroom. Without one, the
    window must be at least the declared model's verified window (`declared`: profile -> declared model); with no
    declared model either, only a verified model is required."""
    for name, fields in bindings.items():
        model = fields["model"]
        if model not in verified:
            return f"{model} is not in verified_models"
        if name in largest_prompt:
            need = math.ceil(largest_prompt[name] * WINDOW_HEADROOM)
            if verified[model] < need:
                return (f"{name}: largest prompt {largest_prompt[name]} tokens needs {need} with headroom, "
                        f"but {model} is verified at {verified[model]}")
        elif declared and name in declared:
            have = verified.get(declared[name], 0)
            if verified[model] < have:
                return (f"{name}: no prompt-size history, so {model} (verified at {verified[model]}) must be at least "
                        f"the declared {declared[name]} window ({have})")
    return None
