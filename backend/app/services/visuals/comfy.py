"""Comfy Cloud REST client for WS5: submit a Nano Banana Pro graph, poll it, fetch the image.

The key goes only in the X-API-Key header and extra_data (partner nodes need it). The image redirect is
followed by a second client without the key, so it never reaches the storage host.
"""

from __future__ import annotations

import httpx

MAX_IMAGE_BYTES = 30 * 1024 * 1024
SUCCESS = {"success", "completed"}
FAILED = {"error", "non_retryable_error", "lost", "cancelled", "canceled", "failed"}
REDIRECTS = {301, 302, 303, 307, 308}


class ComfyError(RuntimeError):
    """Comfy Cloud could not be reached or refused a call; worth retrying later."""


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


def _brief(value: object) -> str:
    return " ".join(str(value).split())[:300]


class ComfyClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 60.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        self._key = api_key
        self._api = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
                                 headers={"X-API-Key": api_key})
        self._storage = httpx.Client(timeout=timeout, transport=transport, follow_redirects=True)

    def close(self) -> None:
        self._api.close()
        self._storage.close()

    def submit(self, prompt: str, *, model: str, seed: int, aspect_ratio: str, resolution: str) -> str:
        body = {"prompt": graph(prompt, model=model, seed=seed, aspect_ratio=aspect_ratio, resolution=resolution),
                "extra_data": {"api_key_comfy_org": self._key}}
        data = self._json("POST", "/api/prompt", json=body)
        if data.get("error"):
            raise ComfyError(f"Comfy rejected the workflow: {_brief(data['error'])}")
        prompt_id = data.get("prompt_id")
        if not prompt_id:
            raise ComfyError("Comfy did not return a prompt_id")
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

    def _send(self, http: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            return http.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            raise ComfyError("Comfy Cloud did not answer before the timeout") from exc
        except httpx.HTTPError as exc:
            raise ComfyError(f"Comfy Cloud is unreachable ({type(exc).__name__})") from exc

    def _json(self, method: str, path: str, **kwargs) -> dict:
        response = self._send(self._api, method, path, **kwargs)
        if response.status_code >= 400:
            raise ComfyError(f"Comfy Cloud returned HTTP {response.status_code}: {_brief(response.text)}")
        try:
            data = response.json()
        except ValueError as exc:
            raise ComfyError("Comfy Cloud returned a non-JSON response") from exc
        if not isinstance(data, dict):
            raise ComfyError("Comfy Cloud returned an unexpected response")
        return data
