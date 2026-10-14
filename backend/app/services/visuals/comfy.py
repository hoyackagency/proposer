"""Comfy Cloud REST client for WS5: submit a Nano Banana Pro graph, poll it, fetch the image.

The key goes only in the X-API-Key header and extra_data (partner nodes need it). The image redirect is
followed by a second client without the key, so it never reaches the storage host.

A submit is the one call that costs money, so its failures are told apart: only one that cannot have queued a job
is a plain ComfyError (the worker retries it); every other is a ComfySubmitFailed (the worker never retries it).
status and fetch_image are idempotent reads, so all their failures are plain ComfyErrors.
"""

from __future__ import annotations

import json

import httpx

MAX_IMAGE_BYTES = 30 * 1024 * 1024
SUCCESS = {"success", "completed"}
FAILED = {"error", "non_retryable_error", "lost", "cancelled", "canceled", "failed"}
REDIRECTS = {301, 302, 303, 307, 308}
# A submit that fails one of these ways cannot have queued a job, so it is safe to try again.
NEVER_REACHED = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
REFUSED_STATUSES = {429, 503}


class ComfyError(RuntimeError):
    """Comfy Cloud could not be reached or refused a call; worth retrying later.

    A submit raises it (and not ComfySubmitFailed) only when the job surely never reached Comfy.
    """


class ComfySubmitFailed(ComfyError):
    """A submit that may have reached Comfy and queued a paid job, or that Comfy answered without a job id.

    Never retry it: another submit could queue and charge a second job.
    """


def map_status(raw: str | None) -> str:
    """Comfy's job status as running, success or failed (unknown statuses count as running)."""
    value = (raw or "").strip().lower()
    if value in SUCCESS:
        return "success"
    if value in FAILED:
        return "failed"
    return "running"


def graph(prompt: str, *, model: str, seed: int, aspect_ratio: str, resolution: str) -> dict:
    return {
        "1": {"class_type": "GeminiImage2Node", "inputs": {
            "prompt": prompt, "model": model, "seed": seed, "aspect_ratio": aspect_ratio,
            "resolution": resolution, "response_modalities": "IMAGE"}},
        "2": {"class_type": "SaveImage", "inputs": {"filename_prefix": "proposer_visual", "images": ["1", 0]}},
    }


class ComfyClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 60.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        self._key = api_key
        # What an error message must never carry: the key as it is, and as the JSON body it travels in would show it
        # (a server may echo that body back). Longest first, so one form never breaks up another. An empty key
        # redacts nothing: replacing "" would put the marker between every character.
        forms = {api_key, json.dumps(api_key)[1:-1]} - {""}
        self._secrets = sorted(forms, key=len, reverse=True)
        self._api = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
                                 headers={"X-API-Key": api_key})
        self._storage = httpx.Client(timeout=timeout, transport=transport, follow_redirects=True)

    def close(self) -> None:
        self._api.close()
        self._storage.close()

    def _brief(self, value: object) -> str:
        """A short excerpt of Comfy's reply for an error message. Every message that quotes Comfy goes through here,
        so this is the one place the key is removed (spec: the key is never logged, and these messages reach the
        panel, the MCP summary and the log). It goes first, so a key at the cut is not left half visible."""
        text = str(value)
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        return " ".join(text.split())[:300]

    def submit(self, prompt: str, *, model: str, seed: int, aspect_ratio: str, resolution: str) -> str:
        """The new job's prompt id. A plain ComfyError means the job surely never reached Comfy (safe to retry);
        every other failure is a ComfySubmitFailed, because the job may be queued and charged."""
        body = {"prompt": graph(prompt, model=model, seed=seed, aspect_ratio=aspect_ratio, resolution=resolution),
                "extra_data": {"api_key_comfy_org": self._key}}
        data = self._json("POST", "/api/prompt", uncertain=ComfySubmitFailed, json=body)
        if data.get("error"):
            raise ComfySubmitFailed(f"Comfy rejected the workflow: {self._brief(data['error'])}")
        prompt_id = data.get("prompt_id")
        if not prompt_id:
            raise ComfySubmitFailed("Comfy did not return a prompt_id")
        return str(prompt_id)

    def status(self, prompt_id: str) -> tuple[str, str]:
        raw = str(self._json("GET", f"/api/job/{prompt_id}/status").get("status") or "")
        return map_status(raw), raw

    def fetch_image(self, prompt_id: str) -> bytes:
        """The job's first saved image. ValueError when the finished job has no usable image."""
        outputs = self._json("GET", f"/api/jobs/{prompt_id}").get("outputs") or {}
        image = next((item for key in sorted(outputs) for item in ((outputs[key] or {}).get("images") or [])), None)
        if not image or not image.get("filename"):
            raise ValueError("the finished job has no image output")
        params = {"filename": image["filename"], "subfolder": image.get("subfolder") or "", "type": image.get("type") or "output"}
        response = self._send(self._api, "GET", "/api/view", params=params)
        if response.status_code in REDIRECTS:
            location = response.headers.get("location")
            if not location:
                raise ComfyError("the image redirect had no location")
            response = self._send(self._storage, "GET", location)
        if response.status_code != 200:
            raise ComfyError(f"image download returned HTTP {response.status_code}")
        data = response.content
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("the image is larger than 30 MB")
        if not (data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff")):
            raise ValueError("the download is not a PNG or JPEG image")
        return data

    def _send(self, http: httpx.Client, method: str, url: str, *, uncertain: type[ComfyError] = ComfyError,
              **kwargs) -> httpx.Response:
        """`uncertain` is the error for a failure after which Comfy may have acted on the request (a submit passes
        ComfySubmitFailed). A failure that cannot have reached Comfy is always a plain, retryable ComfyError."""
        try:
            return http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            error = ComfyError if isinstance(exc, NEVER_REACHED) else uncertain
            if isinstance(exc, httpx.TimeoutException):
                raise error("Comfy Cloud did not answer before the timeout") from exc
            raise error(f"Comfy Cloud is unreachable ({type(exc).__name__})") from exc

    def _json(self, method: str, path: str, *, uncertain: type[ComfyError] = ComfyError, **kwargs) -> dict:
        response = self._send(self._api, method, path, uncertain=uncertain, **kwargs)
        if response.status_code >= 400:
            error = ComfyError if response.status_code in REFUSED_STATUSES else uncertain
            raise error(f"Comfy Cloud returned HTTP {response.status_code}: {self._brief(response.text)}")
        try:
            data = response.json()
        except ValueError as exc:
            raise uncertain("Comfy Cloud returned a non-JSON response") from exc
        if not isinstance(data, dict):
            raise uncertain("Comfy Cloud returned an unexpected response")
        return data
