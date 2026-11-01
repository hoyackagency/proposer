"""Bounded REST client for the Conch transcription service.

Every request carries an explicit timeout, never follows a redirect, ignores proxy environment variables and builds its
path locally from validated ids. Nothing here logs media, transcript text, tokens or upstream bodies, and the error
messages it raises are short strings that are safe to store and show.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.core.config import Settings, get_settings

JOB_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
REVISION_RE = re.compile(r"^[a-f0-9]{64}$")
KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

# Tests point the factory at an httpx.MockTransport by setting this module global.
TRANSPORT: httpx.BaseTransport | None = None

_MAX_MESSAGE_CHARS = 200


class ConchError(Exception):
    def __init__(self, message: str, *, status: int | None = None, code: str | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable


def validate_job_id(value: str) -> str:
    if not isinstance(value, str) or not JOB_ID_RE.fullmatch(value):
        raise ValueError("invalid Conch job id")
    return value


def validate_revision(value: str) -> str:
    if not isinstance(value, str) or not REVISION_RE.fullmatch(value):
        raise ValueError("invalid transcript revision")
    return value


def _validate_key(value: str) -> str:
    if not isinstance(value, str) or not KEY_RE.fullmatch(value):
        raise ValueError("invalid idempotency key")
    return value


def _error_from_response(response: httpx.Response) -> ConchError:
    status = response.status_code
    code: str | None = None
    message = f"Conch returned HTTP {status}"
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, dict):
        raw_code = detail.get("code")
        code = raw_code if isinstance(raw_code, str) else None
        raw_message = detail.get("message")
        if isinstance(raw_message, str) and raw_message:
            message = raw_message[:_MAX_MESSAGE_CHARS]
    elif isinstance(detail, list):
        message = "Conch rejected the request as invalid"
    retryable = status >= 500 or (status == 409 and code == "TRANSCRIPT_NOT_READY")
    return ConchError(message, status=status, code=code, retryable=retryable)


def _json_object(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError as exc:
        raise ConchError("Conch returned a response that is not JSON", status=response.status_code) from exc
    if not isinstance(body, dict):
        raise ConchError("Conch returned an unexpected response", status=response.status_code)
    return body


class ConchClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self._settings = settings
        self._transport = transport
        self._base = settings.conch_base_url.rstrip("/") + "/api/v1"
        self._headers = {"Authorization": f"Bearer {settings.conch_api_token}"} if settings.conch_api_token else {}

    def _http(self, timeout: float) -> httpx.Client:
        return httpx.Client(
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
            trust_env=False,
            headers=self._headers,
            transport=self._transport,
        )

    def _request(self, method: str, path: str, *, timeout: float | None = None, **kwargs) -> httpx.Response:
        seconds = self._settings.conch_request_timeout_seconds if timeout is None else timeout
        try:
            with self._http(seconds) as http:
                response = http.request(method, self._base + path, **kwargs)
        except httpx.HTTPError as exc:
            raise ConchError(f"Conch is unreachable ({type(exc).__name__})", retryable=True) from exc
        return response

    def _json(self, method: str, path: str, **kwargs) -> dict:
        response = self._request(method, path, **kwargs)
        if not response.is_success:
            raise _error_from_response(response)
        return _json_object(response)

    def capabilities(self) -> dict:
        return self._json("GET", "/capabilities")

    def submit_job(
        self,
        *,
        key: str,
        path: Path,
        filename: str,
        content_type: str,
        external_id: str,
        title: str | None,
        language_hint: str | None,
        speaker_count_hint: int | None,
        wrap_file=None,
    ) -> dict:
        """wrap_file, when given, wraps the open recording (e.g. to heartbeat while httpx reads it)."""
        _validate_key(key)
        data = {
            "profile": "transcription",
            "defer_start": "true",
            "callback_target": self._settings.conch_callback_target,
            "external_id": external_id,
        }
        if title:
            data["title"] = title
        if language_hint:
            data["language_hint"] = language_hint
        if speaker_count_hint is not None:
            data["speaker_count_hint"] = str(speaker_count_hint)
        with open(path, "rb") as handle:  # streamed by httpx; the recording is never read into memory
            body = wrap_file(handle) if wrap_file is not None else handle
            return self._json(
                "POST",
                "/jobs",
                timeout=self._settings.conch_upload_timeout_seconds,
                headers={"Idempotency-Key": key},
                data=data,
                files={"file": (filename, body, content_type)},
            )

    def lookup_submission(self, key: str) -> dict | None:
        _validate_key(key)
        response = self._request("GET", f"/job-submissions/{key}")
        if response.status_code == 404:
            return None
        if not response.is_success:
            raise _error_from_response(response)
        return _json_object(response)

    def get_job(self, job_id: str) -> dict:
        return self._json("GET", f"/jobs/{validate_job_id(job_id)}")

    def start_job(self, job_id: str, attempt: int) -> dict:
        return self._json("POST", f"/jobs/{validate_job_id(job_id)}/start", json={"attempt": int(attempt), "approved": True})

    def cancel_job(self, job_id: str) -> dict:
        return self._json("PATCH", f"/jobs/{validate_job_id(job_id)}/cancel")

    def retry_job(self, job_id: str) -> dict:
        return self._json("POST", f"/jobs/{validate_job_id(job_id)}/retry")

    def get_bundle(self, job_id: str, revision: str | None) -> dict:
        path = f"/jobs/{validate_job_id(job_id)}/transcript-bundle"
        params = {"revision": validate_revision(revision)} if revision is not None else None
        cap = self._settings.conch_max_bundle_bytes
        try:
            with self._http(self._settings.conch_request_timeout_seconds) as http:
                with http.stream("GET", self._base + path, params=params) as response:
                    if not response.is_success:
                        response.read()
                        raise _error_from_response(response)
                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > cap:
                        raise _too_large()
                    chunks: list[bytes] = []
                    size = 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > cap:
                            raise _too_large()
                        chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise ConchError(f"Conch is unreachable ({type(exc).__name__})", retryable=True) from exc
        try:
            body = json.loads(b"".join(chunks))
        except ValueError as exc:
            raise ConchError("Conch returned a transcript that is not JSON", status=response.status_code) from exc
        if not isinstance(body, dict):
            raise ConchError("Conch returned an unexpected transcript", status=response.status_code)
        return body


def _too_large() -> ConchError:
    return ConchError("Transcript bundle exceeds the configured size limit", code="BUNDLE_TOO_LARGE", retryable=False)


def get_conch_client() -> ConchClient:
    return ConchClient(get_settings(), transport=TRANSPORT)


@dataclass(frozen=True)
class Preflight:
    ok: bool
    error: str | None
    max_upload_bytes: int | None
    approval_required: bool | None


def preflight(client: ConchClient, settings: Settings) -> Preflight:
    """Check the capability document against what Proposer needs. Read-only: never starts or retries anything."""
    try:
        caps = client.capabilities()
    except ConchError as exc:
        return Preflight(False, f"Conch preflight failed: {exc.message}", None, None)
    max_upload = caps.get("max_upload_bytes")
    max_upload = max_upload if isinstance(max_upload, int) and not isinstance(max_upload, bool) else None
    approval = caps.get("approval_required")
    approval = approval if isinstance(approval, bool) else None
    callbacks = caps.get("callbacks")
    targets = callbacks.get("targets") if isinstance(callbacks, dict) else None
    profiles = caps.get("profiles")
    problem: str | None = None
    if caps.get("transcript_bundle_version") != 1:
        problem = "Conch does not offer transcript bundle version 1"
    elif not isinstance(profiles, list) or "transcription" not in profiles:
        problem = "Conch does not offer the transcription profile"
    elif caps.get("explicit_start") is not True:
        problem = "Conch does not support explicit start"
    elif not isinstance(targets, list) or settings.conch_callback_target not in targets:
        problem = f"Conch has no callback target named {settings.conch_callback_target!r}"
    return Preflight(problem is None, problem, max_upload, approval)
