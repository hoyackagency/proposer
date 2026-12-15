"""A fake Ollama for the proxy tests: configurable generation time and swap cost, two loaded models at most, and a
record of what it served (peak concurrency, swaps, cancelled generations, the order of requests)."""

from __future__ import annotations

import asyncio
import json


class StubOllama:
    def __init__(self, chunks: int = 3, chunk_seconds: float = 0.01, swap_seconds: float = 0.05,
                 max_loaded: int = 2, loaded: tuple[str, ...] = ()):
        self.chunks = chunks
        self.chunk_seconds = chunk_seconds
        self.swap_seconds = swap_seconds
        self.max_loaded = max_loaded
        self.loaded: list[str] = list(loaded)
        self.in_flight = 0
        self.peak = 0
        self.swaps = 0
        self.cancelled = 0
        self.completed: list[tuple[str, str]] = []  # (model, tag) in completion order
        self.paths: list[str] = []
        self.fail_status: int | None = None
        self.hold: dict[str, float] = {}  # tag -> extra seconds before the first chunk

    async def _json(self, send, status, payload):
        body = json.dumps(payload).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while (message := await receive())["type"] != "lifespan.shutdown":
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
            await send({"type": "lifespan.shutdown.complete"})
            return
        path, method = scope["path"], scope["method"]
        self.paths.append(f"{method} {path}")
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        if path == "/api/ps":
            return await self._json(send, 200, {"models": [{"name": m, "model": m} for m in self.loaded]})
        if path == "/api/tags":
            return await self._json(send, 200, {"models": [{"name": m} for m in self.loaded]})
        if path == "/api/version":
            return await self._json(send, 200, {"version": "stub"})
        if path == "/api/show":
            return await self._json(send, 200, {"model_info": {"general.context_length": 65536}})
        if path not in ("/v1/chat/completions", "/api/chat", "/api/generate"):
            return await self._json(send, 404, {"error": "not found"})
        request = json.loads(body or b"{}")
        if self.fail_status:
            return await self._json(send, self.fail_status, {"error": "stub failure"})
        await self._generate(request, receive, send)

    async def _generate(self, request, receive, send):
        model, tag = request.get("model", ""), request.get("tag", "")
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        gone = asyncio.ensure_future(self._disconnected(receive))
        try:
            if model not in self.loaded:
                self.swaps += 1
                await asyncio.sleep(self.swap_seconds)
                self.loaded.insert(0, model)
                del self.loaded[self.max_loaded:]
            else:
                self.loaded.remove(model)
                self.loaded.insert(0, model)
            await asyncio.sleep(self.hold.get(tag, 0.0))
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/x-ndjson")]})
            for index in range(self.chunks):
                await asyncio.sleep(self.chunk_seconds)
                if gone.done():
                    self.cancelled += 1
                    return
                line = json.dumps({"model": model, "tag": tag, "index": index, "done": False}) + "\n"
                await send({"type": "http.response.body", "body": line.encode(), "more_body": True})
            await send({"type": "http.response.body", "body": b'{"done":true}\n', "more_body": False})
            self.completed.append((model, tag))
        finally:
            gone.cancel()
            self.in_flight -= 1

    @staticmethod
    async def _disconnected(receive):
        while (await receive())["type"] != "http.disconnect":
            pass
