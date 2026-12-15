"""ollama-mq settings: classes.yaml, with the upstream and paths overridable from the environment."""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .scheduler import Policy

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "classes.yaml"


@dataclass(frozen=True)
class ClassSpec:
    name: str
    rank: int
    max_wait_seconds: float


@dataclass(frozen=True)
class Config:
    upstream: str
    width: int
    policy: Policy
    classes: dict[str, ClassSpec]
    default_class: str
    # (pattern, class) in file order; the first matching pattern wins.
    profile_patterns: tuple[tuple[str, str], ...]
    max_loaded_models: int = 2
    ps_refresh_seconds: float = 30.0
    connect_timeout_seconds: float = 10.0
    log_path: Path | None = None
    passthrough_timeout_seconds: float = 30.0
    extra: dict = field(default_factory=dict)

    def class_for(self, profile: str) -> ClassSpec:
        for pattern, klass in self.profile_patterns:
            if fnmatch.fnmatchcase(profile, pattern):
                return self.classes[klass]
        return self.classes[self.default_class]


def load(path: Path | str | None = None, environ: Mapping[str, str] | None = None) -> Config:
    env = os.environ if environ is None else environ
    path = Path(path or env.get("OLLAMA_MQ_CONFIG") or DEFAULT_PATH)
    data = yaml.safe_load(path.read_text()) or {}
    return from_dict(data, env)


def _upstream(data: dict, env: Mapping[str, str]) -> str:
    """OLLAMA_MQ_UPSTREAM_FILE (a nonempty file, e.g. delivered from Infisical), then OLLAMA_MQ_UPSTREAM,
    then classes.yaml's upstream. An empty or missing file falls through to the next source."""
    value = ""
    path = env.get("OLLAMA_MQ_UPSTREAM_FILE")
    if path:
        try:
            value = Path(path).read_text().strip()
        except FileNotFoundError:
            value = ""
    value = value or env.get("OLLAMA_MQ_UPSTREAM") or data.get("upstream")
    if not value:
        raise ValueError("no upstream: set OLLAMA_MQ_UPSTREAM_FILE, OLLAMA_MQ_UPSTREAM or upstream in classes.yaml")
    return str(value).rstrip("/")


def from_dict(data: dict, environ: Mapping[str, str] | None = None) -> Config:
    env = {} if environ is None else environ
    classes = {}
    for name, spec in (data.get("classes") or {}).items():
        classes[name] = ClassSpec(name, int(spec["rank"]), float(spec["max_wait_seconds"]))
    if not classes:
        raise ValueError("classes.yaml declares no classes")
    default_class = data.get("default_class", "normal")
    if default_class not in classes:
        raise ValueError(f"default_class {default_class!r} is not a declared class")
    patterns = []
    for klass, names in (data.get("profiles") or {}).items():
        if klass not in classes:
            raise ValueError(f"profiles lists class {klass!r}, which is not declared under classes")
        patterns.extend((str(name), klass) for name in names or [])
    width = int(env.get("OLLAMA_MQ_WIDTH") or data.get("width", 1))
    if width < 1:
        raise ValueError("width must be at least 1")
    log_path = env.get("OLLAMA_MQ_LOG") or data.get("log_path")
    return Config(
        upstream=_upstream(data, env),
        width=width,
        policy=Policy(
            aging_seconds=float(data.get("aging_seconds", 300)),
            max_run_same_model=int(data.get("max_run_same_model", 8)),
            affinity_hold_seconds=float(data.get("affinity_hold_seconds", 120)),
        ),
        classes=classes,
        default_class=default_class,
        profile_patterns=tuple(patterns),
        max_loaded_models=int(data.get("max_loaded_models", 2)),
        ps_refresh_seconds=float(data.get("ps_refresh_seconds", 30)),
        connect_timeout_seconds=float(data.get("connect_timeout_seconds", 10)),
        log_path=Path(log_path) if log_path else None,
        passthrough_timeout_seconds=float(data.get("passthrough_timeout_seconds", 30)),
    )
