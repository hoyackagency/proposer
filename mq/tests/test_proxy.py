"""ollama-mq against the stub Ollama, both served by real uvicorn servers on loopback ports."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket

import httpx
import uvicorn

from ollama_mq import config
from ollama_mq.app import OllamaMQ
from tests.stub_ollama import StubOllama

CLASSES = {
    "classes": {"interactive": {"rank": 0, "max_wait_seconds": 30}, "pipeline": {"rank": 1, "max_wait_seconds": 30},
                "normal": {"rank": 2, "max_wait_seconds": 30}, "batch": {"rank": 3, "max_wait_seconds": 30}},
    "default_class": "normal",
    "profiles": {"interactive": ["mercury"], "pipeline": ["default", "proposal-writer"], "batch": ["adversary-*"]},
}


def make_config(upstream: str, tmp_path, **overrides):
    data = {"upstream": upstream, "width": 1, "log_path": str(tmp_path / "requests.jsonl"), **CLASSES, **overrides}
    return config.from_dict(data)


@contextlib.asynccontextmanager
async def served(app):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.005)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@contextlib.asynccontextmanager
async def stack(tmp_path, stub=None, **overrides):
    stub = stub or StubOllama()
    async with served(stub) as upstream:
        proxy = OllamaMQ(make_config(upstream, tmp_path, **overrides))
        async with served(proxy) as url:
            async with httpx.AsyncClient(base_url=url, timeout=30) as client:
                yield stub, proxy, client


def records(tmp_path):
    path = tmp_path / "requests.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def chat(model, tag="", stream=True):
    return {"model": model, "tag": tag, "stream": stream, "messages": [{"role": "user", "content": "hi"}]}


async def until(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


def run(coro):
    asyncio.run(coro)


# --- routing ----------------------------------------------------------------------------------------------------------

def test_probe_routes_pass_through_under_the_profile_prefix(tmp_path):
    async def scenario():
        async with stack(tmp_path, StubOllama(loaded=("qwen",))) as (stub, proxy, client):
            tags = await client.get("/p/proposal-writer/api/tags")
            assert tags.status_code == 200 and tags.json()["models"] == [{"name": "qwen"}]
            assert (await client.post("/p/proposal-writer/api/show", json={"model": "qwen"})).status_code == 200
            assert (await client.get("/api/version")).json() == {"version": "stub"}
            # Hermes tries LM Studio's probe first and takes any 200 as LM Studio: it must be a 404.
            assert (await client.get("/p/proposal-writer/api/v1/models")).status_code == 404
            assert "GET /api/tags" in stub.paths and "POST /api/show" in stub.paths
            assert not any("/p/" in path or "/api/v1/models" in path for path in stub.paths)
            assert records(tmp_path) == []  # probes are never queued
    run(scenario())


def test_model_management_is_refused(tmp_path):
    async def scenario():
        async with stack(tmp_path) as (stub, proxy, client):
            for path in ("/api/pull", "/p/x/api/delete", "/api/create", "/api/copy", "/api/push", "/api/blobs/sha"):
                assert (await client.post(path, json={})).status_code == 403
            assert not any(p.startswith("POST /api/") for p in stub.paths)
    run(scenario())


def test_a_streamed_chat_is_forwarded_chunk_by_chunk_and_logged(tmp_path):
    async def scenario():
        async with stack(tmp_path, StubOllama(chunks=3, loaded=("qwen",))) as (stub, proxy, client):
            async with client.stream("POST", "/p/proposal-writer/api/chat", json=chat("qwen", "w")) as response:
                lines = [json.loads(line) async for line in response.aiter_lines() if line]
            assert response.status_code == 200
            assert [line.get("index") for line in lines] == [0, 1, 2, None] and lines[-1]["done"] is True
            assert stub.paths[-1] == "POST /api/chat"
            await until(lambda: records(tmp_path))
            [record] = records(tmp_path)
            assert record["profile"] == "proposal-writer" and record["class"] == "pipeline"
            assert record["model"] == "qwen" and record["outcome"] == "ok" and record["swap"] is False
            status = (await client.get("/mq/status")).json()
            assert status["queue"]["depth"] == 0 and status["last_hour"]["dispatches"] == 1
    run(scenario())


def test_a_request_without_a_prefix_is_anonymous_in_the_default_class(tmp_path):
    async def scenario():
        async with stack(tmp_path) as (stub, proxy, client):
            assert (await client.post("/v1/chat/completions", json=chat("m"))).status_code == 200
            await until(lambda: records(tmp_path))
            assert records(tmp_path)[0]["profile"] == "anonymous" and records(tmp_path)[0]["class"] == "normal"
    run(scenario())


# --- disconnects, failures and the wait bound -------------------------------------------------------------------------

def test_a_caller_that_leaves_while_queued_is_dropped_before_it_reaches_ollama(tmp_path):
    async def scenario():
        async with stack(tmp_path, StubOllama(chunks=40, chunk_seconds=0.01)) as (stub, proxy, client):
            first = asyncio.create_task(client.post("/p/adversary-a/api/chat", json=chat("m", "first")))
            await until(lambda: stub.in_flight == 1)
            leaver = asyncio.create_task(client.post("/p/adversary-b/api/chat", json=chat("m", "leaver")))
            await until(lambda: proxy.dispatcher.waiting)
            leaver.cancel()
            await asyncio.gather(leaver, return_exceptions=True)
            await until(lambda: not proxy.dispatcher.waiting)
            assert (await first).status_code == 200
            await until(lambda: len(records(tmp_path)) == 2)
            assert stub.completed == [("m", "first")]
            assert {r["outcome"] for r in records(tmp_path)} == {"ok", "disconnected_queued"}
    run(scenario())


def test_a_caller_that_leaves_mid_generation_stops_ollama_and_frees_the_slot(tmp_path):
    async def scenario():
        async with stack(tmp_path, StubOllama(chunks=200, chunk_seconds=0.01)) as (stub, proxy, client):
            async with client.stream("POST", "/p/adversary-a/api/chat", json=chat("m", "long")) as response:
                async for _ in response.aiter_lines():
                    break
            await until(lambda: stub.cancelled == 1)
            await until(lambda: not proxy.dispatcher.running)
            stub.chunks = 1
            assert (await client.post("/p/adversary-a/api/chat", json=chat("m", "next"))).status_code == 200
            await until(lambda: len(records(tmp_path)) == 2)
            assert [r["outcome"] for r in records(tmp_path)] == ["disconnected_running", "ok"]
    run(scenario())


def test_an_unreachable_ollama_is_a_502_and_frees_the_slot(tmp_path):
    async def scenario():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            dead = f"http://127.0.0.1:{sock.getsockname()[1]}"  # bound, never listening: connection refused
            proxy = OllamaMQ(make_config(dead, tmp_path))
            async with served(proxy) as url, httpx.AsyncClient(base_url=url, timeout=10) as client:
                for _ in range(2):  # the slot is free again after a failure
                    response = await client.post("/p/proposal-writer/api/chat", json=chat("m"))
                    assert response.status_code == 502 and "could not reach Ollama" in response.json()["error"]
                assert (await client.get("/api/tags")).status_code == 502
                await until(lambda: len(records(tmp_path)) == 2)
                assert [r["outcome"] for r in records(tmp_path)] == ["upstream_error", "upstream_error"]
    run(scenario())


def test_an_upstream_error_status_is_relayed_not_retried(tmp_path):
    async def scenario():
        stub = StubOllama()
        stub.fail_status = 500
        async with stack(tmp_path, stub) as (stub, proxy, client):
            response = await client.post("/p/proposal-writer/api/chat", json=chat("m"))
            assert response.status_code == 500 and response.json() == {"error": "stub failure"}
            assert stub.paths.count("POST /api/chat") == 1
            await until(lambda: records(tmp_path))
            assert records(tmp_path)[0]["outcome"] == "http_500"
    run(scenario())


def test_a_request_still_queued_at_its_class_bound_gets_a_clean_503(tmp_path):
    async def scenario():
        classes = json.loads(json.dumps(CLASSES["classes"]))
        classes["batch"]["max_wait_seconds"] = 0.2
        async with stack(tmp_path, StubOllama(chunks=60, chunk_seconds=0.01), classes=classes) as (stub, proxy, client):
            first = asyncio.create_task(client.post("/p/proposal-writer/api/chat", json=chat("m", "first")))
            await until(lambda: stub.in_flight == 1)
            late = await client.post("/p/adversary-a/api/chat", json=chat("m", "late"))
            assert late.status_code == 503 and late.headers["retry-after"] == "30"
            assert late.json()["reason"] == "queue_wait_exceeded" and late.json()["class"] == "batch"
            assert (await first).status_code == 200
            assert stub.completed == [("m", "first")]
    run(scenario())


# --- the load scenario ------------------------------------------------------------------------------------------------

SEATS = {"sol": "qwen", "astra": "gptoss", "deepseek": "gptoss", "grok": "nemo"}


def burst():
    """16 reviewers (4 lenses x 4 seats on three models) and 2 writers, interleaved as they would arrive."""
    requests = [(f"adversary-{lens}-{seat}", model, f"{lens}-{seat}")
                for lens in ("ceo", "cfo", "coo", "cto") for seat, model in SEATS.items()]
    requests.insert(3, ("proposal-writer", "qwen", "writer-1"))
    requests.insert(9, ("proposal-writer", "qwen", "writer-2"))
    return requests


async def send_burst(client, prefix=True):
    """A long-running reviewer first (it holds the slot while the burst queues), then the burst."""
    path = "/p/adversary-ceo-astra/api/chat" if prefix else "/api/chat"
    tasks = [asyncio.create_task(client.post(path, json=chat("gptoss", "blocker")))]
    await asyncio.sleep(0.02)
    for profile, model, tag in burst():
        path = f"/p/{profile}/api/chat" if prefix else "/api/chat"
        tasks.append(asyncio.create_task(client.post(path, json=chat(model, tag))))
        await asyncio.sleep(0.003)  # a stable arrival order
    return tasks


def test_the_burst_runs_one_at_a_time_interactive_next_writers_before_the_batch_tail_with_fewer_swaps(tmp_path):
    async def scenario():
        stub = StubOllama(chunks=2, chunk_seconds=0.01, swap_seconds=0.03, loaded=("qwen", "gptoss"))
        stub.hold = {"blocker": 0.4}
        async with stack(tmp_path, stub) as (stub, proxy, client):
            tasks = await send_burst(client)
            await until(lambda: len(proxy.dispatcher.waiting) >= 18)
            tasks.append(asyncio.create_task(client.post("/p/mercury/api/chat", json=chat("gemma", "owner"))))
            assert all(r.status_code == 200 for r in await asyncio.gather(*tasks))
        order = [tag for _, tag in stub.completed]
        assert stub.peak == 1
        assert order[0] == "blocker" and order.index("owner") == 1  # straight after the request already running
        assert max(order.index("writer-1"), order.index("writer-2")) <= 3
        assert stub.swaps <= 4  # nemo and gemma must load once each, plus their way back
        return stub.swaps

    def fifo():
        async def direct():
            stub = StubOllama(chunks=2, chunk_seconds=0.01, swap_seconds=0.03, loaded=("qwen", "gptoss"))
            stub.hold = {"blocker": 0.4}
            lock = asyncio.Lock()  # Ollama with one slot: first in, first out
            generate = stub._generate

            async def serial(*args):
                async with lock:
                    await generate(*args)
            stub._generate = serial
            async with served(stub) as url, httpx.AsyncClient(base_url=url, timeout=30) as client:
                tasks = await send_burst(client, prefix=False)
                await asyncio.gather(*tasks)
            return stub.swaps
        return asyncio.run(direct())

    async def both():
        return await scenario()

    queued_swaps = asyncio.run(both())
    fifo_swaps = fifo()
    print(f"swaps: queued {queued_swaps}, fifo {fifo_swaps}")
    assert queued_swaps < fifo_swaps, (queued_swaps, fifo_swaps)
