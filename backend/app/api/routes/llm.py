"""LLM provider diagnostics. Never returns a key."""

import json
import urllib.error
import urllib.request

from fastapi import APIRouter, HTTPException

from app.core import config as app_config
from app.core.config import get_settings
from app.services import hermes_client
import app.services.proposal_writer_service as pws

router = APIRouter(prefix="/llm", tags=["llm"])

NOT_A_WRITER = "This profile is not an allowed writer profile (HERMES_WRITER_PROFILES)."


def _probe(url: str, api_key: str | None, timeout: float = 10.0) -> tuple[int | None, object, str | None]:
    """GET url; return (status, parsed json or None, error class name)."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            try:
                return response.status, json.loads(body or b"null"), None
            except ValueError:
                return response.status, None, None
    except urllib.error.HTTPError as exc:
        return exc.code, None, None
    except Exception as exc:  # unreachable host, timeout, refused
        return None, None, type(exc).__name__


@router.get("/hermes/health")
def hermes_health(profile: str | None = None) -> dict:
    """Is the Hermes gateway reachable, does the profile accept our key, is it tool-less, and may Proposer write with it?

    It applies the predicates of hermes_client.preflight (a model is advertised, the toolsets are reported, and none is
    enabled; a toolset entry that is not an object counts as enabled) and the resolver's writer allowlist
    (HERMES_WRITER_PROFILES; /toolsets cannot show a profile's MCP servers), so a green result means the writer accepts
    the profile.
    """
    settings = get_settings()
    default_profile = pws.default_hermes_profile()
    profile = (profile or default_profile).strip()
    if not pws.HERMES_PROFILE_RE.match(profile):
        raise HTTPException(status_code=422, detail="Invalid Hermes profile name.")
    api_key = app_config.get_hermes_api_key()
    writer_allowed = profile in app_config.writer_profiles()
    result: dict[str, object] = {
        "api_base": settings.hermes_api_base,
        "profile": profile,
        "default_profile": default_profile,
        "key_configured": bool(api_key),
        "profile_url": None,
        "gateway_health": None,
        "models_status": None,
        "models": [],
        "toolsets_status": None,
        "tools_enabled": None,
        "writer_allowed": writer_allowed,
        "ok": False,
    }
    cap, source = hermes_client.message_cap()
    result["message_cap_chars"] = cap
    result["message_cap_source"] = source
    # fresh | stale | absent | unreadable | missing: a "default" cap with a stale or absent manifest is a lost
    # attestation (refresh the host manifest), not an unpatched gateway.
    result["message_cap_manifest"] = hermes_client.manifest_cap()[1]
    if not settings.hermes_api_base:
        result["errors"] = ["HERMES_API_BASE is not set."] + ([] if writer_allowed else [NOT_A_WRITER])
        return result
    profile_url = pws._hermes_base_url(settings.hermes_api_base, profile)
    root = profile_url[: -len("/v1")] if profile == "default" else profile_url.split("/p/")[0]
    result["profile_url"] = profile_url
    status, _, error = _probe(f"{root}/health", None)
    result["gateway_health"] = status if status is not None else error
    status, body, error = _probe(f"{profile_url}/models", api_key)
    result["models_status"] = status if status is not None else error
    result["models"] = hermes_client.advertised_models(body)
    tools_status, tools_body, tools_error = _probe(f"{profile_url}/toolsets", api_key)
    result["toolsets_status"] = tools_status if tools_status is not None else tools_error
    if isinstance(tools_body, dict) and isinstance(tools_body.get("data"), list):
        result["tools_enabled"] = len(hermes_client.enabled_toolsets(tools_body))
    result["ok"] = (
        result["gateway_health"] == 200
        and result["models_status"] == 200
        and bool(result["models"])
        and result["toolsets_status"] == 200
        and result["tools_enabled"] == 0
        and writer_allowed
    )
    errors = []
    if not api_key:
        errors.append("No Hermes key configured (HERMES_API_KEY, or API_SERVER_KEY in HERMES_API_KEY_FILE).")
    if result["gateway_health"] != 200:
        errors.append("The gateway health check failed (is HERMES_API_BASE reachable from the backend?).")
    if status == 404:
        errors.append("The gateway does not serve this profile (multiplexing off, or the profile is not loaded).")
    elif status == 401 and api_key:
        errors.append("The gateway rejected the key for this profile (named profiles need their own API_SERVER_KEY).")
    if status is None:
        errors.append(f"The models route could not be reached ({error}).")
    elif status not in (200, 401, 404):
        errors.append(f"The models route answered HTTP {status}.")
    if status == 200 and not result["models"]:
        errors.append("The profile advertises no model.")
    if status == 200 and result["tools_enabled"] is None:
        errors.append("The profile did not report its toolsets.")
    if result["tools_enabled"]:
        errors.append("This profile has tools enabled; Proposer writes only through tool-less profiles.")
    if not writer_allowed:
        errors.append(NOT_A_WRITER)
    if errors:
        result["errors"] = errors
    return result
