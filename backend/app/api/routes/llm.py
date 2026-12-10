"""LLM provider diagnostics. Never returns a key."""

import json
import math
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from sqlmodel import select

from app.core import config as app_config
from app.core.config import get_settings
from app.api.deps import SessionDep
from app.models.llm_call import LlmCall
from app.services import hermes_client, llm_status, runtime_resolver
import app.services.proposal_writer_service as pws

router = APIRouter(prefix="/llm", tags=["llm"])

NOT_A_WRITER = "This profile is not an allowed writer profile (HERMES_WRITER_PROFILES)."


def _probe(url: str, api_key: str | None, timeout: float = 10.0) -> tuple[int | None, object, str | None]:
    """GET url; return (status, parsed json or None, error class name)."""
    request = urllib.request.Request(url)
    if api_key:
        request.add_unredirected_header("Authorization", f"Bearer {api_key}")
        for name, value in hermes_client.transport_headers(url).items():
            request.add_unredirected_header(name, value)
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
def hermes_health(session: SessionDep, request: Request, profile: str | None = None) -> dict:
    """Is the Hermes gateway reachable, does the profile accept our key, is it tool-less, and may Proposer write with it?

    It applies the predicates of hermes_client.preflight (a model is advertised, the toolsets are reported, and none is
    enabled; a toolset entry that is not an object counts as enabled) and the resolver's writer allowlist
    (HERMES_WRITER_PROFILES; /toolsets cannot show a profile's MCP servers), so a green result means the writer accepts
    the profile.
    """
    # In runtime-gateway mode (staging 04) it probes the signed-in caller's own runtime. The docstring above is the
    # OpenAPI description the fe schema pin hashes; keep it as it is.
    with runtime_resolver.bind_caller(request):
        deadline = time.monotonic() + 205
        with hermes_client.runtime_manifest_snapshot(passive=False):
            return _hermes_health(session, profile, deadline=deadline)


def _hermes_health(session, profile: str | None, *, deadline: float | None = None) -> dict:
    """The check behind hermes_health (described there), against the bound route in runtime-gateway mode."""
    settings = get_settings()
    default_profile = pws.default_hermes_profile(session)
    profile = (profile or default_profile).strip()
    if not pws.HERMES_PROFILE_RE.match(profile):
        raise HTTPException(status_code=422, detail="Invalid Hermes profile name.")
    api_base, api_key, route_error = settings.hermes_api_base, app_config.get_hermes_api_key(), None
    target = None
    if runtime_resolver.gateway_enabled():
        try:
            target = runtime_resolver.current_target(wait=False)
            api_base, api_key = target.base, target.bearer()
        except (runtime_resolver.RuntimeNotRunning, runtime_resolver.RuntimeUnbound) as exc:
            api_base, api_key, route_error = None, None, str(exc)
    writer_allowed = profile in app_config.writer_profiles()
    result: dict[str, object] = {
        "api_base": api_base,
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
    # WS18: the host manifest's attestation of this profile and of every role's profile. Required for ok only when
    # HERMES_REQUIRE_ATTESTATION is set (as the resolver requires it).
    result["attested"] = hermes_client.manifest_profile(profile) is not None
    result["roles"] = llm_status.roles(session)
    attestation_ok = result["attested"] or not settings.hermes_require_attestation
    if not api_base:
        result["errors"] = [route_error or "HERMES_API_BASE is not set."] + ([] if writer_allowed else [NOT_A_WRITER])
        return result
    profile_url = pws._hermes_base_url(api_base, profile)
    root = profile_url[: -len("/v1")] if profile == "default" else profile_url.split("/p/")[0]
    result["profile_url"] = profile_url
    def probe(url, key):
        if target is None:
            return _probe(url, key)
        remaining = deadline - time.monotonic() if deadline is not None else 205
        if remaining <= 0:
            return None, None, "TimeoutError"
        return _probe(url, target.bearer(), timeout=min(remaining, hermes_client.RUNTIME_PREFLIGHT_READ_SECONDS))

    status, _, error = probe(f"{root}/health", None)
    result["gateway_health"] = status if status is not None else error
    status, body, error = probe(f"{profile_url}/models", api_key)
    result["models_status"] = status if status is not None else error
    result["models"] = hermes_client.advertised_models(body)
    tools_status, tools_body, tools_error = probe(f"{profile_url}/toolsets", api_key)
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
        and attestation_ok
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
    if not attestation_ok:
        errors.append(hermes_client.unattested_message(profile, "writer"))
    if errors:
        result["errors"] = errors
    return result


USAGE_ROW_LIMIT = 50_000
_RELATIVE = re.compile(r"^(\d+)([dh])$")


def _parse_moment(value: str, name: str) -> datetime:
    """ISO-8601 or <n>d / <n>h (that long ago) as an aware UTC moment (a naive ISO value is read as UTC); anything else is a 422."""
    text = value.strip()
    match = _RELATIVE.match(text)
    if match:
        amount = int(match.group(1))
        try:
            delta = timedelta(days=amount) if match.group(2) == "d" else timedelta(hours=amount)
        except OverflowError:
            raise HTTPException(status_code=422, detail=f"{name} is out of range.") from None
        try:
            return datetime.now(timezone.utc) - delta
        except OverflowError:
            raise HTTPException(status_code=422, detail=f"{name} is out of range.") from None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{name} must be ISO-8601 or <n>d / <n>h.") from None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _percentile(values: list[int], fraction: float) -> int:
    """Nearest-rank percentile; 0 for an empty list."""
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _group(rows: list[LlmCall], key: str, label) -> list[dict]:
    buckets: dict[str, list[LlmCall]] = defaultdict(list)
    for row in rows:
        buckets[label(row)].append(row)
    groups = [
        {
            key: name,
            "calls": len(items),
            "total_tokens": sum(r.total_tokens or 0 for r in items),
            "latency_ms_p50": _percentile([r.latency_ms for r in items if r.outcome == "ok"], 0.5),
            "errors": sum(1 for r in items if r.outcome != "ok"),
        }
        for name, items in buckets.items()
    ]
    return sorted(groups, key=lambda g: (-g["total_tokens"], g[key]))


@router.get("/usage")
def llm_usage(
    session: SessionDep, since: str = "7d", until: str | None = None, proposal_id: UUID | None = None
) -> dict:
    """Measured model usage from the llm_call ledger over a window, grouped by caller, profile and model."""
    start = _parse_moment(since, "since")
    end = _parse_moment(until, "until") if until else None
    query = select(LlmCall).where(LlmCall.started_at >= start)
    if end is not None:
        query = query.where(LlmCall.started_at < end)
    if proposal_id is not None:
        query = query.where(LlmCall.proposal_id == proposal_id)
    rows = list(session.exec(query.order_by(LlmCall.started_at.desc()).limit(USAGE_ROW_LIMIT + 1)).all())
    truncated = len(rows) > USAGE_ROW_LIMIT
    rows = rows[:USAGE_ROW_LIMIT]
    ok_latencies = [r.latency_ms for r in rows if r.outcome == "ok"]
    return {
        "window": {
            "since": start.isoformat(),
            "until": end.isoformat() if end else None,
            "proposal_id": str(proposal_id) if proposal_id else None,
        },
        "totals": {
            "calls": len(rows),
            "prompt_tokens": sum(r.prompt_tokens or 0 for r in rows),
            "completion_tokens": sum(r.completion_tokens or 0 for r in rows),
            "reasoning_tokens": sum(r.reasoning_tokens or 0 for r in rows),
            "total_tokens": sum(r.total_tokens or 0 for r in rows),
            "errors": sum(1 for r in rows if r.outcome != "ok"),
            "latency_ms": {"p50": _percentile(ok_latencies, 0.5), "p95": _percentile(ok_latencies, 0.95)},
        },
        "by_caller": _group(rows, "caller", lambda r: r.caller),
        "by_profile": _group(rows, "profile", lambda r: r.profile),
        "by_model": _group(rows, "model", lambda r: r.effective_model or r.requested_model),
        "truncated": truncated,
    }


@router.get("/usage/calls")
def llm_usage_calls(
    session: SessionDep,
    proposal_id: UUID | None = None,
    panel_id: UUID | None = None,
    agent_run_id: UUID | None = None,
    limit: int = 200,
) -> list[LlmCall]:
    """Ledger rows newest first, for one proposal, review panel or writer run. error is redacted at write time."""
    query = select(LlmCall)
    if proposal_id is not None:
        query = query.where(LlmCall.proposal_id == proposal_id)
    if panel_id is not None:
        query = query.where(LlmCall.panel_id == panel_id)
    if agent_run_id is not None:
        query = query.where(LlmCall.agent_run_id == agent_run_id)
    return list(session.exec(query.order_by(LlmCall.started_at.desc()).limit(max(1, min(limit, 1000)))).all())


@router.get("/status")
def llm_status_route(session: SessionDep, request: Request) -> dict:
    """Gateway health, manifest age, message cap, which writer/art-director/reviewer profiles are attested, which
    reviewer seats are quarantined (profiles.reviewers.quarantined), and roles: every model step's role, its profile and
    that profile's attestation. Cached for 60 s; no model is called."""
    with runtime_resolver.bind_caller(request):
        return llm_status.status(session)
