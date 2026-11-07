"""Load and render Proposer's declared Hermes profile set (hermes/profiles.yaml).

A pure library: it reads the repo's declaration and renders a profile's config.yaml as a dict. It never touches a
Hermes root; hermes/bootstrap.py does that. Rendering merges over the profile's existing config, so keys the
declaration does not model are kept, and applies the same hardening to every profile.

hermes/state/profile-overrides.yaml, when present, replaces model, provider, base_url and reasoning_effort on the named
profiles only. A missing file leaves the declaration as it is. Only a model rotation writes it (hermes/rotation.py, on
the Hermes host); state/ is the one folder the backend container may write to. The old location beside the declaration
is refused so an override is never silently ignored.
"""

import copy
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
DEFAULT = ROOT / "profiles.yaml"
OVERRIDES_NAME = "profile-overrides.yaml"
STATE_NAME = "state"
LEGACY_OVERRIDES_MESSAGE = "move hermes/profile-overrides.yaml to hermes/state/"
UPSTREAM_MESSAGE_CAP = 65_536  # Hermes's MAX_NORMALIZED_TEXT_LENGTH; the declared cap must exceed it
KINDS = ("specialist", "reviewer", "art")
FIELDS = ("kind", "roles", "model", "provider", "base_url", "reasoning_effort", "max_turns", "soul", "extra_env")
OVERRIDE_FIELDS = ("model", "provider", "base_url", "reasoning_effort")
PENDING_OVERRIDE_MESSAGE = ("profile {} has a pending override in hermes/state/profile-overrides.yaml that is not "
                            "applied; apply it or remove the entry")


@dataclass(frozen=True)
class ProfileSpec:
    name: str
    model: str
    provider: str
    base_url: str
    reasoning_effort: str
    max_turns: int
    soul: Path
    extra_env: tuple[str, ...]
    roles: tuple[str, ...]
    kind: str
    # The gateway's per-attempt budget for one model call; None declares none and leaves the providers block alone.
    stale_timeout_seconds: int | None = None


@dataclass(frozen=True)
class RootSpec:
    config: dict
    # Env names the root .env must set: the gateway enables its API server platform when API_SERVER_KEY is set
    # (and usable) in its environment; config.yaml has no switch for it.
    api_server_env: tuple[str, ...]
    message_cap: int


@dataclass(frozen=True)
class HarnessSpec:
    hermes_version: str
    root: RootSpec
    profiles: dict[str, ProfileSpec]


def overrides_path(declaration: Path = DEFAULT) -> Path:
    """Where the overrides for the declaration at `declaration` live: <declaration dir>/state/profile-overrides.yaml."""
    return Path(declaration).parent / STATE_NAME / OVERRIDES_NAME


def load(path: Path = DEFAULT, *, apply_overrides: bool = True) -> HarnessSpec:
    """The declaration at `path`. With `apply_overrides`, merge state/profile-overrides.yaml when that file exists.

    With `apply_overrides`, a profile-overrides.yaml still beside the declaration raises ValueError: it is no longer
    read, and applying without it would silently drop the operator's model choices. The bare declaration (the role
    map) still loads."""
    path = Path(path)
    spec = _load_declaration(path)
    if not apply_overrides:
        return spec
    if (path.parent / OVERRIDES_NAME).exists():
        raise ValueError(LEGACY_OVERRIDES_MESSAGE)
    overrides = overrides_path(path)
    if not overrides.is_file():
        return spec
    return _apply_overrides(spec, overrides)


def pending_override_message(names) -> str:
    """PENDING_OVERRIDE_MESSAGE for one profile; for several, one message naming them all."""
    names = list(names)
    if len(names) == 1:
        return PENDING_OVERRIDE_MESSAGE.format(names[0])
    return (f"profiles {', '.join(names)} have pending overrides in hermes/state/profile-overrides.yaml that are not "
            "applied; apply them or remove the entries")


def pending_overrides(root: Path, spec: HarnessSpec, declared: HarnessSpec) -> list[str]:
    """Profiles whose override changes the model (`spec` merged, `declared` bare) while the profile's rendered
    <root>/profiles/<name>/config.yaml still names another one: the override was written but never applied. A profile
    that is not provisioned, or whose config does not parse, is left to the caller's own checks."""
    names = []
    for name, profile in spec.profiles.items():
        base = declared.profiles.get(name)
        if base is None or base.model == profile.model:
            continue
        try:
            cfg = yaml.safe_load((Path(root) / "profiles" / name / "config.yaml").read_bytes()) or {}
        except (OSError, yaml.YAMLError):
            continue
        model = cfg.get("model") if isinstance(cfg, dict) else None
        if isinstance(model, dict) and model.get("default") != profile.model:
            names.append(name)
    return names


def _load_declaration(path: Path) -> HarnessSpec:
    data = yaml.safe_load(path.read_text()) or {}
    profiles: dict[str, ProfileSpec] = {}
    claimed: dict[str, str] = {}
    for name, entry in (data.get("profiles") or {}).items():
        missing = [field for field in FIELDS if field not in (entry or {})]
        if missing:
            raise ValueError(f"profile {name} is missing {', '.join(missing)}")
        if entry["kind"] not in KINDS:
            raise ValueError(f"profile {name} has kind {entry['kind']!r}; expected one of {', '.join(KINDS)}")
        for field in ("roles", "extra_env"):
            # A bare string would iterate as characters, and null as nothing: both are typos, not values.
            if not isinstance(entry[field], list) or not all(isinstance(item, str) for item in entry[field]):
                raise ValueError(f"profile {name} {field} must be a list of strings, not {entry[field]!r}")
        budget = entry.get("stale_timeout_seconds")
        if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0):
            raise ValueError(f"profile {name} stale_timeout_seconds must be a positive integer, not {budget!r}")
        for role in entry["roles"]:
            if role in claimed:
                raise ValueError(f"role {role} is claimed by both {claimed[role]} and {name}")
            claimed[role] = name
        profiles[name] = ProfileSpec(
            name=name,
            model=entry["model"],
            provider=entry["provider"],
            base_url=entry["base_url"],
            reasoning_effort=entry["reasoning_effort"],
            max_turns=int(entry["max_turns"]),
            soul=(path.parent / entry["soul"]).resolve(),
            extra_env=tuple(entry["extra_env"]),
            roles=tuple(entry["roles"]),
            kind=entry["kind"],
            stale_timeout_seconds=budget,
        )
    root = data.get("root") or {}
    api_env = (root.get("api_server") or {}).get("env") if isinstance(root.get("api_server"), dict) else None
    if not isinstance(api_env, list) or not all(isinstance(item, str) for item in api_env):
        raise ValueError(f"root api_server.env must be a list of strings, not {api_env!r}")
    cap = root.get("message_cap")
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= UPSTREAM_MESSAGE_CAP:
        raise ValueError(f"root message_cap must be an integer above {UPSTREAM_MESSAGE_CAP} (upstream Hermes), "
                         f"not {cap!r}")
    return HarnessSpec(
        hermes_version=str(data.get("hermes_version") or ""),
        root=RootSpec(
            config=root.get("config") or {},
            api_server_env=tuple(api_env),
            message_cap=cap,
        ),
        profiles=profiles,
    )


def _apply_overrides(spec: HarnessSpec, path: Path) -> HarnessSpec:
    """Copy `spec` with model, provider, base_url and reasoning_effort replaced for profiles named in `path`."""
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must be a mapping of profile names, not {type(data).__name__}")
    profiles = dict(spec.profiles)
    for name, entry in data.items():
        if not isinstance(name, str) or name not in profiles:
            raise ValueError(f"{path.name} names unknown profile {name!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"{path.name} profile {name} must be a mapping")
        unknown = [key for key in entry if key not in OVERRIDE_FIELDS]
        if unknown:
            raise ValueError(
                f"{path.name} profile {name} has unknown fields: {', '.join(sorted(unknown))}. "
                f"Allowed: {', '.join(OVERRIDE_FIELDS)}"
            )
        updates = {}
        for field in OVERRIDE_FIELDS:
            if field not in entry:
                continue
            value = entry[field]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{path.name} profile {name} {field} must be a non-empty string")
            updates[field] = value.strip()
        if updates:
            profiles[name] = replace(profiles[name], **updates)
    return HarnessSpec(hermes_version=spec.hermes_version, root=spec.root, profiles=profiles)


def _strip_fallbacks(section: dict) -> None:
    # No fallback: an upstream outage fails loudly instead of switching models silently.
    for key in [key for key in section if key.startswith("fallback_")]:
        del section[key]


def render_config(spec: ProfileSpec, existing: dict | None) -> dict:
    """The profile's config.yaml: the declared fields and the hardening merged over `existing` (not mutated)."""
    cfg = copy.deepcopy(existing) if existing else {"model": {}, "agent": {}, "platform_toolsets": {}, "memory": {},
                                                    "display": {"interface": "cli"}}
    model = cfg["model"] = dict(cfg.get("model") or {})
    model.update(default=spec.model, provider=spec.provider, base_url=spec.base_url)
    agent = cfg["agent"] = dict(cfg.get("agent") or {})
    agent["max_turns"] = spec.max_turns
    agent["reasoning_effort"] = spec.reasoning_effort
    disabled = list(agent.get("disabled_toolsets") or [])
    if "x_search" not in disabled:
        disabled.append("x_search")
    agent["disabled_toolsets"] = disabled
    cfg["platform_toolsets"] = {**(cfg.get("platform_toolsets") or {}), "cli": [], "api_server": []}
    cfg["memory"] = {**(cfg.get("memory") or {}), "memory_enabled": False, "user_profile_enabled": False}
    if spec.stale_timeout_seconds is not None:
        # The gateway resolves a call's stale budget per provider and model (hermes_cli.timeouts). The rest of the
        # providers tree is kept; a profile that declares no budget leaves the block as it found it.
        providers = cfg["providers"] = dict(cfg.get("providers") or {})
        provider = providers[spec.provider] = dict(providers.get(spec.provider) or {})
        models = provider["models"] = dict(provider.get("models") or {})
        models[spec.model] = {**(models.get(spec.model) or {}), "stale_timeout_seconds": spec.stale_timeout_seconds}
    # No MCP server: the gateway's /toolsets never lists one, so Proposer's preflight could not see it.
    cfg.pop("mcp_servers", None)
    for section in (cfg, model, agent):
        _strip_fallbacks(section)
    return cfg


def soul_text(spec: ProfileSpec) -> str:
    return spec.soul.read_text()


def role_profiles(spec: HarnessSpec) -> dict[str, str]:
    """Each Proposer role and the profile that answers it."""
    return {role: profile.name for profile in spec.profiles.values() for role in profile.roles}
