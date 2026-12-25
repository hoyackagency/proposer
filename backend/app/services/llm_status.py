"""WS14: one object saying whether the model path is healthy. Reads the host manifest and makes one /health GET.

No model is called. The result is cached in-process for CACHE_SECONDS; tests call cache_clear(). Role profiles are
resolved through the caller's session (WS15): the route's request session, or the startup thread's own short one.
"""

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from app.core.config import get_settings
from app.schemas.adversarial import default_reviewers
from app.services import hermes_client, llm_roles, runtime_resolver
from app.services.adversarial import store as review_store
from app.services.proposal_writer_service import default_hermes_profile
from app.services.visuals.config import DEFAULT_SETTINGS as _VISUAL_DEFAULTS

logger = logging.getLogger(__name__)
CACHE_SECONDS = 60.0
_lock = threading.Lock()
_cache: dict[tuple, tuple[float, dict]] = {}


def cache_clear() -> None:
    with _lock:
        _cache.clear()


def _gateway_health(api_base: str | None) -> int | str | None:
    """HTTP status of GET <gateway root>/health, an exception class name, or None when no gateway is configured."""
    base = (api_base or "").strip().rstrip("/")
    if not base:
        return None
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{base}/healthz" if runtime_resolver.gateway_enabled() else f"{base}/health"), timeout=5.0) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception as exc:  # unreachable host, timeout, refused
        return type(exc).__name__


def _profile(name: str) -> dict:
    record = hermes_client.manifest_profile(name)
    return {
        "name": name,
        "attested": record is not None,
        "model": record.get("model") if record else None,
        "reasoning_effort": record.get("reasoning_effort") if record else None,
    }


def _role_profile(session, role: str) -> str:
    """The profile that answers `role`: the visuals defaults for art and judge (as art_director above), else llm_roles."""
    if role == "art":
        return _VISUAL_DEFAULTS["hermes_profile"]
    if role == "judge":
        return _VISUAL_DEFAULTS.get("judge_profile", "cover-judge")
    return llm_roles.profile_for(role, session=session)


def _role(session, role: str, verified_at: str | None) -> dict:
    """One role's attestation: attested only when the fresh manifest records its profile (missing or stale: false)."""
    profile = _safely(lambda: _role_profile(session, role), None)
    record = _safely(lambda: hermes_client.manifest_profile(profile), None) if profile else None
    return {
        "role": role,
        "profile": profile,
        "attested": record is not None,
        "model": record.get("model") if record else None,
        "verified_at": verified_at if record else None,
    }


def roles(session, verified_at: str | None = None) -> list[dict]:
    """Every role in llm_roles.ROLES with its profile's attestation. Uncached; the writer health route reads it too."""
    if verified_at is None:
        verified_at = _safely(_manifest, {}).get("verified_at")
    return [_role(session, role, verified_at) for role in llm_roles.ROLES]


def _manifest() -> dict:
    try:
        verified_at = float(json.loads(hermes_client.read_manifest_text())["verified_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"present": False, "age_seconds": None, "fresh": False, "verified_at": None}
    age = max(0.0, time.time() - verified_at)
    return {
        "present": True,
        "age_seconds": int(age),
        "fresh": age <= hermes_client.MANIFEST_MAX_AGE_SECONDS,
        "verified_at": datetime.fromtimestamp(verified_at, timezone.utc).isoformat(),
    }


def _safely(fn, fallback):
    """A failure in one piece of the status (database, manifest, gateway) must not fail the route."""
    try:
        return fn()
    except Exception as exc:
        logger.warning("llm status piece failed: %s", type(exc).__name__)
        return fallback


def _quarantined(session) -> list[dict]:
    """The quarantined reviewer seats. A failed read rolls the session back first: on Postgres a failed statement
    aborts the transaction, and the role reads that follow in the same session would fail with it."""
    try:
        return review_store.quarantined_profiles(session)
    except Exception:
        session.rollback()
        raise


def _writer_profile_name(session, settings) -> str | None:
    return default_hermes_profile(session) or settings.hermes_profile


def _build(session) -> dict:
    settings = get_settings()
    health = _safely(lambda: _gateway_health(settings.runtime_gateway_url or settings.hermes_api_base), None)
    cap, source = _safely(hermes_client.message_cap, (None, None))
    expected = [reviewer.profile for reviewer in default_reviewers()]
    missing = _safely(lambda: [name for name in expected if hermes_client.manifest_profile(name) is None], list(expected))
    writer_name = _safely(lambda: _writer_profile_name(session, settings), None)
    art_director = _safely(lambda: _profile(_VISUAL_DEFAULTS["hermes_profile"]),
                           {"name": _VISUAL_DEFAULTS["hermes_profile"], "attested": False, "model": None, "reasoning_effort": None})
    writer = (_safely(lambda: _profile(writer_name), {"name": writer_name, "attested": False, "model": None, "reasoning_effort": None})
              if writer_name else {"name": None, "attested": False, "model": None, "reasoning_effort": None})
    manifest = _safely(_manifest, {"present": False, "age_seconds": None, "fresh": False, "verified_at": None})
    return {
        "gateway": {"ok": health == 200, "health_status": health},
        "manifest": manifest,
        "message_cap": {"chars": cap, "source": source},
        "profiles": {
            "writer": writer,
            "art_director": art_director,
            # quarantined: seats that run no review until an operator clears them
            # (scripts/recover_adversarial_profile.py), each with when its last call ended.
            "reviewers": {"attested": len(expected) - len(missing), "expected": len(expected), "missing": missing,
                          "quarantined": _safely(lambda: _quarantined(session), [])},
        },
        # WS18: every model step's role and the profile that answers it (llm_roles.ROLES order).
        "roles": roles(session, manifest["verified_at"]),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def status(session) -> dict:
    binding = runtime_resolver.current_binding()
    key = (runtime_resolver.gateway_enabled(), binding, session.info.get("organization_id"),
           session.info.get("membership_id"), session.info.get("private_only"))
    with _lock:
        cached = _cache.get(key)
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
    with hermes_client.runtime_manifest_snapshot(passive=True):
        result = _build(session)
    with _lock:
        # Keep memory bounded on a long-running multi-tenant service.
        if key not in _cache and len(_cache) >= 512:
            del _cache[next(iter(_cache))]
        _cache[key] = (time.monotonic(), result)
    return result


def for_people(session) -> dict:
    """Whether the AI service can write and review now, for anyone signed in: two words and no profile or model name.
    It is the cached status() above, so it costs nothing more.

    Both need the gateway to answer. Writing also needs the writer's profile attested; reviews need one attested
    reviewer that is not on hold. In runtime-gateway mode the manifest is the caller's own runtime's, and status() reads
    it only when a call fetched it in the last minutes. Without it nothing is known against a profile: a runtime that
    sleeps wakes for the next draft, so that is not called an outage."""
    found = status(session)
    profiles, reviewers = found["profiles"], found["profiles"]["reviewers"]
    unread = runtime_resolver.gateway_enabled() and not found["manifest"]["present"]
    on_hold = {seat["profile"] for seat in reviewers["quarantined"]}
    missing = set() if unread else set(reviewers["missing"])
    reviewer = any(each.profile not in on_hold | missing for each in default_reviewers())

    def word(ready: bool) -> str:
        return "ready" if found["gateway"]["ok"] and ready else "unavailable"

    return {"writing": word(unread or profiles["writer"]["attested"]), "reviews": word(reviewer),
            "checked_at": found["checked_at"]}
