"""Comfy Cloud client: the submitted graph, status mapping, and an image download that never leaks the key."""

import json

import httpx
import pytest

from app.services.visuals import comfy
from app.services.visuals.comfy import ComfyClient, ComfyError, ComfySubmitFailed
from tests.visual_fixtures import gradient_png

BASE = "https://cloud.test"


def client_with(handler) -> ComfyClient:
    return ComfyClient(BASE, "k-123", transport=httpx.MockTransport(handler))


def test_submit_posts_the_graph_with_the_key() -> None:
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"prompt_id": "p-1"})

    prompt_id = client_with(handler).submit("draw", model="gemini-3-pro-image-preview", seed=7, aspect_ratio="21:9", resolution="2K")
    assert prompt_id == "p-1"
    request = seen[0]
    assert request.method == "POST" and request.url.path == "/api/prompt" and request.headers["x-api-key"] == "k-123"
    body = json.loads(request.content)
    node = body["prompt"]["1"]
    assert node["class_type"] == "GeminiImage2Node"
    assert node["inputs"] == {"prompt": "draw", "model": "gemini-3-pro-image-preview", "seed": 7, "aspect_ratio": "21:9",
                              "resolution": "2K", "response_modalities": "IMAGE"}
    assert body["prompt"]["2"] == {"class_type": "SaveImage", "inputs": {"filename_prefix": "proposer_visual", "images": ["1", 0]}}
    assert body["extra_data"] == {"api_key_comfy_org": "k-123"}


@pytest.mark.parametrize("response, message", [
    (httpx.Response(200, json={"error": "bad node"}), "rejected"),
    (httpx.Response(200, json={}), "prompt_id"),
    (httpx.Response(500, text="boom"), "HTTP 500"),
    (httpx.Response(200, text="not json"), "non-JSON"),
    (httpx.ReadTimeout("slow"), "timeout"),
])
def test_submit_failures_are_comfy_errors(response, message) -> None:
    def handler(request):
        if isinstance(response, Exception):
            raise response
        return response

    with pytest.raises(ComfyError, match=message) as info:
        client_with(handler).submit("x", model="m", seed=1, aspect_ratio="16:9", resolution="2K")
    assert "k-123" not in str(info.value)


@pytest.mark.parametrize("outcome, retryable", [
    pytest.param(httpx.ConnectError("refused"), True, id="connect error"),
    pytest.param(httpx.ConnectTimeout("slow connect"), True, id="connect timeout"),
    pytest.param(httpx.PoolTimeout("no free connection"), True, id="pool timeout"),
    pytest.param(httpx.UnsupportedProtocol("no scheme"), True, id="unsupported protocol"),
    pytest.param(httpx.Response(503, text="busy"), True, id="HTTP 503"),
    pytest.param(httpx.Response(429, text="slow down"), True, id="HTTP 429"),
    pytest.param(httpx.ReadTimeout("slow"), False, id="read timeout"),
    pytest.param(httpx.WriteTimeout("slow"), False, id="write timeout"),
    pytest.param(httpx.ReadError("reset"), False, id="read error"),
    pytest.param(httpx.RemoteProtocolError("server disconnected"), False, id="remote protocol error"),
    pytest.param(httpx.Response(500, text="boom"), False, id="HTTP 500"),
    pytest.param(httpx.Response(502, text="bad gateway"), False, id="HTTP 502"),
    pytest.param(httpx.Response(400, text="bad request"), False, id="HTTP 400"),
    pytest.param(httpx.Response(200, json={"error": "bad node"}), False, id="200 with an error"),
    pytest.param(httpx.Response(200, json={}), False, id="200 without a prompt_id"),
    pytest.param(httpx.Response(200, text="not json"), False, id="200 not JSON"),
    pytest.param(httpx.Response(200, json=["p-1"]), False, id="200 not an object"),
])
def test_only_a_submit_that_never_reached_comfy_is_retryable(outcome, retryable) -> None:
    """A plain ComfyError tells the worker to retry; a ComfySubmitFailed may have queued a paid job, so it must not."""
    def handler(request):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with pytest.raises(ComfyError) as info:
        client_with(handler).submit("x", model="m", seed=1, aspect_ratio="16:9", resolution="2K")
    assert isinstance(info.value, ComfySubmitFailed) is not retryable
    assert "k-123" not in str(info.value)


@pytest.mark.parametrize("raw, mapped", [
    ("queued_limited", "running"), ("executing", "running"), ("in_progress", "running"), ("", "running"), ("mystery", "running"),
    ("success", "success"), ("completed", "success"),
    ("error", "failed"), ("non_retryable_error", "failed"), ("lost", "failed"), ("cancelled", "failed"),
])
def test_status_mapping(raw, mapped) -> None:
    assert comfy.map_status(raw) == mapped


def test_status_reads_the_job_status_endpoint() -> None:
    def handler(request):
        assert request.url.path == "/api/job/p-1/status"
        return httpx.Response(200, json={"status": "executing"})

    assert client_with(handler).status("p-1") == ("running", "executing")


def _job_routes(view_response, storage_response=None, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        if request.url.host == "storage.test":
            return storage_response
        if request.url.path == "/api/jobs/p-1":
            return httpx.Response(200, json={"outputs": {"2": {"images": [{"filename": "a.png", "subfolder": "", "type": "output"}]}}})
        if request.url.path == "/api/view":
            return view_response
        return httpx.Response(404)

    return handler


def test_fetch_image_follows_the_redirect_without_the_key() -> None:
    png, seen = gradient_png(64, 32), []
    handler = _job_routes(httpx.Response(302, headers={"location": "https://storage.test/a.png?sig=1"}),
                          httpx.Response(200, content=png), seen)
    assert client_with(handler).fetch_image("p-1") == png
    view = next(r for r in seen if r.url.path == "/api/view")
    assert view.url.params["filename"] == "a.png" and view.url.params["type"] == "output"
    storage_request = next(r for r in seen if r.url.host == "storage.test")
    assert "x-api-key" not in storage_request.headers


def test_fetch_image_accepts_a_direct_jpeg() -> None:
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 64
    assert client_with(_job_routes(httpx.Response(200, content=jpeg))).fetch_image("p-1") == jpeg


def test_fetch_image_content_problems_are_value_errors(monkeypatch) -> None:
    def no_outputs(request):
        return httpx.Response(200, json={"outputs": {}})

    with pytest.raises(ValueError, match="no image output"):
        client_with(no_outputs).fetch_image("p-1")
    with pytest.raises(ValueError, match="not a PNG or JPEG"):
        client_with(_job_routes(httpx.Response(200, content=b"<html>"))).fetch_image("p-1")
    monkeypatch.setattr(comfy, "MAX_IMAGE_BYTES", 10)
    with pytest.raises(ValueError, match="larger than 30 MB"):
        client_with(_job_routes(httpx.Response(200, content=gradient_png(64, 32)))).fetch_image("p-1")


def test_download_http_errors_are_retryable() -> None:
    with pytest.raises(ComfyError, match="HTTP 503"):
        client_with(_job_routes(httpx.Response(503))).fetch_image("p-1")


def test_reads_keep_plain_comfy_errors() -> None:
    """status and fetch_image are idempotent reads: every failure on them stays a plain, retryable ComfyError."""
    def read_timeout(request):
        raise httpx.ReadTimeout("slow")

    def server_error(request):
        return httpx.Response(500, text="boom")

    calls = [
        lambda: client_with(read_timeout).status("p-1"),
        lambda: client_with(server_error).status("p-1"),
        lambda: client_with(read_timeout).fetch_image("p-1"),
        lambda: client_with(_job_routes(httpx.Response(500, text="boom"))).fetch_image("p-1"),
    ]
    for call in calls:
        with pytest.raises(ComfyError) as info:
            call()
        assert not isinstance(info.value, ComfySubmitFailed)
