"""One JSON chat call to a named Hermes profile on the gateway (OpenAI-compatible).

Every new LLM call in Proposer goes through a Hermes profile (owner rule, 2026-10-13); this is the
shared client. The key never appears in messages, logs or exceptions.
"""

from __future__ import annotations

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
