"""Shared fake Conch for the integration tests: an httpx.MockTransport handler plus a synthetic bundle builder.

Shapes follow the real Conch source (app/api/integration.py, app/api/jobs.py, app/schemas.py JobResponse,
app/services/transcript_bundle.py). Nothing here touches the network.
"""

from __future__ import annotations

import hashlib
import json
import re
from uuid import uuid4

import httpx

JOB_PATH = re.compile(r"^/api/v1/jobs/([^/]+)(/start|/cancel|/retry|/transcript-bundle)?$")


def revision_of(bundle: dict) -> str:
    """The guide section 6 computation: SHA-256 of the canonical JSON of every field except revision."""
    payload = {key: value for key, value in bundle.items() if key != "revision"}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _timestamp(seconds: int) -> str:
    return f"{seconds // 3600:02}:{seconds % 3600 // 60:02}:{seconds % 60:02}"


def make_bundle(job_id: str, attempt: int = 1, utterances: int = 3, last_text: str = "...", **over) -> dict:
    speakers = [
        {"id": "spk-1", "label": "SPEAKER_00", "display_name": "Alex"},
        {"id": "spk-2", "label": "SPEAKER_01", "display_name": None},
    ]
    rows = []
    for index in range(utterances):
        text = last_text if index == utterances - 1 else f"Synthetic utterance number {index}."
        rows.append({"index": index, "speaker_id": speakers[index % 2]["id"], "start": float(index * 5),
                     "end": float(index * 5 + 4), "text": text})
    names = {"spk-1": "Alex", "spk-2": "SPEAKER_01"}
    bundle = {
        "schema_version": 1, "job_id": job_id, "attempt": attempt, "title": "Synthetic call",
        "source_filename": "call.wav", "source_sha256": "a" * 64, "profile": "transcription", "language": "en",
        "duration_seconds": float(utterances * 5), "utterance_count": len(rows), "warnings": [],
        "speakers": speakers, "utterances": rows,
        "text": "\n".join(f"[{_timestamp(int(r['start']))}] {names[r['speaker_id']]}: {r['text']}" for r in rows),
    }
    bundle.update(over)
    bundle["revision"] = revision_of(bundle)
    return bundle


def default_capabilities() -> dict:
    return {
        "transcript_bundle_version": 1, "profiles": ["full", "transcription"], "approval_required": True,
        "transcription_requires_approval": True, "explicit_start": True, "idempotent_submission": True,
        "max_upload_bytes": 10 * 1024**3, "max_duration_seconds": 36000,
        "callbacks": {"delivery": "at-least-once", "signature": "HMAC-SHA256", "targets": ["proposer"],
                      "events": ["transcript.ready", "job.completed", "job.failed", "job.cancelled", "job.interrupted"]},
    }


class FakeConch:
    """Handler for httpx.MockTransport. Mutates job attempt and execution_state the way Conch does."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.jobs: dict[str, dict] = {}
        self.bundles: dict[tuple[str, str], dict] = {}
        self.current: dict[str, str] = {}  # job_id -> revision of the published bundle
        self.submissions: dict[str, dict] = {}
        self.capabilities: dict = default_capabilities()
        self.fail_next: int | None = None
        self.drop_upload_response: bool = False
        self.last_upload: httpx.Request | None = None
        self.requests: list[httpx.Request] = []  # every request, query string included
        self.fail_always: int | None = None  # every request fails with this status while set
        self.forbid_start_retry: bool = False  # /start or /retry fails the test while set
        self.forbidden: list[tuple[str, str]] = []
        self.fail_job_get: int | None = None  # GET /jobs/{id} (status only) fails with this status while set
        self.lookup_misses: int = 0  # the next N submission lookups answer 404 even for a committed key
        self.lookup_error: int | None = None  # once lookup_misses is used up, lookups fail with this status
        self.on_upload = None  # called with the request when an upload arrives, before anything is stored
        self.uploads: list[tuple[str | None, bytes]] = []  # (Idempotency-Key, file bytes) of every upload received
        self.fingerprints: dict[str, str] = {}  # Idempotency-Key -> fingerprint of the first input under that key
        self.drop_retry_response: bool = False  # /retry creates the new attempt, then the response is lost
        self.transport = httpx.MockTransport(self)

    # -- test helpers -----------------------------------------------------------------------------------------------

    def add_job(self, job_id: str | None = None, *, status: str = "pending", execution_state: str | None = "held",
                attempt: int = 1, external_id: str | None = None, **over) -> dict:
        job_id = job_id or str(uuid4())
        job = {
            "id": job_id, "title": "Synthetic call", "status": status, "execution_state": execution_state,
            "attempt": attempt, "profile": "transcription", "external_id": external_id, "current_stage": None,
            "progress_pct": 0, "source_filename": "call.wav", "source_format": "wav", "audio_duration": None,
            "speaker_count": None, "language": None, "error_message": None, "retry_count": 0,
            "created_at": "2026-10-31T00:00:00", "updated_at": "2026-10-31T00:00:00", "completed_at": None,
            "processing_time": None,
        }
        job.update(over)
        self.jobs[job_id] = job
        return job

    def publish(self, bundle: dict, *, current: bool = True) -> dict:
        self.bundles[(bundle["job_id"], bundle["revision"])] = bundle
        if current:
            self.current[bundle["job_id"]] = bundle["revision"]
        return bundle

    # -- transport --------------------------------------------------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        self.requests.append(request)
        if self.forbid_start_retry and path.endswith(("/start", "/retry")):
            self.forbidden.append((request.method, path))
            import pytest

            pytest.fail(f"Conch {path.rsplit('/', 1)[1]} must never be called here")  # BaseException: not swallowed
        if self.fail_always is not None:
            return _error(self.fail_always, "UPSTREAM", "Injected failure")
        if self.fail_next is not None:
            status, self.fail_next = self.fail_next, None
            return _error(status, "UPSTREAM", "Injected failure")
        if request.method == "GET" and path == "/api/v1/capabilities":
            return httpx.Response(200, json=self.capabilities)
        if request.method == "POST" and path == "/api/v1/jobs":
            return self._upload(request)
        if request.method == "GET" and path.startswith("/api/v1/job-submissions/"):
            if self.lookup_misses > 0:
                self.lookup_misses -= 1
                return _error(404, "NOT_FOUND", "Submission not found")
            if self.lookup_error is not None:
                return _error(self.lookup_error, "UPSTREAM", "Injected lookup failure")
            job = self.submissions.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=job) if job else _error(404, "NOT_FOUND", "Submission not found")
        match = JOB_PATH.match(path)
        if not match:
            return _error(404, "NOT_FOUND", "No such route")
        job = self.jobs.get(match.group(1))
        if job is None:
            return _error(404, "NOT_FOUND", "Job not found")
        action = match.group(2)
        if action is None and request.method == "GET" and self.fail_job_get is not None:
            return _error(self.fail_job_get, "NOT_FOUND", "Injected status failure")
        if action is None and request.method == "GET":
            return httpx.Response(200, json=job)
        if action == "/start" and request.method == "POST":
            return self._start(job, json.loads(request.content or b"{}"))
        if action == "/cancel" and request.method == "PATCH":
            return self._cancel(job)
        if action == "/retry" and request.method == "POST":
            response = self._retry(job)
            if self.drop_retry_response and response.status_code == 200:
                raise httpx.ReadTimeout("response lost", request=request)
            return response
        if action == "/transcript-bundle" and request.method == "GET":
            return self._bundle(job, request.url.params.get("revision"))
        return _error(405, "METHOD_NOT_ALLOWED", "Method not allowed")

    def _upload(self, request: httpx.Request) -> httpx.Response:
        self.last_upload = request
        request.read()
        if self.on_upload is not None:
            self.on_upload(request)
        key = request.headers.get("idempotency-key")
        data = file_bytes(request)
        self.uploads.append((key, data))
        fingerprint = hashlib.sha256(data + b"|" + _form_field(request, "title").encode()).hexdigest()
        if key and self.fingerprints.setdefault(key, fingerprint) != fingerprint:
            return _error(409, "IDEMPOTENCY_CONFLICT", "Submission key was used with different input")
        if key and key in self.submissions:
            job = self.submissions[key]
        else:
            body = request.content.decode("utf-8", errors="replace")
            external = re.search(r'name="external_id"\r\n\r\n([^\r]*)', body)
            job = self.add_job(external_id=external.group(1) if external else None)
            if key:
                self.submissions[key] = job
        if self.drop_upload_response:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(201, json=job)

    def _start(self, job: dict, body: dict) -> httpx.Response:
        if body.get("attempt") == job["attempt"] and job["execution_state"] == "held":
            job["execution_state"] = "queued"
        elif not (body.get("attempt") == job["attempt"] and job["execution_state"] in ("queued", "running")):
            return _error(409, "INVALID_STATE", "Start requires the current held attempt")
        return httpx.Response(200, json=job)

    def _cancel(self, job: dict) -> httpx.Response:
        state = job["execution_state"]
        if state in ("held", "queued"):
            job["execution_state"], job["status"] = "terminal", "cancelled"
        elif state in ("running", "cancel_requested"):
            job["execution_state"] = "cancel_requested"
        else:
            return _error(409, "INVALID_STATE", "Job is terminal or has no active managed attempt")
        return httpx.Response(200, json=job)

    def _retry(self, job: dict) -> httpx.Response:
        # Real Conch (jobs.py retry_job): refused only while execution or deletion owns the job.
        if job["execution_state"] in ("queued", "running", "cancel_requested", "deleting") \
                or job["status"] not in ("failed", "cancelled"):
            return _error(409, "INVALID_STATE", "Only failed or cancelled jobs can be retried")
        job["attempt"] += 1
        job["retry_count"] += 1
        job["status"], job["execution_state"], job["error_message"] = "pending", "held", None
        return httpx.Response(200, json=job)

    def _bundle(self, job: dict, revision: str | None) -> httpx.Response:
        if revision:
            bundle = self.bundles.get((job["id"], revision))
            return httpx.Response(200, json=bundle) if bundle else _error(404, "NOT_FOUND", "Transcript revision not found")
        current = self.current.get(job["id"])
        if not current:
            return _error(409, "TRANSCRIPT_NOT_READY", "No published transcript for this attempt")
        return httpx.Response(200, json=self.bundles[(job["id"], current)])


def _parts(request: httpx.Request) -> list[bytes]:
    match = re.search(r"boundary=([^;]+)", request.headers.get("content-type", ""))
    if not match:
        return []
    boundary = b"--" + match.group(1).strip('"').encode()
    return request.content.split(boundary)


def file_bytes(request: httpx.Request) -> bytes:
    """The bytes of the multipart `file` part of an upload request."""
    for part in _parts(request):
        if b'name="file"' in part.split(b"\r\n\r\n", 1)[0]:
            return part.split(b"\r\n\r\n", 1)[1][:-2]  # drop the CRLF before the next boundary
    return b""


def _form_field(request: httpx.Request, name: str) -> str:
    for part in _parts(request):
        head, _, body = part.partition(b"\r\n\r\n")
        if f'name="{name}"'.encode() in head and b"filename=" not in head:
            return body[:-2].decode("utf-8", errors="replace")
    return ""


def _error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"detail": {"code": code, "message": message}})
