"""WS18: which Hermes profile answers each Proposer model step.

Every step has a role (estimator, pricing, writer, ...) and every role has one specialist profile, declared in
hermes/profiles.yaml at the repo root (/app/hermes in the image). ROLES is read from that file through
hermes/harness.py; FALLBACK_ROLES is the same map pinned here (a test keeps the two equal) for a runtime without the
file. Proposer still owns each step's instructions; the profile owns the expertise and the model.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path

from sqlmodel import Session

from app.core.config import REPO_ROOT, get_settings

logger = logging.getLogger(__name__)

FALLBACK_ROLES: dict[str, str] = {
    "estimator": "proposal-estimator",
    "pricing": "proposal-pricing",
    "writer": "proposal-writer",
    "sizer": "planning-sizer",
    "gov": "gov-writer",
    "revision": "revision-editor",
    "auditor": "commitment-auditor",
    "layout": "layout-editor",
    "setup": "setup-extractor",
    "art": "art-director",
    "judge": "cover-judge",
}
_REVIEWER_FAMILIES = (
    ("sol", "gpt-5.6-sol"),
    ("astra", "gpt-6-astra"),
    ("deepseek", "deepseek-v4.1-flash"),
    ("grok", "grok-4.6"),
)
FALLBACK_REVIEWER_MODELS: dict[str, str] = {
    f"adversary-{lens}-{family}": model
    for family, model in _REVIEWER_FAMILIES
    for lens in ("ceo", "cfo", "coo", "cto")
}
# Ruling W: art and reviewer profiles are never writer-family profiles, so they never join the writer allowlist.
NON_WRITER_KINDS = frozenset({"art", "reviewer"})
FALLBACK_NON_WRITER_PROFILES = frozenset(
    {"art-director", "cover-judge"}
    | {f"adversary-{lens}-{family}" for lens in ("ceo", "cfo", "coo", "cto") for family in ("sol", "astra", "deepseek", "grok")}
)
HERMES_DIRS = (Path("/app/hermes"), REPO_ROOT / "hermes")

# The roles whose profiles answer each ledger caller's calls (review.attempt goes to the reviewer registry, not a
# role). The draft sequence routes per task: estimate -> estimator, pricing -> pricing, write -> writer; the planning
# narrative: memo -> estimator, write -> writer.
CALLER_ROLES: dict[str, tuple[str, ...]] = {
    "writer.draft": ("estimator", "pricing", "writer"),
    "writer.section": ("estimator", "pricing", "writer"),
    "writer.pricing": ("pricing",),
    "planning.sizing": ("sizer",),
    "planning.narrative": ("estimator", "writer"),
    "planning.documents": ("writer",),
    "gov.narrative": ("gov",),
    "gov.outline": ("gov",),
    "gov.cost": ("pricing",),
    "engine.milestones": ("writer",),
    "review.revision": ("revision",),
    "review.answers": ("revision",),
    "review.audit": ("auditor",),
    "layout.kit": ("layout",),
    "setup.extract": ("setup",),
    "visuals.scenes": ("art",),
    "visuals.judge": ("judge",),
    "pricing.suggest": ("pricing",),
    "proposal.intake": ("setup",),
}


_HARNESS = None
_HARNESS_DIR: Path | None = None
_MODULES: dict[tuple[Path, str], object] = {}


def open_harness():
    """(harness module, directory that holds profiles.yaml). (None, None) when the declaration is absent.

    The module is loaded once per directory. The role map is read from the declaration only. Model overrides are
    re-read by reviewer_model_map and the Models screen, so a rotation's state/profile-overrides.yaml is visible without a
    restart.
    """
    global _HARNESS, _HARNESS_DIR
    for directory in HERMES_DIRS:
        if (directory / "profiles.yaml").is_file() and (directory / "harness.py").is_file():
            if _HARNESS is not None and _HARNESS_DIR == directory:
                return _HARNESS, directory
            # Loaded by path: hermes/ is not an installed package, and the backend's sys.path need not hold the root.
            spec = importlib.util.spec_from_file_location("_proposer_hermes_harness", directory / "harness.py")
            harness = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(harness)
            _HARNESS = harness
            _HARNESS_DIR = directory
            return harness, directory
    return None, None


def open_hermes_module(name: str):
    """hermes/<name>.py (credentials, rotation), loaded by path from the directory open_harness found, once per
    directory. None when the declaration or the file is absent. These modules need only the standard library and yaml,
    so the host's rotation watcher runs the same code without the backend."""
    _harness, directory = open_harness()
    if directory is None or not (directory / f"{name}.py").is_file():
        return None
    key = (directory, name)
    if key not in _MODULES:
        spec = importlib.util.spec_from_file_location(f"_proposer_hermes_{name}", directory / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        # Registered before it runs: a dataclass looks its module up in sys.modules (presets.py has dataclasses).
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _MODULES[key] = module
    return _MODULES[key]


def _load() -> tuple[dict[str, str], frozenset[str]]:
    """(role -> profile, the art and reviewer profiles) from the first hermes/profiles.yaml found; the pinned copies
    when there is none. Overrides do not change which profile answers a role."""
    harness, directory = open_harness()
    if harness is not None and directory is not None:
        declared = harness.load(directory / "profiles.yaml", apply_overrides=False)
        non_writer = frozenset(name for name, p in declared.profiles.items() if p.kind in NON_WRITER_KINDS)
        return harness.role_profiles(declared), non_writer
    logger.warning("hermes/profiles.yaml not found in %s; using the pinned role map", ", ".join(map(str, HERMES_DIRS)))
    return dict(FALLBACK_ROLES), FALLBACK_NON_WRITER_PROFILES


ROLES, NON_WRITER_PROFILES = _load()


def reviewer_model_map() -> dict[str, str]:
    """Reviewer profile name to its model, from the declaration plus state/profile-overrides.yaml. Re-read on each call."""
    harness, directory = open_harness()
    if harness is None or directory is None:
        return dict(FALLBACK_REVIEWER_MODELS)
    declared = harness.load(directory / "profiles.yaml")
    found = {name: profile.model for name, profile in declared.profiles.items() if profile.kind == "reviewer"}
    return found or dict(FALLBACK_REVIEWER_MODELS)


def _agent_settings(session: Session) -> dict:
    # Looked up on the module so tests that patch proposal_writer_service._active_agent_settings still apply.
    from app.services import proposal_writer_service as pws

    return pws._active_agent_settings(session, "proposal_writer")


def profile_for(role: str, request=None, *, session: Session) -> str:
    """The profile that answers `role`. Not validated here; _resolve_llm_config checks the name and the allowlist.

    The agent config is read through `session`, the caller's own (WS15): there is no ad-hoc session and no default
    when the read fails.

    1. request.hermes_profile, for the writer role only (a request names the writer, never the other steps);
    2. the active proposal_writer AgentConfig's role_profiles[role];
    3. writer only, as before WS18: that config's hermes_profile, then HERMES_PROFILE;
    4. ROLES[role].
    """
    if role not in ROLES:
        raise ValueError(f"unknown model role {role!r}; known: {', '.join(sorted(ROLES))}")
    if role == "writer" and request is not None and (request.hermes_profile or "").strip():
        return request.hermes_profile.strip()
    settings = _agent_settings(session)
    overrides = settings.get("role_profiles")
    if isinstance(overrides, dict) and str(overrides.get(role) or "").strip():
        return str(overrides[role]).strip()
    if role == "writer":
        legacy = str(settings.get("hermes_profile") or "").strip() or str(get_settings().hermes_profile or "").strip()
        if legacy:
            return legacy
    return ROLES[role]


def writer_family_profiles() -> frozenset[str]:
    """Default writer profiles exclude extraction, artwork and review."""
    return frozenset(profile for role, profile in ROLES.items() if role not in {"art", "setup"}) - NON_WRITER_PROFILES
