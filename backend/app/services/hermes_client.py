"""One JSON chat call to a named Hermes profile on the gateway (OpenAI-compatible).

Every new LLM call in Proposer goes through a Hermes profile (owner rule, 2026-10-13); this is the
shared client. The key never appears in messages, logs or exceptions.
"""

from __future__ import annotations

import re
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.core.config import get_hermes_api_key, get_settings

M = TypeVar("M", bound=BaseModel)


class HermesError(RuntimeError):
    """A Hermes call failed. The message is safe to show to the owner."""


def extract_json(raw: str) -> str:
    """The text from the first { to the last } (the writer's existing rule)."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("the reply contains no JSON object")
    return raw[start : end + 1]


def profile_url(profile: str) -> str:
    from app.services.proposal_writer_service import HERMES_PROFILE_RE, _hermes_base_url

    if not HERMES_PROFILE_RE.match(profile or ""):
        raise HermesError(f"Invalid Hermes profile name: {profile!r}")
    try:
        return _hermes_base_url(get_settings().hermes_api_base, profile) + "/chat/completions"
    except RuntimeError as exc:
        raise HermesError(str(exc)) from exc


REDACTION = re.compile(r'(?i)(bearer\s+|(?:api[_-]?key|token|secret)\s*[=:]\s*)[^\s"\x27,}]+')


def redact(text: str) -> str:
    """Remove the gateway key and anything shaped like a credential from text bound for a log, a run or an error."""
    key = get_hermes_api_key()
    if key:
        text = text.replace(key, "[REDACTED]")
    return REDACTION.sub(r"\1[REDACTED]", text)


def preflight(profile: str, *, timeout: float = 10.0, transport: httpx.BaseTransport | None = None) -> str:
    """Confirm the profile is served and tool-less before the first model call; return its advertised model alias.

    Two GETs on the profile route: /models must list a model, /toolsets must list no enabled toolset (an entry that
    is not an object counts as enabled: the check fails closed). Memory is a profile setting the gateway does not
    expose; the provisioning script enforces it.
    """
    key = get_hermes_api_key()
    if not key:
        raise HermesError("The Hermes gateway credential is not configured (HERMES_API_KEY or the mounted Hermes env file).")
    base = profile_url(profile)[: -len("/chat/completions")]
    headers = {"Authorization": f"Bearer {key}"}
    with httpx.Client(timeout=timeout, transport=transport) as http:
        models = _get(http, base + "/models", headers, profile)
        advertised = models.get("data")
        aliases = [m.get("id") for m in advertised if isinstance(m, dict) and m.get("id")] if isinstance(advertised, list) else []
        if not aliases:
            raise HermesError(f"Hermes profile '{profile}' advertises no model.")
        toolsets = _get(http, base + "/toolsets", headers, profile)
        listed = toolsets.get("data")
        if not isinstance(listed, list):
            raise HermesError(f"Hermes profile '{profile}' did not report its toolsets.")
        if any(not isinstance(t, dict) or t.get("enabled") for t in listed):
            raise HermesError(f"Hermes profile '{profile}' has tools enabled; Proposer writes only through tool-less profiles.")
    return str(aliases[0])


def _get(http: httpx.Client, url: str, headers: dict[str, str], profile: str) -> dict:
    try:
        response = http.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        raise HermesError("Hermes did not answer before the timeout.") from exc
    except httpx.HTTPError as exc:
        raise HermesError(f"Hermes is unreachable ({type(exc).__name__}).") from exc
    if response.status_code == 404:
        raise HermesError(f"Hermes profile '{profile}' is not served by the gateway: provision it and restart the gateway.")
    if response.status_code == 401:
        raise HermesError(f"The gateway rejected the credential for Hermes profile '{profile}'.")
    if response.status_code != 200:
        raise HermesError(f"Hermes returned HTTP {response.status_code} for {url.rsplit('/', 1)[-1]}; check the profile and the gateway.")
    try:
        body = response.json()
    except ValueError as exc:
        raise HermesError("Hermes returned an unexpected response shape.") from exc
    return body if isinstance(body, dict) else {}


def chat_json(profile: str, system: str, user: str, model_cls: type[M], *, timeout: float,
              transport: httpx.BaseTransport | None = None) -> M:
    """Ask a Hermes profile for one JSON object that validates as model_cls.

    One retry sends the validation problem back; a second invalid reply raises HermesError.
    """
    key = get_hermes_api_key()
    if not key:
        raise HermesError("The Hermes gateway credential is not configured (HERMES_API_KEY or the mounted Hermes env file).")
    url = profile_url(profile)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    with httpx.Client(timeout=timeout, transport=transport) as http:
        for attempt in (1, 2):
            raw = _complete(http, url, key, messages)
            try:
                return model_cls.model_validate_json(extract_json(raw))
            except (ValueError, ValidationError) as exc:
                problem = _brief(exc)
                if attempt == 2:
                    raise HermesError(f"Hermes profile {profile} returned invalid JSON twice: {problem}") from exc
                messages = [*messages, {"role": "assistant", "content": raw},
                            {"role": "user", "content": f"That reply was not valid: {problem}. Reply again with only the corrected JSON object."}]
    raise AssertionError("unreachable")


def _complete(http: httpx.Client, url: str, key: str, messages: list[dict]) -> str:
    body = {"model": get_settings().hermes_model_alias, "messages": messages, "tools": [], "tool_choice": "none"}
    try:
        response = http.post(url, json=body, headers={"Authorization": f"Bearer {key}"})
    except httpx.TimeoutException as exc:
        raise HermesError("Hermes did not answer before the timeout.") from exc
    except httpx.HTTPError as exc:
        raise HermesError(f"Hermes is unreachable ({type(exc).__name__}).") from exc
    if response.status_code != 200:
        raise HermesError(f"Hermes returned HTTP {response.status_code}; check the profile and the gateway credential.")
    try:
        choice = response.json()["choices"][0]
        content = choice["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HermesError("Hermes returned an unexpected response shape.") from exc
    if choice.get("finish_reason") != "stop":
        raise HermesError(f"Hermes stopped early (finish_reason={choice.get('finish_reason')!r}).")
    if not isinstance(content, str) or not content.strip():
        raise HermesError("Hermes returned an empty reply.")
    return content


def _brief(exc: Exception) -> str:
    return " ".join(str(exc).split())[:500]
