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
import functools
import importlib.util
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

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
ENDPOINT_MESSAGE = "provider {} at {} is not an endpoint declared in profiles.yaml"
SCHEME_MESSAGE = "base_url {} must be https:// or an allowed local HTTP address"
UNVERIFIED_MESSAGE = ("model {} has no verified context window for the reviewers; "
                      "add it to verified_models in profiles.yaml first")
# The declared panel uses three local models since the astra seats moved from deepseek-r1:32b to gpt-oss:20b
# (owner's choice, 2026-12-14); a rotation that drops below that is warned about.
DIVERSITY_WARNING = "the review panel would use fewer than three distinct models"
PANEL_MODELS = 3
LOCAL_HOSTS = ("localhost", "127.0.0.1", "host.docker.internal", "172.25.0.1")
# The ollama-mq queue reads the caller's priority class from the path: http://<local host>:<port>/p/<profile>/v1.
QUEUE_PATH = re.compile(r"^/p/([A-Za-z0-9._-]+)/v1/?$")
QUEUE_MESSAGE = ("profile {} has no queue URL of its own in profiles.yaml, so {} would put it on profile {}'s "
                 "queue path")
PENDING_OVERRIDE_MESSAGE = ("profile {} has a pending override in hermes/state/profile-overrides.yaml that is not "
                            "applied; apply it or remove the entry")


@dataclass(frozen=True)
class McpServer:
    """A remote server. Only environment references, never resolved credentials, belong in the headers."""

    url: str
    headers: tuple[tuple[str, str], ...]
    timeout: int | None

    def config(self) -> dict:
        result = {"url": self.url}
        if self.headers:
            result["headers"] = dict(self.headers)
        if self.timeout is not None:
            result["timeout"] = self.timeout
        return result


def _mcp_url(url) -> bool:
    # No inline credentials, query strings, environment interpolation or ambiguous authorities.
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f?$#\\]", url):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme in ("https", "http") and bool(parts.hostname) and parts.port != 0
                and "@" not in parts.netloc and not parts.netloc.endswith(":"))
    except ValueError:
        return False


def _mcp_servers(name: str, entry: dict) -> Mapping[str, McpServer]:
    """Validate against declared extra_env before any implicit provider keys are added."""
    raw = entry.get("mcp_servers", {})
    problem = f"profile {name} mcp_servers"
    if not isinstance(raw, dict):
        raise ValueError(f"{problem} must be a mapping")  # noqa: TRY004 - invalid profile declaration
    if raw and (entry["kind"] != "specialist" or entry["roles"]):
        raise ValueError(f"{problem} requires a specialist without Proposer roles")
    servers = {}
    for key, server in raw.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise ValueError(f"{problem} needs a server name made of letters, digits, underscores or hyphens")
        if (not isinstance(server, dict) or set(server) - {"url", "headers", "timeout"}
                or not _mcp_url(server.get("url"))):
            raise ValueError(f"{problem} accepts only an HTTP(S) URL, optional headers and timeout")
        timeout = server.get("timeout")
        if "timeout" in server and (isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0):
            raise ValueError(f"{problem} timeout must be a positive integer")
        headers = server.get("headers", {})
        if not isinstance(headers, dict):
            raise ValueError(f"{problem} headers must be a mapping")  # noqa: TRY004 - invalid profile declaration
        for header, value in headers.items():
            if not isinstance(header, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", header):
                raise ValueError(f"{problem} has an invalid header name")
            # The bridge needs the standard Bearer scheme. The token itself must be one declared reference.
            if isinstance(value, str) and header.lower() == "authorization":
                value = value.removeprefix("Bearer ")
            ref = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", value) if isinstance(value, str) else None
            if not ref or ref[1] not in entry["extra_env"]:
                raise ValueError(f"{problem} headers must reference a single variable declared in extra_env")
        servers[key] = McpServer(server["url"], tuple(headers.items()), timeout)
    return MappingProxyType(servers)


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
    mcp_servers: Mapping[str, McpServer] = field(default_factory=lambda: MappingProxyType({}), hash=False)

    def __post_init__(self):
        # Also protect a previously validated profile if a caller assigns it roles with dataclasses.replace.
        if self.mcp_servers and (self.kind != "specialist" or self.roles):
            raise ValueError(f"profile {self.name} mcp_servers requires a specialist without Proposer roles")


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
    # Each model's independently verified context window; the manifest records it, and a reviewer may only be
    # rotated onto a model listed here.
    verified_models: dict[str, int] = field(default_factory=dict)
    # Extra (provider, base_url) pairs a rotation may use beyond those the profiles declare.
    rotation_endpoints: tuple[tuple[str, str], ...] = ()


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
        return _with_provider_keys(spec)
    if (path.parent / OVERRIDES_NAME).exists():
        raise ValueError(LEGACY_OVERRIDES_MESSAGE)
    overrides = overrides_path(path)
    if not overrides.is_file():
        return _with_provider_keys(spec)
    return _with_provider_keys(_apply_overrides(spec, overrides))


def endpoint_refusal(declared: HarnessSpec, provider: str, base_url: str) -> str | None:
    """None when `base_url` is https:// (or http:// on this host) and (provider, base_url) is declared by a profile
    in `declared` or listed under rotation_endpoints; otherwise the refusal."""
    if not _allowed_scheme(base_url):
        return SCHEME_MESSAGE.format(_shown(base_url))
    if (provider, base_url) not in allowed_endpoints(declared):
        return ENDPOINT_MESSAGE.format(provider, _shown(base_url))
    return None


def _shown(url: str) -> str:
    """`url` as a refusal may echo it: without user info, query or fragment, which could carry a credential."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "(an unparseable URL)"
    if not parts.scheme:
        return "(a URL without a scheme)"
    removed = bool(parts.username or parts.password or parts.query or parts.fragment or "@" in parts.netloc)
    return f"{parts.scheme}://{host}{port}{parts.path}" + (" (query removed)" if removed else "")


def allowed_endpoints(declared: HarnessSpec) -> set[tuple[str, str]]:
    pairs = {(profile.provider, profile.base_url) for profile in declared.profiles.values()}
    return pairs | set(declared.rotation_endpoints)


def queue_profile(url: str) -> str | None:
    """The <profile> of a local ollama-mq queue URL (http(s)://<local host>:<port>/p/<profile>/v1), else None."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or host not in LOCAL_HOSTS or parts.query or parts.fragment:
        return None
    match = QUEUE_PATH.match(parts.path)
    return match.group(1) if match else None


def profile_base_urls(declared: HarnessSpec, names, base_url: str) -> dict[str, str]:
    """Each named profile's base_url for a rotation request carrying the one `base_url`.

    A queue URL (see queue_profile) means "each profile's own queue": a profile whose declared base_url is its own
    queue URL (/p/<that profile>/v1) gets that URL, whichever profile's path the request named. Any other base_url,
    and a profile without a queue URL of its own, keeps the request's base_url (rotation_refusal then refuses a
    profile left on another profile's queue path). `declared` is the bare declaration."""
    if queue_profile(base_url) is None:
        return {name: base_url for name in names}
    urls = {}
    for name in names:
        profile = declared.profiles.get(name)
        own = profile.base_url if profile is not None else None
        urls[name] = own if own and queue_profile(own) == name else base_url
    return urls


def rotation_refusal(declared: HarnessSpec, names, provider: str, base_url: str, model: str) -> str | None:
    """Why rotating the profiles `names` onto (provider, base_url, model) is refused, or None. A queue base_url is
    mapped to each profile's own queue URL first (profile_base_urls); a profile that would still land on another
    profile's queue path is refused, and every resulting (provider, base_url) must be an allowed endpoint. A reviewer
    may only move to a model whose context window is listed in verified_models."""
    refused = endpoint_refusal(declared, provider, base_url)
    if refused and (queue_profile(base_url) is None or not names):
        return refused
    for name, url in profile_base_urls(declared, names, base_url).items():
        owner = queue_profile(url)
        if owner is not None and owner != name:
            return QUEUE_MESSAGE.format(name, _shown(url), owner)
        refused = endpoint_refusal(declared, provider, url)
        if refused:
            return refused
    reviewers = [name for name in names if name in declared.profiles and declared.profiles[name].kind == "reviewer"]
    if reviewers and model not in declared.verified_models:
        return UNVERIFIED_MESSAGE.format(model)
    return None


def rotation_warnings(merged: HarnessSpec, names, model: str) -> list[str]:
    """Warnings for rotating `names` onto `model` in the merged spec: today, a review panel of fewer than three
    distinct models."""
    models = {model if name in names else profile.model
              for name, profile in merged.profiles.items() if profile.kind == "reviewer"}
    return [DIVERSITY_WARNING] if models and len(models) < PANEL_MODELS else []


def _allowed_scheme(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if not host or parts.username or parts.password:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and host in LOCAL_HOSTS


@functools.lru_cache(maxsize=1)
def _secret_keys() -> dict:
    """credentials.SECRET_KEYS, loaded by path beside this file (no package import, as the host watcher needs), once
    per process."""
    module_spec = importlib.util.spec_from_file_location("_proposer_harness_credentials", ROOT / "credentials.py")
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module.SECRET_KEYS


def _with_provider_keys(spec: HarnessSpec) -> HarnessSpec:
    """Each profile's extra_env plus the key names its effective provider signs in with (credentials.SECRET_KEYS),
    so a profile rotated onto ollama-cloud gets OLLAMA_API_KEY in its .env even when its declaration lists none."""
    secret_keys = _secret_keys()
    profiles = {}
    for name, profile in spec.profiles.items():
        extra = [key for key in secret_keys.get(profile.provider, ()) if key not in profile.extra_env]
        profiles[name] = replace(profile, extra_env=profile.extra_env + tuple(extra)) if extra else profile
    return replace(spec, profiles=profiles)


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
            mcp_servers=_mcp_servers(name, entry),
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
        verified_models=_verified_models(data.get("verified_models")),
        rotation_endpoints=_rotation_endpoints(data.get("rotation_endpoints")),
    )


def _verified_models(value) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"verified_models must be a mapping of model to context tokens, not {value!r}")
    for model, tokens in value.items():
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"verified_models has a model name that is not a string: {model!r}")
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 4096:
            raise ValueError(f"verified_models {model} must be an integer of at least 4096 tokens, not {tokens!r}")
    return dict(value)


def _rotation_endpoints(value) -> tuple[tuple[str, str], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"rotation_endpoints must be a list of provider and base_url pairs, not {value!r}")
    pairs = []
    for entry in value:
        if (not isinstance(entry, dict) or set(entry) != {"provider", "base_url"}
                or not all(isinstance(entry[key], str) and entry[key].strip() for key in entry)):
            raise ValueError(f"rotation_endpoints entries need exactly a provider and a base_url, not {entry!r}")
        if not _allowed_scheme(entry["base_url"].strip()):
            raise ValueError(SCHEME_MESSAGE.format(_shown(entry["base_url"].strip())))
        pairs.append((entry["provider"].strip(), entry["base_url"].strip()))
    return tuple(pairs)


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
    return replace(spec, profiles=profiles)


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
    for toolset in ("x_search", "mobile_device"):
        if toolset not in disabled:
            disabled.append(toolset)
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
    # Never inherit servers from an older config. Only a role-less specialist may declare URL servers.
    if spec.mcp_servers:
        # Hermes 0.21.6 otherwise replaces the approved tools with generic search and dispatch tools.
        cfg["tools"] = {**(cfg.get("tools") or {}), "tool_search": {"enabled": "off"}}
        cfg["mcp_servers"] = {name: server.config() for name, server in spec.mcp_servers.items()}
    else:
        cfg.pop("mcp_servers", None)
    for section in (cfg, model, agent):
        _strip_fallbacks(section)
    # Explicitly none, not merely absent: an absent key inherits the Hermes root config's chain, which other users of
    # the same Hermes (Updraft's cron jobs) may set. An explicit [] disables fallback whatever the root holds.
    cfg["fallback_providers"] = []
    return cfg


def soul_text(spec: ProfileSpec) -> str:
    return spec.soul.read_text()


def role_profiles(spec: HarnessSpec) -> dict[str, str]:
    """Each Proposer role and the profile that answers it."""
    return {role: profile.name for profile in spec.profiles.values() for role in profile.roles}
