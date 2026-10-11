"""LLM provider diagnostics. Never returns a key."""

import json
import urllib.error
import urllib.request

from fastapi import APIRouter, HTTPException

from app.core import config as app_config
from app.core.config import get_settings
import app.services.proposal_writer_service as pws

router = APIRouter(prefix="/llm", tags=["llm"])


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
    """Is the Hermes gateway reachable, and does the selected profile accept our key?"""
    settings = get_settings()
    profile = (profile or pws._active_agent_settings("proposal_writer").get("hermes_profile") or settings.hermes_profile or "default").strip()
    if not pws.HERMES_PROFILE_RE.match(profile):
        raise HTTPException(status_code=422, detail="Invalid Hermes profile name.")
    api_key = app_config.get_hermes_api_key()
    result: dict[str, object] = {
        "api_base": settings.hermes_api_base,
        "profile": profile,
        "key_configured": bool(api_key),
        "profile_url": None,
        "gateway_health": None,
        "models_status": None,
        "models": [],
        "ok": False,
    }
    if not settings.hermes_api_base:
        result["errors"] = ["HERMES_API_BASE is not set."]
        return result
    profile_url = pws._hermes_base_url(settings.hermes_api_base, profile)
    root = profile_url[: -len("/v1")] if profile == "default" else profile_url.split("/p/")[0]
    result["profile_url"] = profile_url
    status, _, error = _probe(f"{root}/health", None)
    result["gateway_health"] = status if status is not None else error
    status, body, error = _probe(f"{profile_url}/models", api_key)
    result["models_status"] = status if status is not None else error
    if isinstance(body, dict):
        result["models"] = [m.get("id") for m in body.get("data", []) if isinstance(m, dict)]
    result["ok"] = result["gateway_health"] == 200 and result["models_status"] == 200
    errors = []
    if not api_key:
        errors.append("No Hermes key configured (HERMES_API_KEY, or API_SERVER_KEY in HERMES_API_KEY_FILE).")
    if result["gateway_health"] != 200:
        errors.append("The gateway health check failed (is HERMES_API_BASE reachable from the backend?).")
    if status == 404:
        errors.append("The gateway does not serve this profile (multiplexing off, or the profile is not loaded).")
    elif status == 401 and api_key:
        errors.append("The gateway rejected the key for this profile (named profiles need their own API_SERVER_KEY).")
    if errors:
        result["errors"] = errors
    return result
