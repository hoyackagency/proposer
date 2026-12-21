"""One JSON chat call to a named Hermes profile on the gateway (OpenAI-compatible).

Every new LLM call in Proposer goes through a Hermes profile (owner rule, 2026-10-13); this is the
shared client. The key never appears in messages, logs or exceptions.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.core.config import get_hermes_api_key, get_settings
from app.services import private_runtime

M = TypeVar("M", bound=BaseModel)

UPSTREAM_MESSAGE_CAP = 65_536  # gateway/platforms/api_server.py MAX_NORMALIZED_TEXT_LENGTH on upstream Hermes
MANIFEST_MAX_AGE_SECONDS = 86_400  # the host manifest's shelf life, for the cap here and the reviewer preflight
# The one remedy sentence every cap refusal ends with (the shared client here and the panel's start-time check).
MESSAGE_CAP_REMEDY = (
    "Raise the gateway constant (api_server MAX_NORMALIZED_TEXT_LENGTH) and refresh the host manifest, "
    "or shorten the input."
)
_TEXT_PART_TYPES = {"text", "input_text", "output_text"}

# The llm_call ledger's outcome strings for a failed call; a HermesError carries the same string in `outcome`, so the
# row and the exception cannot disagree. ("ok" is the ledger's word for a good call.) OUTCOME_ERROR is the catch-all for
# a failure with no kind of its own: an unexpected exception, or a HermesError raised outside _complete.
OUTCOME_TIMEOUT = "timeout"
OUTCOME_UNREACHABLE = "unreachable"
OUTCOME_RATE_LIMITED = "rate_limited"
OUTCOME_GATEWAY_ERROR = "gateway_error"
OUTCOME_HTTP_ERROR = "http_error"
# A 500 or 502 from the transport with no usage and no gateway failure flag: a rolling restart of LiteLLM or the runtime
# gateway cut the call in transit (10-20). Not in RETRYABLE_OUTCOMES: a background write is requeued once, later.
OUTCOME_TRANSPORT_INTERRUPTED = "transport_interrupted"
OUTCOME_BAD_SHAPE = "bad_shape"
OUTCOME_EMPTY = "empty"
OUTCOME_REFUSED = "refused"
OUTCOME_ERROR = "error"
# The outcomes a later attempt may get past: the gateway gave up on the run, was at its concurrency limit, or could not
# be reached. A timeout is not one of them (the gateway keeps running a request the client abandoned) and the rest
# would fail the same way again.
RETRYABLE_OUTCOMES = frozenset({OUTCOME_GATEWAY_ERROR, OUTCOME_RATE_LIMITED, OUTCOME_UNREACHABLE})
# The most seconds one call spends waiting out the gateway's concurrency limit (HTTP 429) before reporting it.
RATE_LIMIT_WAIT_BUDGET_SECONDS = 60
# Includes the full gateway envelope for one setup source window, before JSON or schema validation.
SETUP_REPLY_MAX_BYTES = 1024 * 1024


class HermesError(RuntimeError):
    """A Hermes call failed. The message is safe to show to the owner. `outcome` names the kind of failure (an
    OUTCOME_* string, also the ledger row's); RETRYABLE_OUTCOMES holds the kinds worth another attempt."""

    def __init__(self, *args: object, outcome: str = OUTCOME_ERROR) -> None:
        super().__init__(*args)
        self.outcome = outcome


class HermesTransportInterrupted(HermesError):
    """The connection to Hermes was cut while the call ran (a 500 or 502 that is neither a stopped runtime nor the
    gateway's own failure, with no usage reported). A background write requeues once on it (write_jobs)."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args, outcome=OUTCOME_TRANSPORT_INTERRUPTED)


class HermesInvalidReply(HermesError):
    """The gateway answered but the reply stayed invalid after every correction request (as opposed to a call that
    failed: a timeout, a gateway error, a refusal)."""


class HermesMessageTooLarge(HermesError):
    """A chat message longer than the gateway passes through whole. Raised before anything is sent."""

    def __init__(self, *args: object) -> None:
        super().__init__(*args, outcome=OUTCOME_REFUSED)


def message_text_length(content) -> int:
    """The text the gateway's normaliser keeps for one message: a string as is; a list of parts becomes the
    text parts joined with newlines (non-text parts are dropped); anything else is its str()."""
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and str(item.get("type") or "").strip().lower() in _TEXT_PART_TYPES:
                text = item.get("text")
                if text:
                    parts.append(str(text))
        return len("\n".join(parts))
    return len(str(content))


MANIFEST_CACHE_SECONDS = 300
# The authenticated KEDA interceptor can wait up to 180 seconds for a cold pod.
RUNTIME_PREFLIGHT_READ_SECONDS = 195.0
_manifests: dict[object, tuple[float, str]] = {}
_manifest_lock = threading.Lock()
_manifest_snapshot: ContextVar[str | OSError | None] = ContextVar("hermes_manifest_snapshot", default=None)


@contextlib.contextmanager
def runtime_manifest_snapshot(*, passive: bool):
    """Share one tenant's manifest across a multi-profile status response, including failures."""
    from app.services import runtime_resolver

    if not runtime_resolver.gateway_enabled():
        yield
        return
    if passive:
        binding = runtime_resolver.current_binding()
        with _manifest_lock:
            cached = _manifests.get(binding.membership_id) if binding else None
        value = (cached[1] if cached and time.monotonic() - cached[0] < MANIFEST_CACHE_SECONDS
                 else FileNotFoundError("No recently fetched manifest for this membership."))
    else:
        try:
            value = read_manifest_text()
        except OSError as exc:
            value = exc
    token = _manifest_snapshot.set(value)
    try:
        yield
    finally:
        _manifest_snapshot.reset(token)


def read_manifest_text() -> str:
    """The review manifest. Static mode: the host file (FileNotFoundError when absent). Runtime-gateway mode (staging
    plan 4): GET <runtime>/.northstar/review-manifest of the bound runtime, cached 300 s per runtime; a 404 is
    FileNotFoundError, an unbound call or any other failure OSError (so readers count it unreadable, never raise)."""
    from app.services import runtime_resolver

    snapshot = _manifest_snapshot.get()
    if isinstance(snapshot, OSError):
        raise type(snapshot)(str(snapshot))
    if snapshot is not None:
        return snapshot
    if not runtime_resolver.gateway_enabled():
        return Path(get_settings().hermes_review_manifest_file).read_text()
    try:
        target = runtime_resolver.current_target(wait=False)  # an optional read never waits for a stopped runtime
    except (runtime_resolver.RuntimeUnbound, runtime_resolver.RuntimeNotRunning) as exc:
        raise OSError(str(exc)) from exc
    with _manifest_lock:
        cached = _manifests.get(target.runtime_id)
    if cached is not None and time.monotonic() - cached[0] < MANIFEST_CACHE_SECONDS:
        return cached[1]
    try:
        url = target.base + "/.northstar/review-manifest"
        response = httpx.get(url, headers={"Authorization": f"Bearer {target.bearer()}", **transport_headers(url)},
                             timeout=httpx.Timeout(10.0, read=RUNTIME_PREFLIGHT_READ_SECONDS))
    except httpx.HTTPError as exc:
        raise OSError(f"The runtime's review manifest is unreachable ({type(exc).__name__}).") from exc
    if response.status_code == 404:
        raise FileNotFoundError("The runtime serves no review manifest.")
    if response.status_code != 200:
        raise OSError(f"The runtime's review manifest answered HTTP {response.status_code}.")
    with _manifest_lock:
        _manifests[target.runtime_id] = (time.monotonic(), response.text)
    return response.text


def forget_manifests() -> None:
    with _manifest_lock:
        _manifests.clear()


def transport_headers(url: str) -> dict[str, str]:
    """Select the edge transport only for a bound RPC on the configured runtime gateway."""
    from app.services import runtime_resolver

    settings = get_settings()
    gateway = settings.runtime_gateway_url
    if (
        settings.proposer_runtime_transport == "litellm"
        and gateway
        and runtime_resolver.current_binding() is not None
        and url.startswith(gateway + "/")
        and _RUNTIME_PATH.match(url[len(gateway):])
    ):
        return {"X-Northstar-Transport": "proposer-v1"}
    return {}


def hermes_route() -> tuple[str | None, str]:
    """(api base, bearer) for a Hermes call. Static mode: HERMES_API_BASE and the gateway key, as before. Runtime-
    gateway mode: the bound proposal owner's (or member's) runtime and a short token for it."""
    from app.services import runtime_resolver

    try:
        target = runtime_resolver.current_target()
    except (runtime_resolver.RuntimeUnbound, runtime_resolver.RuntimeNotRunning) as exc:
        raise HermesError(str(exc), outcome=OUTCOME_REFUSED) from None
    if target is None:
        key = _gateway_key()
        return get_settings().hermes_api_base, key
    return target.base, target.bearer()


def _runtime_bearer() -> Callable[[], str] | None:
    """In runtime-gateway mode, how to take a fresh token for the bound runtime; None in static mode."""
    from app.services import runtime_resolver

    if not runtime_resolver.gateway_enabled():
        return None
    return lambda: hermes_route()[1]


_RUNTIME_PATH = re.compile(r"/r/([0-9a-fA-F-]{36})(?:/|$)")


def _runtime_stopped(url: str, status: int, data: object) -> HermesError | None:
    """The gateway's 503 runtime_not_running: forget the runtime as running and say so."""
    if status != 503 or not isinstance(data, dict) or data.get("error") != "runtime_not_running":
        return None
    from app.services import runtime_resolver

    match = _RUNTIME_PATH.search(url)
    if match:
        runtime_resolver.mark_not_running(uuid.UUID(match.group(1)))
    state = data.get("state")
    return HermesError(f"Your Hermes runtime stopped (state: {state if isinstance(state, str) else 'unknown'}). "
                       "Try again in a few minutes.", outcome=OUTCOME_UNREACHABLE)


def manifest_cap() -> tuple[int | None, str]:
    """(attested characters or None, manifest state). The host manifest's gateway value and how far it can be
    trusted: "fresh" (younger than MANIFEST_MAX_AGE_SECONDS with a positive integer value), "stale" (older),
    "absent" (no file), "unreadable" (not a JSON object with a verified_at) or "missing" (fresh, but no positive
    integer value: an older schema, a null attestation or a gateway section that is not an object)."""
    try:
        manifest = json.loads(read_manifest_text())
        age = time.time() - float(manifest["verified_at"])
    except FileNotFoundError:
        return None, "absent"
    except (OSError, ValueError, KeyError, TypeError):
        return None, "unreadable"
    gateway = manifest.get("gateway")
    value = gateway.get("api_server_max_normalized_text_length") if isinstance(gateway, dict) else None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        value = None
    if age > MANIFEST_MAX_AGE_SECONDS:
        return value, "stale"
    return value, "fresh" if value else "missing"


def manifest_profile(profile: str) -> dict | None:
    """The fresh host manifest's record for a profile, or None (absent, unreadable, stale or no such profile).
    Same freshness rule as manifest_cap()."""
    try:
        manifest = json.loads(read_manifest_text())
        if time.time() - float(manifest["verified_at"]) > MANIFEST_MAX_AGE_SECONDS:
            return None
        record = manifest["profiles"][profile]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return record if isinstance(record, dict) else None


def unattested_message(profile: str, role: str) -> str:
    return (f"Hermes profile '{profile}' for the {role} step is not attested; "
            "run python hermes/bootstrap.py --check on the Hermes host.")


def require_attested(profile: str, role: str) -> None:
    """With HERMES_REQUIRE_ATTESTATION, a RuntimeError unless the fresh host manifest attests `profile` (the profile
    that answers the `role` step). The step fails; nothing falls back to another profile. Off: no check."""
    if get_settings().hermes_require_attestation and manifest_profile(profile) is None:
        raise RuntimeError(unattested_message(profile, role))


def message_cap() -> tuple[int, str]:
    """(characters, source). The host attestation's gateway value when the manifest is fresh, else the upstream
    default; HERMES_MAX_MESSAGE_CHARS may only lower it. Sources: manifest, default, override."""
    attested, state = manifest_cap()
    cap, source = (attested, "manifest") if state == "fresh" else (UPSTREAM_MESSAGE_CAP, "default")
    override = get_settings().hermes_max_message_chars
    if override and override < cap:
        cap, source = override, "override"
    return cap, source


def check_message_sizes(messages, cap: int | None = None, source: str | None = None) -> None:
    """Raise HermesMessageTooLarge for the first message whose text exceeds the cap. Nothing is sent.

    Without a cap the current message_cap() is used. The error names the cap's source when it is known: derived
    here, or passed by a caller that read message_cap() itself."""
    if cap is None:
        cap, source = message_cap()
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    for index, message in enumerate(messages or []):
        if isinstance(message, dict):
            role, content = message.get("role", "unknown"), message.get("content")
        else:
            role, content = getattr(message, "role", "unknown"), getattr(message, "content", None)
        length = message_text_length(content)
        if length > cap:
            raise HermesMessageTooLarge(
                f"The {role} message #{index + 1} is {length:,} characters; the Hermes gateway passes at most "
                f"{cap:,} characters per message whole and silently truncates the rest. Nothing was sent. "
                f"{MESSAGE_CAP_REMEDY}" + (f" (cap source: {source})" if source else "")
            )


def extract_json(raw: str) -> str:
    """The text from the first { to the last } (the writer's existing rule)."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("the reply contains no JSON object")
    return raw[start : end + 1]


def profile_url(profile: str, base: str | None = None) -> str:
    """The profile's chat URL under `base` (default: hermes_route()'s base)."""
    from app.services.proposal_writer_service import HERMES_PROFILE_RE, _hermes_base_url

    if not HERMES_PROFILE_RE.match(profile or ""):
        raise HermesError(f"Invalid Hermes profile name: {profile!r}")
    if base is None:
        base = hermes_route()[0]
    try:
        return _hermes_base_url(base, profile) + "/chat/completions"
    except RuntimeError as exc:
        raise HermesError(str(exc)) from exc


# Value: a closed quoted string (through its closing quote), an opening quote that never closes (text cut
# mid-value), or a bare run up to a delimiter.
_VALUE = r'"(?:[^"\\]|\\.)*"|\'[^\']*\'|["\'][^\s"\',}]*|[^\s"\',}]+'
# Credential names start at an identifier boundary (the lookbehind keeps the scan linear), then any prefix,
# then a keyword: api_key / apikey, token, secret, password, passwd, or any *_key / *-key name (STRIPE_KEY,
# API_SERVER_KEY). The keyword must end the word, so max_tokens, token_count, tokens and secretary do not
# match, and camel case (accessToken, clientSecret, apiKey, userPassword) does. Benign identifiers that
# merely end in _key are left alone through BENIGN_KEY_NAMES.
BENIGN_KEY_NAMES = frozenset({
    "section_key", "template_key", "storage_key", "agent_key", "question_key", "stable_key", "sort_key",
    "cache_key", "primary_key", "foreign_key",
})
REDACTION = re.compile(
    r"(?i)((?:\bbearer\s+|\bauthorization[\"']?\s*[=:]\s*[\"']?basic\s+)"
    r"|(?<![A-Za-z0-9_-])(?P<name>[A-Za-z0-9_-]*?(?:api[_-]?key|token|secret|password|passwd|[_-]key))(?![A-Za-z0-9])"
    r"[\"']?\s*[=:]\s*)"
    r"(?P<value>" + _VALUE + r")"
)


def _redact_value(match: re.Match) -> str:
    name = match.group("name")
    if name and name.lower() in BENIGN_KEY_NAMES:
        return match.group(0)
    value = match.group("value")
    quote = value[0] if value[0] in "\"'" else ""
    closed = len(value) > 1 and value[-1] == quote
    return match.group(1) + quote + "[REDACTED]" + (quote if closed else "")


def redact(text: str) -> str:
    """Remove the gateway key and anything shaped like a credential from text bound for a log, a run or an error."""
    key = get_hermes_api_key()
    if key:
        text = text.replace(key, "[REDACTED]")
    return REDACTION.sub(_redact_value, text)


def advertised_models(body: object) -> list[str]:
    """Model ids from a gateway /models body ({"data": [{"id": ...}]}); [] on any other shape."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        return []
    return [str(m["id"]) for m in data if isinstance(m, dict) and m.get("id")]


def enabled_toolsets(body: object) -> list[str]:
    """Names of the enabled entries of a gateway /toolsets body. A non-list `data` or an entry that is not an object
    yields ["<malformed>"], so every caller fails closed on a body it cannot read."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        return ["<malformed>"]
    if any(not isinstance(t, dict) for t in data):
        return ["<malformed>"]
    return [str(t.get("name") or "<unnamed>") for t in data if t.get("enabled")]


def preflight(profile: str, *, timeout: float | None = None, transport: httpx.BaseTransport | None = None) -> str:
    """Confirm the profile is served and tool-less before the first model call; return its advertised model alias.

    Two GETs on the profile route: /models must list a model, /toolsets must list no enabled toolset (an entry that
    is not an object counts as enabled: the check fails closed). Memory is a profile setting the gateway does not
    expose; the provisioning script enforces it.
    """
    if private_runtime.current.get() is not None:
        private_runtime.preflight()
        return "membership-ollama"
    api_base, key = hermes_route()
    base = profile_url(profile, api_base)[: -len("/chat/completions")]
    headers = {"Authorization": f"Bearer {key}", **transport_headers(base)}
    bearer = _runtime_bearer()
    preflight_timeout = timeout if timeout is not None else httpx.Timeout(
        10.0, read=RUNTIME_PREFLIGHT_READ_SECONDS if bearer else 10.0
    )
    with httpx.Client(timeout=preflight_timeout, transport=transport) as http:
        models = _get(http, base + "/models", headers, profile)
        aliases = advertised_models(models)
        if not aliases:
            raise HermesError(f"Hermes profile '{profile}' advertises no model.")
        if bearer:
            # A cold models request may outlast the first token.
            headers["Authorization"] = f"Bearer {bearer()}"
        toolsets = _get(http, base + "/toolsets", headers, profile)
        listed = toolsets.get("data")
        if not isinstance(listed, list):
            raise HermesError(f"Hermes profile '{profile}' did not report its toolsets.")
        if enabled_toolsets(toolsets):
            raise HermesError(f"Hermes profile '{profile}' has tools enabled; Proposer writes only through tool-less profiles.")
    return str(aliases[0])


def _get(http: httpx.Client, url: str, headers: dict[str, str], profile: str) -> dict:
    try:
        response = http.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        raise HermesError("Hermes did not answer before the timeout.") from exc
    except httpx.HTTPError as exc:
        raise HermesError(f"Hermes is unreachable ({type(exc).__name__}).") from exc
    stopped = _runtime_stopped(url, response.status_code, _json_body(response))
    if stopped is not None:
        raise stopped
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


def _gateway_key() -> str:
    key = get_hermes_api_key()
    if not key:
        raise HermesError("The Hermes gateway credential is not configured (HERMES_API_KEY or the mounted Hermes env file).")
    return key


def _private_completion(owner: private_runtime.Owner, profile: str, messages: list[dict], timeout: float) -> str:
    from app.services import llm_ledger

    handle = llm_ledger.open_call(profile=profile, requested_model="membership-ollama",
                                  request_chars=sum(message_text_length(m.get("content")) for m in messages))
    result = OUTCOME_ERROR
    try:
        with _counted_call():
            reply = private_runtime.complete(owner, messages, timeout=timeout)
        handle.response_chars = len(reply)
        result = "ok"
        return reply
    except private_runtime.Unavailable as exc:
        raise HermesError(str(exc), outcome=OUTCOME_REFUSED) from None
    finally:
        llm_ledger.close_call(handle, outcome=result, error=None)


def new_session_id() -> str:
    """A fresh gateway session id, one per chat call. Without a session header the gateway derives the session from a
    fingerprint of the system prompt and first user message, so an identical re-sent prompt would land in the earlier
    conversation: wait for its turn lease and even run as a follow-up turn with the earlier answer as history."""
    return uuid.uuid4().hex


def chat_text(profile: str, messages: list[dict], *, timeout: float,
              transport: httpx.BaseTransport | None = None, reasoning_effort: str | None = None) -> str:
    """One chat call to a Hermes profile; the reply's text. No retry: the gateway keeps running an abandoned request.
    (A 429 is the one wait: the gateway refused to start that run, so _complete waits and posts it again.)

    The call runs in its own gateway session. reasoning_effort, when set, overrides the profile's effort for it.
    That session is new and the gateway takes history from its store, not from `messages`: only the system prompt and
    the last message reach the model, so fold any earlier context into the last message."""
    owner = private_runtime.current.get()
    if owner is not None:
        return _private_completion(owner, profile, messages, timeout)
    api_base, key = hermes_route()
    url = profile_url(profile, api_base)
    session_id = new_session_id()
    with httpx.Client(timeout=timeout, transport=transport) as http:
        return _complete(http, url, key, messages, profile, session_id=session_id,
                         reasoning_effort=reasoning_effort).content


def chat_json_raw(profile: str, system: str, user: str | list[dict], *, timeout: float,
                  reasoning_effort: str | None = None, transport: httpx.BaseTransport | None = None) -> dict:
    """Return one JSON object without validation or retry; the caller validates item by item."""
    raw = chat_text(profile, [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    timeout=timeout, reasoning_effort=reasoning_effort, transport=transport)
    try:
        value = json.loads(extract_json(raw))
        if not isinstance(value, dict):
            raise ValueError("the reply is not one JSON object")
    except ValueError as exc:
        raise HermesError(f"Hermes profile {profile} returned no JSON object: {_brief(exc)}") from exc
    return value


def _decode_for_repair(text: str) -> dict:
    """Allow one surplus closing brace after a complete object on repair-enabled calls."""
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        # Extra data gives the first non-whitespace offset after a complete JSON
        # value. Never splice a broken document or choose between two objects.
        if exc.msg != "Extra data" or text[exc.pos:] != "}" or not text.startswith("{"):
            raise
        return json.loads(text[:exc.pos])


def chat_json(profile: str, system: str, user: str | list[dict], model_cls: type[M], *, timeout: float,
              transport: httpx.BaseTransport | None = None, retries: int = 1,
              reasoning_effort: str | None = None,
              repair: Callable[[dict], dict] | None = None,
              check: Callable[[M], None] | None = None) -> M:
    """Ask a Hermes profile for one JSON object that validates as model_cls.

    ``repair``, when given, maps the parsed reply to a corrected one before validation (a deterministic fix of an
    unambiguous slip); what it cannot fix is sent back like any other validation problem. It must never raise: a repair
    that cannot fix a reply returns it unchanged. ``check``, when given, is called on the validated model; a ValueError it
    raises is sent back as the correction exactly like a validation problem (a rule the schema alone cannot state).

    By default one retry sends the validation problem back; a second invalid reply raises HermesError.
    retries=0 makes a single attempt: the first invalid reply raises (the review path must not resend a prompt).
    Only an invalid reply is sent back: a HermesError from the call itself (the gateway gave up, a timeout, ...) ends
    the call at once.
    `user` is a string or a list of content parts (text and image_url), sent as the user message content unchanged.
    The call runs in one gateway session, so the retry's correction continues the same conversation. reasoning_effort,
    when set, overrides the profile's effort on every post of the call.
    """
    owner = private_runtime.current.get()
    api_base, key = hermes_route() if owner is None else (None, "")
    url = profile_url(profile, api_base) if owner is None else ""
    session_id = new_session_id()
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    with httpx.Client(timeout=timeout, transport=transport) as http:
        attempts = 1 + max(0, retries)
        for attempt in range(1, attempts + 1):
            raw = (_complete(http, url, key, messages, profile, session_id=session_id,
                             reasoning_effort=reasoning_effort).content if owner is None else
                   _private_completion(owner, profile, messages, timeout))
            try:
                text = extract_json(raw)
                if repair is not None:
                    text = json.dumps(repair(_decode_for_repair(text)))
                model = model_cls.model_validate_json(text)
                if check is not None:
                    check(model)
                return model
            except (ValueError, ValidationError) as exc:
                problem = _brief(exc)
                if attempt == attempts:
                    times = "twice" if attempts == 2 else "once" if attempts == 1 else f"{attempts} times"
                    raise HermesInvalidReply(f"Hermes profile {profile} returned invalid JSON {times}: {problem}") from exc
                messages = [*messages, {"role": "assistant", "content": raw},
                            {"role": "user", "content": f"That reply was not valid: {_problems(exc)}. Reply again with only the corrected JSON object."}]
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class Completion:
    content: str
    usage: dict | None
    effective_model: str | None
    session_id: str | None
    status: int


def _runtime_model(body: dict) -> str | None:
    usage = body.get("usage")
    runtime = body.get("runtime") or (usage.get("runtime") if isinstance(usage, dict) else None)
    model = runtime.get("model") if isinstance(runtime, dict) else None
    return model if isinstance(model, str) and model else None


def _said(value: object) -> str:
    """A message the gateway supplied, as one short redacted line ("" when it said nothing): it comes from a provider
    and ends up in a ledger row and in front of the owner."""
    return " ".join(redact(value).split())[:500] if isinstance(value, str) else ""


def gateway_failure(status: int, data: object, headers: Mapping[str, str]) -> str | None:
    """The gateway's own account of a turn that did not finish, or None when the response is an ordinary one.

    The gateway reports a failed run inside an HTTP 200 (its failure copy as the reply, finish_reason "error" and a
    `hermes` object of flags) and an empty failed run as a 502 whose error.code is "agent_incomplete". Its flags decide,
    never the reply's text: any one of finish_reason "error", hermes.failed, hermes.completed false or the
    X-Hermes-Completed header makes a 200 a failure, and so does a "length" stop that hermes.partial marks (output
    truncated). A bare "length" with none of those is an unexpected stop, not the gateway's failure. `headers` is
    anything with items() (httpx.Headers or a dict); names match in any case. The message is redacted and one line."""
    if not isinstance(data, dict):
        return None
    if status == 502:
        error = data.get("error")
        if isinstance(error, dict) and error.get("code") == "agent_incomplete":
            return _said(error.get("message")) or "the run did not produce a response"
        return None
    if status != 200:
        return None
    choices, hermes = data.get("choices"), data.get("hermes")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    hermes = hermes if isinstance(hermes, dict) else {}
    header = next((str(v) for k, v in dict(headers or {}).items() if str(k).lower() == "x-hermes-completed"), "")
    finish = choice.get("finish_reason")
    truncated = finish == "length" and hermes.get("partial") is True
    failed = (finish == "error" or hermes.get("failed") is True or hermes.get("completed") is False
              or header.strip().lower() == "false" or truncated)
    if not failed:
        return None
    return _said(hermes.get("error")) or ("output truncated" if truncated else "the run did not complete")


def _retry_after_seconds(response: httpx.Response) -> int:
    """The gateway's Retry-After in whole seconds, never less than one. It sends an integer; anything else (absent, a
    date, junk) is one second, and zero or less is raised to one so that doubling the wait always grows it."""
    try:
        return max(1, int(response.headers.get("Retry-After", "")))
    except ValueError:
        return 1


def _post_setup(http: httpx.Client, url: str, body: dict, headers: dict[str, str]) -> httpx.Response:
    """Bound success and error bodies alike. No HTTP content decoder may expand a chunk before the check."""
    with http.stream("POST", url, json=body, headers={**headers, "Accept-Encoding": "identity"}) as response:
        if response.status_code == 429:
            # Retry-After is all the wait loop needs. Close without reading a single byte.
            return response
        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            raise HermesError("Unexpected setup reply encoding.", outcome=OUTCOME_BAD_SHAPE)
        limit_error = "Hermes setup reply exceeded the byte limit."
        try:
            length = int(response.headers.get("Content-Length", "0"))
        except ValueError:
            raise HermesError("Invalid setup reply length.", outcome=OUTCOME_BAD_SHAPE) from None
        if length < 0 or length > SETUP_REPLY_MAX_BYTES:
            raise HermesError(limit_error, outcome=OUTCOME_BAD_SHAPE)
        # A custom transport may have supplied an already materialized response.
        chunks = (response.content,) if response.is_stream_consumed else response.iter_raw()
        content = bytearray()
        for chunk in chunks:
            if len(chunk) > SETUP_REPLY_MAX_BYTES - len(content):
                raise HermesError(limit_error, outcome=OUTCOME_BAD_SHAPE)
            content.extend(chunk)
        return httpx.Response(response.status_code, headers=response.headers, content=bytes(content))


def _post_waiting_out_429(http: httpx.Client, url: str, body: dict, headers: dict[str, str],
                          bearer: Callable[[], str] | None = None, *, profile: str) -> httpx.Response:
    """http.post that waits out the gateway's concurrency limit: on a 429 it sleeps Retry-After seconds (doubling on
    each repeat) and posts the same body with the same headers again, so the run starts in the same gateway session.

    The waits never total more than RATE_LIMIT_WAIT_BUDGET_SECONDS: a wait that would pass it is not taken, and the
    last 429 comes back for the caller to report. Any other response, whatever its status, comes back at once."""
    waited = repeats = 0
    while True:
        if profile == "setup-extractor":
            response = _post_setup(http, url, body, headers)
        else:
            response = http.post(url, json=body, headers=headers)
        if response.status_code != 429:
            return response
        delay = _retry_after_seconds(response) * 2**repeats
        if waited + delay > RATE_LIMIT_WAIT_BUDGET_SECONDS:
            return response
        time.sleep(delay)
        waited, repeats = waited + delay, repeats + 1
        if bearer is not None:  # a runtime token may have expired during the wait (staging 04): take a fresh one
            headers = {**headers, "Authorization": f"Bearer {bearer()}"}


def _json_body(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


def _http_error(status: int, data: object, profile: str, handle) -> HermesError:
    """What a non-200 that is neither a stopped runtime nor the gateway's failure means. A 500 or 502 with no usage is
    the transport cut in transit (LiteLLM answers 500 when a restart cuts its pass-through, the gateway 502 when the
    Hermes pod is gone); usage it does report is recorded on the row. 401/403 is the credential, 404 the profile."""
    usage = data.get("usage") if isinstance(data, dict) else None
    if isinstance(usage, dict) and usage:
        handle.usage = usage
    elif status in (500, 502):
        return HermesTransportInterrupted(f"The connection to Hermes was interrupted (HTTP {status}).")
    if status in (401, 403):
        return HermesError(f"Hermes refused the gateway credential (HTTP {status}).", outcome=OUTCOME_HTTP_ERROR)
    if status == 404:
        return HermesError(f"Hermes does not know the profile {profile} (HTTP 404).", outcome=OUTCOME_HTTP_ERROR)
    return HermesError(f"Hermes returned HTTP {status}.", outcome=OUTCOME_HTTP_ERROR)


def _gave_up(failure: str) -> HermesError:
    return HermesError(f"The gateway gave up on this call: {failure}", outcome=OUTCOME_GATEWAY_ERROR)


_calls_lock = threading.Lock()
_calls_in_progress = 0


def calls_in_progress() -> int:
    """Model calls this process has posted to the gateway and not yet finished (in a request or a worker thread). A
    model rotation restarts the gateway, so it waits for this to be 0 (app.services.llm_in_flight)."""
    with _calls_lock:
        return _calls_in_progress


@contextlib.contextmanager
def _counted_call():
    global _calls_in_progress
    with _calls_lock:
        _calls_in_progress += 1
    try:
        yield
    finally:
        with _calls_lock:
            _calls_in_progress -= 1


def _complete(http: httpx.Client, url: str, key: str, messages: list[dict], profile: str, *,
              session_id: str, reasoning_effort: str | None = None) -> Completion:
    """_post_and_record, counted in calls_in_progress for as long as it runs, whatever its outcome. Every model call
    in this module goes through here."""
    with _counted_call():
        return _post_and_record(http, url, key, messages, profile, session_id=session_id,
                                reasoning_effort=reasoning_effort)


def _post_and_record(http: httpx.Client, url: str, key: str, messages: list[dict], profile: str, *,
                     session_id: str, reasoning_effort: str | None = None) -> Completion:
    """One POST, recorded as one llm_call row (WS14). The handle is always closed, whatever the outcome.

    session_id goes on every POST, so the gateway continues that session (history from its store; an unknown id is a
    new, empty session). reasoning_effort, when set, overrides the profile's configured effort for this request.
    Because history comes from that store, earlier turns in `messages` are ignored: a caller that needs prior context
    continues the same session (as chat_json's correction does) or folds the context into the last message.

    A failure is a HermesError whose `outcome` the ledger row repeats. Whether the gateway failed a turn is read from
    its own flags (gateway_failure), not from the reply's text, and a 429 is waited out first (the waits are inside this
    one call and one row; see _post_waiting_out_429). The row carries the session id from the start, so a call that
    timed out or failed can still be found in the gateway's records; a session id the gateway answers with replaces it."""
    from app.services import llm_ledger  # llm_ledger imports this module

    requested = get_settings().hermes_model_alias
    handle = llm_ledger.open_call(
        profile=profile, requested_model=requested, reasoning_effort=reasoning_effort, session_id=session_id,
        request_chars=sum(message_text_length(m.get("content")) for m in messages if isinstance(m, dict)),
    )
    outcome, error = OUTCOME_ERROR, None
    try:
        check_message_sizes(messages)
        headers = {"Authorization": f"Bearer {key}", "X-Hermes-Session-Id": session_id, **transport_headers(url)}
        body = {"model": requested, "messages": messages, "tools": [], "tool_choice": "none"}
        if reasoning_effort:
            body["model_options"] = {"reasoning": {"enabled": True, "effort": reasoning_effort}}
        try:
            response = _post_waiting_out_429(http, url, body, headers, bearer=_runtime_bearer(), profile=profile)
        except httpx.TimeoutException as exc:
            raise HermesError("Hermes did not answer before the timeout.", outcome=OUTCOME_TIMEOUT) from exc
        except httpx.HTTPError as exc:
            raise HermesError(f"Hermes is unreachable ({type(exc).__name__}).", outcome=OUTCOME_UNREACHABLE) from exc
        handle.http_status = response.status_code
        # The gateway echoes the session on a 200 and a 502; its 429 sends none, so the row keeps the id that was sent.
        handle.session_id = response.headers.get("X-Hermes-Session-Id") or session_id
        if response.status_code == 429:
            raise HermesError(f"The gateway is at its concurrency limit for {profile}", outcome=OUTCOME_RATE_LIMITED)
        if response.status_code != 200:
            stopped = _runtime_stopped(url, response.status_code, _json_body(response))
            if stopped is not None:
                raise stopped
            failure = gateway_failure(response.status_code, _json_body(response), response.headers)
            if failure is not None:
                raise _gave_up(failure)
            raise _http_error(response.status_code, _json_body(response), profile, handle)
        try:
            data = response.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise HermesError("Hermes returned an unexpected response shape.", outcome=OUTCOME_BAD_SHAPE) from exc
        usage = data.get("usage") if isinstance(data, dict) else None
        handle.usage = usage if isinstance(usage, dict) else None  # a failed turn still spent its tokens
        handle.effective_model = _runtime_model(data)
        handle.response_chars = len(content) if isinstance(content, str) else 0
        failure = gateway_failure(response.status_code, data, response.headers)
        if failure is not None:
            raise _gave_up(failure)
        if choice.get("finish_reason") != "stop":  # a stop reason the gateway gave none of its flags for
            raise HermesError(f"Hermes stopped early (finish_reason={choice.get('finish_reason')!r}).",
                              outcome=OUTCOME_BAD_SHAPE)
        if not isinstance(content, str) or not content.strip():
            raise HermesError("Hermes returned an empty reply.", outcome=OUTCOME_EMPTY)
        outcome = "ok"
        return Completion(content, handle.usage, handle.effective_model, handle.session_id, response.status_code)
    except HermesError as exc:  # the row repeats what the exception says
        outcome, error = exc.outcome, str(exc)
        raise
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        llm_ledger.close_call(handle, outcome=outcome, error=error)


def _brief(exc: Exception) -> str:
    return " ".join(str(exc).split())[:500]


def _problems(exc: Exception, *, max_lines: int = 40, max_chars: int = 4000) -> str:
    """Every problem a correction request must name: a validation error as compact `loc: msg` lines (the first
    max_lines within max_chars, with a count of what was left out), anything else as its message."""
    if not isinstance(exc, ValidationError):
        return " ".join(str(exc).split())[:max_chars]
    lines = [f"{'.'.join(str(part) for part in error['loc']) or '(reply)'}: {' '.join(str(error['msg']).split())}"
             for error in exc.errors(include_url=False)]
    shown: list[str] = []
    size = 0
    for line in (item[:max_chars] for item in lines[:max_lines]):
        if shown and size + len(line) + 1 > max_chars:
            break
        shown.append(line)
        size += len(line) + 1
    text = "\n".join(shown)
    if len(shown) < len(lines):
        text += f"\n(and {len(lines) - len(shown)} more problems not shown)"
    return text
