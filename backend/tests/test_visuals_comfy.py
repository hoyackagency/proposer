"""Comfy Cloud client: the submitted graph, status mapping, and an image download that never leaks the key."""

import json

import httpx
import pytest

from app.services.visuals import comfy
from app.services.visuals.comfy import ComfyClient, ComfyCreditsExhausted, ComfyError, ComfySubmitFailed
from tests.visual_fixtures import gradient_png

BASE = "https://cloud.test"
KEY = "comfy-sk-0123456789abcdef"
JOB = {"model": "gemini-3-pro-image-preview", "seed": 1, "aspect_ratio": "16:9", "resolution": "2K"}


def client_with(handler) -> ComfyClient:
    return ComfyClient(BASE, "k-123", transport=httpx.MockTransport(handler))


def keyed_client(handler, key: str = KEY) -> ComfyClient:
    return ComfyClient(BASE, key, transport=httpx.MockTransport(handler))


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


SAVED = {"2": {"images": [{"filename": "a.png", "subfolder": "", "type": "output"}]}}


def _job_routes(view_response, storage_response=None, seen=None, outputs=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        if request.url.host == "storage.test":
            return storage_response
        if request.url.path == "/api/jobs/p-1":
            return httpx.Response(200, json={"outputs": outputs or SAVED})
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


# --- Final review I2: Comfy's reply is quoted in error messages, and a reply may echo the key back ---------------------


def echoed_body(request) -> str:
    """The submit body as a server might echo it back: parsed and re-serialised with sorted keys, so extra_data (which
    holds the key) comes first. Echoed in file order it would sit after the prompt, outside the 300-character excerpt."""
    return json.dumps(json.loads(request.content), sort_keys=True)


def test_an_http_error_that_echoes_the_request_does_not_leak_the_key() -> None:
    """The submit body carries the key in extra_data, and a server may quote a rejected request back in its error."""
    def echo(request):
        return httpx.Response(400, text=echoed_body(request))

    with pytest.raises(ComfyError) as info:
        keyed_client(echo).submit("draw", **JOB)
    message = str(info.value)
    assert "HTTP 400" in message and "api_key_comfy_org" in message  # the echo is still quoted ...
    assert KEY not in message  # ... without the key


@pytest.mark.parametrize("quote", [
    pytest.param(lambda body: "invalid extra_data " + json.dumps(body["extra_data"]), id="string"),
    pytest.param(lambda body: {"message": "invalid extra_data", "extra_data": body["extra_data"]}, id="object"),
])
def test_a_rejected_workflow_that_quotes_the_request_does_not_leak_the_key(quote) -> None:
    def echo(request):
        return httpx.Response(200, json={"error": quote(json.loads(request.content))})

    with pytest.raises(ComfySubmitFailed, match="rejected the workflow") as info:
        keyed_client(echo).submit("draw", **JOB)
    message = str(info.value)
    assert "api_key_comfy_org" in message and KEY not in message


def test_a_reply_that_echoes_the_key_header_does_not_leak_it_on_a_read_either() -> None:
    def echo(request):
        return httpx.Response(401, text=f"unknown credentials {request.headers['x-api-key']} for {request.url.path}")

    with pytest.raises(ComfyError) as info:
        keyed_client(echo).status("p-1")
    assert "HTTP 401" in str(info.value) and "/api/job/p-1/status" in str(info.value) and KEY not in str(info.value)

    def job_echo(request):
        return httpx.Response(500, text=f"{request.headers['x-api-key']} failed")

    with pytest.raises(ComfyError) as info:
        keyed_client(job_echo).fetch_image("p-1")
    assert "HTTP 500" in str(info.value) and KEY not in str(info.value)


def test_the_key_is_removed_before_the_reply_is_cut_short() -> None:
    """A key that straddles the 300-character cut must not be left half visible."""
    def straddles(request):
        return httpx.Response(500, text="x" * 295 + KEY + " and more")

    with pytest.raises(ComfyError) as info:
        keyed_client(straddles).submit("draw", **JOB)
    message = str(info.value)
    assert KEY[:5] not in message and message.count("x") == 295


def test_a_key_that_json_escapes_is_removed_from_an_echoed_body() -> None:
    odd = 'ab"cd\\ef-123'  # ab"cd\ef-123: an echoed JSON body shows it as ab\"cd\\ef-123

    def echo(request):
        return httpx.Response(400, text=echoed_body(request))

    with pytest.raises(ComfyError) as info:
        keyed_client(echo, odd).submit("draw", **JOB)
    message = str(info.value)
    assert "api_key_comfy_org" in message
    assert odd not in message and json.dumps(odd)[1:-1] not in message and "ef-123" not in message


def test_an_empty_key_redacts_nothing() -> None:
    """Guards the implementation: replacing an empty string would insert the marker between every character."""
    def boom(request):
        return httpx.Response(500, text="boom")

    with pytest.raises(ComfyError) as info:
        keyed_client(boom, "").submit("draw", **{**JOB, "model": "qwen_image_2.1_bf16.safetensors"})
    assert str(info.value).endswith("HTTP 500: boom")


# --- Final review M8: the image redirect and the choice of image ---------------------------------------------------------


def _redirecting(hops: dict[str, str], png: bytes, seen: list):
    """/api/view redirects to hops["/api/view"]; each later path redirects on to hops[path]; any other path serves png."""
    def handler(request):
        seen.append(request)
        if request.url.path == "/api/jobs/p-1":
            return httpx.Response(200, json={"outputs": SAVED})
        if request.url.path in hops:
            return httpx.Response(302, headers={"location": hops[request.url.path]})
        return httpx.Response(200, content=png)

    return handler


def _keyed_hosts(seen: list) -> dict[str, bool]:
    """Whether each host that was called ever received the key."""
    hosts: dict[str, bool] = {}
    for request in seen:
        hosts[request.url.host] = hosts.get(request.url.host, False) or ("x-api-key" in request.headers)
    return hosts


def test_a_relative_redirect_is_followed_with_the_key_on_the_api_host_only() -> None:
    png, seen = gradient_png(64, 32), []
    handler = _redirecting({"/api/view": "/files/a.png?sig=1"}, png, seen)
    assert client_with(handler).fetch_image("p-1") == png
    download = seen[-1]
    assert download.url.host == "cloud.test" and download.url.path == "/files/a.png" and download.url.params["sig"] == "1"
    assert download.headers["x-api-key"] == "k-123"  # it is the API's own host, so the API client followed it
    assert _keyed_hosts(seen) == {"cloud.test": True}


def test_an_absolute_redirect_to_another_host_carries_no_key() -> None:
    png, seen = gradient_png(64, 32), []
    handler = _redirecting({"/api/view": "https://storage.test/a.png?sig=1"}, png, seen)
    assert client_with(handler).fetch_image("p-1") == png
    assert seen[-1].url.host == "storage.test"
    assert _keyed_hosts(seen) == {"cloud.test": True, "storage.test": False}


@pytest.mark.parametrize("location", ["//storage.test/a.png?sig=1", "http://cloud.test/files/a.png"], ids=["protocol-relative", "other scheme"])
def test_a_redirect_that_changes_host_or_scheme_carries_no_key(location) -> None:
    """The key goes only to the API's own origin: a protocol-relative Location names another host, and http is not https."""
    png, seen = gradient_png(64, 32), []
    handler = _redirecting({"/api/view": location}, png, seen)
    assert client_with(handler).fetch_image("p-1") == png
    download = seen[-1]
    assert "x-api-key" not in download.headers and download.url.path in ("/a.png", "/files/a.png")


def test_a_chain_of_redirects_is_followed_hop_by_hop_and_the_key_stays_home() -> None:
    png, seen = gradient_png(64, 32), []
    handler = _redirecting({"/api/view": "/files/a.png", "/files/a.png": "https://storage.test/a.png"}, png, seen)
    assert client_with(handler).fetch_image("p-1") == png
    assert [r.url.path for r in seen] == ["/api/jobs/p-1", "/api/view", "/files/a.png", "/a.png"]
    assert _keyed_hosts(seen) == {"cloud.test": True, "storage.test": False}


def test_a_redirect_loop_is_a_retryable_error_not_an_endless_one() -> None:
    seen: list = []
    handler = _redirecting({"/api/view": "/api/view", }, b"", seen)
    with pytest.raises(ComfyError, match="too many") as info:
        client_with(handler).fetch_image("p-1")
    assert not isinstance(info.value, ComfySubmitFailed) and len(seen) < 20


def _viewed(outputs: dict) -> str:
    seen: list = []
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 64
    client_with(_job_routes(httpx.Response(200, content=jpeg), seen=seen, outputs=outputs)).fetch_image("p-1")
    return next(r for r in seen if r.url.path == "/api/view").url.params["filename"]


def test_the_save_image_node_is_preferred_to_a_lower_node_id() -> None:
    outputs = {"1": {"images": [{"filename": "preview.png", "type": "temp"}]},
               "2": {"images": [{"filename": "saved.png", "type": "output"}]}}
    assert _viewed(outputs) == "saved.png"


def test_output_type_images_are_preferred_and_the_lowest_node_id_is_the_fallback() -> None:
    both = {"1": {"images": [{"filename": "temp.png", "type": "temp"}]},
            "2": {"images": [{"filename": "scratch.png", "type": "temp"}, {"filename": "saved.png", "type": "output"}]},
            "3": {"images": [{"filename": "other.png", "type": "output"}]}}
    assert _viewed(both) == "saved.png"  # node 2's output beats node 2's temp image and every other node
    assert _viewed({"1": {"images": [{"filename": "temp.png", "type": "temp"}]},
                    "3": {"images": [{"filename": "other.png", "type": "output"}]}}) == "other.png"
    assert _viewed({"5": {"images": [{"filename": "five.png", "type": "temp"}]},
                    "3": {"images": [{"filename": "three.png", "type": "temp"}]}}) == "three.png"  # the old rule


def test_the_graph_and_the_image_choice_share_the_save_node_id() -> None:
    graph = comfy.graph("draw", model="m", seed=1, aspect_ratio="16:9", resolution="2K")
    assert graph[comfy.SAVE_NODE]["class_type"] == "SaveImage"


# --- Spec §5.9: an HTTP 402 on a submit is "credits exhausted": no job was queued, and a retry is refused the same way ---

LIVE_402 = '{"error":{"message":"Subscription or credits required to queue workflows","type":"PAYMENT_REQUIRED"}}'  # the 2026-10-25 outage body


def test_402_raises_credits_exhausted_not_submit_failed() -> None:
    def refused(request):
        return httpx.Response(402, text=LIVE_402)

    with pytest.raises(ComfyCreditsExhausted) as info:
        client_with(refused).submit("x", **JOB)
    assert isinstance(info.value, ComfyError) and not isinstance(info.value, ComfySubmitFailed)  # no job was queued; never retried
    assert "HTTP 402" in str(info.value) and "PAYMENT_REQUIRED" in str(info.value)
    # the reads keep their plain, retryable error: the poll loop must not read a 402 as "stop"
    with pytest.raises(ComfyError) as read:
        client_with(refused).status("p-1")
    assert not isinstance(read.value, ComfyCreditsExhausted)
    with pytest.raises(ComfyError) as fetch:
        client_with(refused).fetch_image("p-1")
    assert not isinstance(fetch.value, ComfyCreditsExhausted)


def test_402_body_key_not_leaked() -> None:
    def echo(request):
        return httpx.Response(402, text=echoed_body(request))  # a refusal that quotes the request, extra_data (the key) first

    with pytest.raises(ComfyCreditsExhausted) as info:
        keyed_client(echo).submit("draw", **JOB)
    assert "api_key_comfy_org" in str(info.value) and KEY not in str(info.value)


def test_qwen_cloud_uses_local_workflow_and_header_auth_only():
    seen = []

    def accept(request):
        seen.append(request)
        return httpx.Response(200, json={"prompt_id": "queued"})

    for key in ("", KEY):
        client = ComfyClient(BASE, key, transport=httpx.MockTransport(accept))
        try:
            assert client.submit("draw", model="qwen_image_2.1_bf16.safetensors", seed=12,
                                 aspect_ratio="21:9", resolution="2K") == "queued"
        finally:
            client.close()
    local, cloud = seen
    assert local.url.path == "/prompt" and "X-API-Key" not in local.headers
    assert cloud.url.path == "/api/prompt" and cloud.headers["X-API-Key"] == KEY
    assert KEY.encode() not in cloud.content
    body = json.loads(cloud.content)
    assert set(body) == {"prompt"}
    graph = body["prompt"]
    assert graph["1"]["inputs"]["unet_name"] == "qwen_image_2.1_bf16.safetensors"
    assert graph["4"]["inputs"]["clip_name"] == "qwen3vl_8b_bf16.safetensors"
    assert graph["5"]["inputs"]["negative_prompt"] == comfy.QWEN_NEGATIVES
    assert graph["6"]["inputs"] == {"width": 2048, "height": 880, "batch_size": 1}
    assert graph["7"]["inputs"]["steps"] == 25 and graph["7"]["inputs"]["cfg"] == 3
    assert graph["8"]["inputs"]["vae_name"] == "qwen_image_2.1_vae_bf16.safetensors"
    graph["4"]["inputs"]["clip_name"] = "qwen3vl_8b_w4a8.safetensors"
    assert body == json.loads(local.content)


def test_gemini_cannot_be_sent_to_local_comfy():
    client = ComfyClient(BASE, transport=httpx.MockTransport(lambda req: pytest.fail("unexpected request")))
    with pytest.raises(ComfySubmitFailed, match="requires Comfy Cloud"):
        client.submit("draw", **JOB)
    client.close()


def test_download_stops_at_the_byte_limit(monkeypatch):
    class TooLarge(httpx.SyncByteStream):
        def __iter__(self):
            yield b"some data"
            yield b"too much"
            pytest.fail("download continued after crossing the limit")

    monkeypatch.setattr(comfy, "MAX_IMAGE_BYTES", 10)
    with pytest.raises(ValueError, match="larger"):
        client_with(_job_routes(httpx.Response(200, stream=TooLarge()))).fetch_image("p-1")
