"""WS18: which Hermes profile answers each Proposer model step.

Every step has a role (estimator, pricing, writer, ...) and every role has one specialist profile, declared in
hermes/profiles.yaml at the repo root (/app/hermes in the image). ROLES is read from that file through
hermes/harness.py; FALLBACK_ROLES is the same map pinned here (a test keeps the two equal) for a runtime without the
file. Proposer still owns each step's instructions; the profile owns the expertise and the model.
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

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
    "art": "art-director",
}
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
    "thunderstaff.stage_one": ("writer",),
    "gov.narrative": ("gov",),
    "gov.connectors": ("gov",),
    "gov.cost": ("pricing",),
    "engine.milestones": ("writer",),
    "review.revision": ("revision",),
    "review.answers": ("revision",),
    "review.audit": ("auditor",),
    "visuals.scenes": ("art",),
}


def _load_roles() -> dict[str, str]:
    """Role -> profile from the first hermes/profiles.yaml found; the pinned copy when there is none."""
    for directory in HERMES_DIRS:
        if (directory / "profiles.yaml").is_file() and (directory / "harness.py").is_file():
            # Loaded by path: hermes/ is not an installed package, and the backend's sys.path need not hold the root.
            spec = importlib.util.spec_from_file_location("_proposer_hermes_harness", directory / "harness.py")
            harness = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(harness)
            return harness.role_profiles(harness.load(directory / "profiles.yaml"))
    logger.warning("hermes/profiles.yaml not found in %s; using the pinned role map", ", ".join(map(str, HERMES_DIRS)))
    return dict(FALLBACK_ROLES)


ROLES: dict[str, str] = _load_roles()


def _agent_settings() -> dict:
    # Looked up on the module so tests that patch proposal_writer_service._active_agent_settings still apply.
    from app.services import proposal_writer_service as pws

    return pws._active_agent_settings("proposal_writer")


def profile_for(role: str, request=None) -> str:
    """The profile that answers `role`. Not validated here; _resolve_llm_config checks the name and the allowlist.

    1. request.hermes_profile, for the writer role only (a request names the writer, never the other steps);
    2. the active proposal_writer AgentConfig's role_profiles[role];
    3. writer only, as before WS18: that config's hermes_profile, then HERMES_PROFILE;
    4. ROLES[role].
    """
    if role not in ROLES:
        raise ValueError(f"unknown model role {role!r}; known: {', '.join(sorted(ROLES))}")
    if role == "writer" and request is not None and (request.hermes_profile or "").strip():
        return request.hermes_profile.strip()
    settings = _agent_settings()
    overrides = settings.get("role_profiles")
    if isinstance(overrides, dict) and str(overrides.get(role) or "").strip():
        return str(overrides[role]).strip()
    if role == "writer":
        legacy = str(settings.get("hermes_profile") or "").strip() or str(get_settings().hermes_profile or "").strip()
        if legacy:
            return legacy
    return ROLES[role]


def role_profile_names() -> frozenset[str]:
    """Every profile a role defaults to."""
    return frozenset(ROLES.values())
