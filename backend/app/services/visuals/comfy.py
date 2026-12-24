"""Comfy REST client for Qwen-Image on either transport and opt-in Gemini on Cloud.

Cloud uses X-API-Key. Only the Gemini partner node also needs the key in extra_data. The image redirect is
followed by a second client without the key, so it never reaches the storage host.

A submit is the one call that costs money, so its failures are told apart: only one that cannot have queued a job
is a plain ComfyError (the worker retries it); every other is a ComfySubmitFailed (the worker never retries it).
The exception is HTTP 402 (Comfy wants a subscription or credits): it queued nothing, but a retry would be refused the
same way, so it is a ComfyCreditsExhausted and the worker stops submitting.
status and fetch_image are idempotent reads, so all their failures are plain ComfyErrors (a 402 on a read included).
"""

from __future__ import annotations

import json

import httpx

from app.core.config import QWEN_VAE
from app.services.visuals.prompts import QWEN_NEGATIVES

MAX_IMAGE_BYTES = 30 * 1024 * 1024
SUCCESS = {"success", "completed"}
FAILED = {"error", "non_retryable_error", "lost", "cancelled", "canceled", "failed"}
REDIRECTS = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5
SAVE_NODE = "2"  # graph() puts the SaveImage node here; its output is the image
# A submit that fails one of these ways cannot have queued a job, so it is safe to try again.
NEVER_REACHED = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
# Statuses that mean "busy, try again": the submit is a plain, retryable ComfyError. A 402 is deliberately not one of
# them: a retry is refused the same way, so a submit classifies it as ComfyCreditsExhausted instead.
REFUSED_STATUSES = {429, 503}


class ComfyError(RuntimeError):
    """Comfy Cloud could not be reached or refused a call; worth retrying later.

    A submit raises it (and not ComfySubmitFailed) only when the job surely never reached Comfy.
    """

    status: int | None = None  # the HTTP status Comfy answered with, when it did


class ComfySubmitFailed(ComfyError):
    """A submit that may have reached Comfy and queued a paid job, or that Comfy answered without a job id.

    Never retry it: another submit could queue and charge a second job.
    """


class ComfyCreditsExhausted(ComfyError):
    """HTTP 402 on a submit ("Subscription or credits required to queue workflows").

    No job was queued, and a retry would be refused the same way, so the worker stops submitting instead of retrying.
    """


def map_status(raw: str | None) -> str:
    """Comfy's job status as running, success or failed (unknown statuses count as running)."""
    value = (raw or "").strip().lower()
    if value in SUCCESS:
        return "success"
    if value in FAILED:
        return "failed"
    return "running"


def uses_gemini(model: str) -> bool:
    """The queued model determines the workflow, independent of Cloud authentication."""
    return model.startswith("gemini-")


def graph(prompt: str, *, model: str, seed: int, aspect_ratio: str, resolution: str) -> dict:
    return {
        "1": {"class_type": "GeminiImage2Node", "inputs": {
            "prompt": prompt, "model": model, "seed": seed, "aspect_ratio": aspect_ratio,
            "resolution": resolution, "response_modalities": "IMAGE"}},
        SAVE_NODE: {"class_type": "SaveImage", "inputs": {"filename_prefix": "proposer_visual", "images": ["1", 0]}},
    }


def qwen_graph(prompt: str, *, model: str, text_encoder: str, vae: str, seed: int,
               sample: bool = False) -> dict:
    width, height = (896, 384) if sample else (2048, 880)
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": model, "weight_dtype": "default"}},
        SAVE_NODE: {"class_type": "SaveImage", "inputs": {"filename_prefix": "proposer_visual", "images": ["9", 0]}},
        "3": {"class_type": "QwenImage21Cache", "inputs": {"model": ["1", 0], "device": "auto", "dtype": "default"}},
        "4": {"class_type": "CLIPLoader", "inputs": {"clip_name": text_encoder, "type": "qwen_image"}},
        "5": {"class_type": "TextEncodeQwenImage21", "inputs": {
            "clip": ["4", 0], "prompt": prompt, "negative_prompt": QWEN_NEGATIVES, "resolution": 1024,
        }},
        "6": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
        "7": {"class_type": "KSampler", "inputs": {
            "model": ["3", 0], "seed": seed, "steps": 25, "cfg": 3, "sampler_name": "euler",
            "scheduler": "simple", "denoise": 1, "positive": ["5", 0], "negative": ["5", 1], "latent_image": ["6", 0],
        }},
        "8": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["8", 0]}},
    }


def _saved_image(outputs: dict) -> dict | None:
    """The finished job's image: the SaveImage node's first, then any output-type image, then the lowest node id's.
    The sort is stable, so ties keep node-id order (which was the only rule before)."""
    found = [(node, image) for node in sorted(outputs) for image in ((outputs[node] or {}).get("images") or [])]
    found.sort(key=lambda pair: (pair[0] != SAVE_NODE, pair[1].get("type") != "output"))
    return found[0][1] if found else None


class ComfyClient:
    def __init__(self, base_url: str, api_key: str = "", *, text_encoder: str = "", vae: str = "", timeout: float = 60.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        self._key = api_key
        # Cloud offers the BF16 build of the same encoder used locally in W4A8.
        self._text_encoder = text_encoder.strip() or (
            "qwen3vl_8b_bf16.safetensors" if api_key else "qwen3vl_8b_w4a8.safetensors"
        )
        self._vae = vae.strip() or QWEN_VAE
        # What an error message must never carry: the key as it is, and as the JSON body it travels in would show it
        # (a server may echo that body back). Longest first, so one form never breaks up another. An empty key
        # redacts nothing: replacing "" would put the marker between every character.
        forms = {api_key, json.dumps(api_key)[1:-1]} - {""}
        self._secrets = sorted(forms, key=len, reverse=True)
        self._api = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
                                 headers={"X-API-Key": api_key} if api_key else None)
        self._storage = httpx.Client(timeout=timeout, transport=transport, follow_redirects=True)

    def close(self) -> None:
        self._api.close()
        self._storage.close()

    def _brief(self, value: object) -> str:
        """A short excerpt of Comfy's reply for an error message. Every message that quotes Comfy goes through here,
        so this is the one place the key is removed (these messages are stored and reach the MCP summary; the log
        names only their kind). It goes first, so a key at the cut is not left half visible."""
        text = str(value)
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        return " ".join(text.split())[:300]

    def submit(self, prompt: str, *, model: str, seed: int, aspect_ratio: str, resolution: str,
               sample: bool = False) -> str:
        """The new job's prompt id. A plain ComfyError means the job surely never reached Comfy (safe to retry);
        ComfyCreditsExhausted means Comfy refused it for credits (HTTP 402; no job, and a retry is refused too);
        every other failure is a ComfySubmitFailed, because the job may be queued and charged."""
        if uses_gemini(model):
            if not self._key:
                raise ComfySubmitFailed("Gemini cover generation requires Comfy Cloud")
            body = {"prompt": graph(prompt, model=model, seed=seed, aspect_ratio=aspect_ratio,
                                    resolution="1K" if sample else resolution),
                    "extra_data": {"api_key_comfy_org": self._key}}
        else:
            body = {"prompt": qwen_graph(prompt, model=model, text_encoder=self._text_encoder, vae=self._vae,
                                          seed=seed, sample=sample)}
        path = "/api/prompt" if self._key else "/prompt"
        data = self._json("POST", path, uncertain=ComfySubmitFailed, refused=ComfyCreditsExhausted, json=body)
        if data.get("error"):
            raise ComfySubmitFailed(f"Comfy rejected the workflow: {self._brief(data['error'])}")
        prompt_id = data.get("prompt_id")
        if not prompt_id:
            raise ComfySubmitFailed("Comfy did not return a prompt_id")
        return str(prompt_id)

    def status(self, prompt_id: str) -> tuple[str, str]:
        if self._key:
            raw = str(self._json("GET", f"/api/job/{prompt_id}/status").get("status") or "")
        else:
            status = self._local_history(prompt_id).get("status") or {}
            raw = str(status.get("status_str") or "")
        return map_status(raw), raw

    def _local_history(self, prompt_id: str) -> dict:
        return self._json("GET", f"/history/{prompt_id}").get(prompt_id) or {}

    def fetch_image(self, prompt_id: str) -> bytes:
        """The job's saved image. ValueError when the finished job has no usable image."""
        job = self._json("GET", f"/api/jobs/{prompt_id}") if self._key else self._local_history(prompt_id)
        outputs = job.get("outputs") or {}
        image = _saved_image(outputs)
        if not image or not image.get("filename"):
            raise ValueError("the finished job has no image output")
        params = {"filename": image["filename"], "subfolder": image.get("subfolder") or "", "type": image.get("type") or "output"}
        url = "/api/view" if self._key else "/view"
        client = self._api
        try:
            for hop in range(MAX_REDIRECTS + 1):
                # Bound the download itself, including redirected images, before decoding any pixels.
                with client.stream("GET", url, params=params if hop == 0 else None,
                                   headers={"Accept-Encoding": "identity"}) as response:
                    if response.status_code in REDIRECTS:
                        if hop == MAX_REDIRECTS:
                            raise ComfyError("the image redirected too many times")
                        location = response.headers.get("location")
                        if not location:
                            raise ComfyError("the image redirect had no location")
                        target = response.request.url.join(location)
                        client = self._api if self._is_api_origin(target) else self._storage
                        url = str(target)
                        continue
                    if response.status_code != 200:
                        raise ComfyError(f"image download returned HTTP {response.status_code}")
                    data = bytearray()
                    for chunk in response.iter_bytes():
                        if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                            raise ValueError("the image is larger than 30 MB")
                        data.extend(chunk)
                    break
        except httpx.HTTPError as exc:
            raise ComfyError(f"image download failed ({type(exc).__name__})") from exc
        if not (data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))):
            raise ValueError("the download is not a PNG or JPEG image")
        return bytes(data)

    def _is_api_origin(self, url: httpx.URL) -> bool:
        base = self._api.base_url
        return (url.scheme, url.host, url.port) == (base.scheme, base.host, base.port)

    def _send(self, http: httpx.Client, method: str, url: str, *, uncertain: type[ComfyError] = ComfyError,
              **kwargs) -> httpx.Response:
        """`uncertain` is the error for a failure after which Comfy may have acted on the request (a submit passes
        ComfySubmitFailed). A failure that cannot have reached Comfy is always a plain, retryable ComfyError."""
        try:
            return http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            error = ComfyError if isinstance(exc, NEVER_REACHED) else uncertain
            if isinstance(exc, httpx.TimeoutException):
                raise error("Comfy did not answer before the timeout") from exc
            raise error(f"Comfy is unreachable ({type(exc).__name__})") from exc

    def _json(self, method: str, path: str, *, uncertain: type[ComfyError] = ComfyError,
              refused: type[ComfyError] | None = None, **kwargs) -> dict:
        """`refused` is the error for an HTTP 402 (a submit passes ComfyCreditsExhausted); without it a 402 is any other
        failed status."""
        response = self._send(self._api, method, path, uncertain=uncertain, **kwargs)
        if response.status_code >= 400:
            server = "Comfy Cloud" if self._key else "Comfy"
            message = f"{server} returned HTTP {response.status_code}: {self._brief(response.text)}"
            if response.status_code == 402 and refused is not None:
                error = refused
            else:
                error = ComfyError if response.status_code in REFUSED_STATUSES else uncertain
            failure = error(message)
            failure.status = response.status_code
            raise failure
        try:
            data = response.json()
        except ValueError as exc:
            raise uncertain("Comfy returned a non-JSON response") from exc
        if not isinstance(data, dict):
            raise uncertain("Comfy returned an unexpected response")
        return data
