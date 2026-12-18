"""ollama-mq: one HTTP proxy in front of the local Ollama that queues generation requests and dispatches them by
class and model affinity (docs/mq-plan.md).

A raw ASGI app, so one coroutine owns each request from enqueue to the last byte: a caller that disconnects while
queued is dequeued, one that disconnects mid-generation has its upstream connection closed (Ollama then stops
generating), and the dispatch slot is released on every path.

Callers name themselves in the base URL: http://host:11435/p/<profile>/v1. The prefix is stripped before forwarding;
a request without it belongs to `anonymous`.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from . import config as config_module
from .config import Config
from .scheduler import RunState, Waiting, pick

log = logging.getLogger("ollama_mq")

QUEUED = frozenset({
    "/v1/chat/completions", "/v1/completions", "/v1/embeddings",
    "/api/chat", "/api/generate", "/api/embed", "/api/embeddings",
})
PASSTHROUGH = frozenset({
    ("GET", "/"), ("HEAD", "/"), ("GET", "/api/tags"), ("GET", "/api/version"), ("GET", "/api/ps"),
    ("POST", "/api/show"), ("GET", "/v1/models"),
})
REFUSED_PREFIXES = ("/api/pull", "/api/delete", "/api/create", "/api/copy", "/api/push", "/api/blobs")
PROFILE_PREFIX = re.compile(r"^/p/([A-Za-z0-9][A-Za-z0-9_.-]{0,63})(/.*)?$")
ANONYMOUS = "anonymous"
HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                        "transfer-encoding", "upgrade", "host", "content-length"})
MAX_BODY_BYTES = 256 * 1024 * 1024
STATS_WINDOW_SECONDS = 3600.0

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict]]
Send = Callable[[dict], Awaitable[None]]


def split_profile(path: str) -> tuple[str, str]:
    """(profile, path without the /p/<profile> prefix)."""
    found = PROFILE_PREFIX.match(path)
    if not found:
        return ANONYMOUS, path
    return found.group(1), found.group(2) or "/"


def route_kind(method: str, path: str) -> str:
    if path.startswith("/mq/"):
        return "mq"
    if any(path == prefix or path.startswith(prefix + "/") for prefix in REFUSED_PREFIXES):
        return "refused"
    if method == "POST" and path in QUEUED:
        return "queued"
    if (method, path) in PASSTHROUGH or (method == "GET" and path.startswith("/v1/models/")):
        return "passthrough"
    return "unknown"


def model_of(body: bytes) -> str:
    try:
        value = json.loads(body).get("model")
    except (ValueError, AttributeError, UnicodeDecodeError):
        return ""
    return value if isinstance(value, str) else ""


@dataclass
class Entry:
    id: int
    profile: str
    klass: str
    rank: int
    max_wait: float
    model: str
    route: str
    enqueued_at: float
    enqueued_wall: float
    granted: asyncio.Future = field(repr=False)
    dispatched_at: float | None = None
    swap: bool = False


class Dispatcher:
    """The queue: who waits, who runs, which models are loaded. Single-threaded (one event loop)."""

    def __init__(self, cfg: Config, clock: Callable[[], float] = time.monotonic):
        self.cfg = cfg
        self.clock = clock
        self.waiting: dict[int, tuple[Waiting, Entry]] = {}
        self.running: dict[int, Entry] = {}
        self.loaded: list[str] = []  # most recently used first
        self.run = RunState()
        self._seq = itertools.count(1)

    def new_entry(self, profile: str, model: str, route: str) -> Entry:
        spec = self.cfg.class_for(profile)
        loop = asyncio.get_running_loop()
        return Entry(next(self._seq), profile, spec.name, spec.rank, spec.max_wait_seconds, model, route,
                     self.clock(), time.time(), loop.create_future())

    def enqueue(self, entry: Entry) -> None:
        self.waiting[entry.id] = (Waiting(entry.id, entry.profile, entry.klass, entry.rank, entry.model,
                                          entry.enqueued_at, entry), entry)
        self.kick()

    def cancel(self, entry: Entry) -> bool:
        """Drop a still-waiting entry; False if it was already dispatched."""
        return self.waiting.pop(entry.id, None) is not None

    def release(self, entry: Entry) -> None:
        if self.running.pop(entry.id, None) is not None:
            self.kick()

    def kick(self) -> None:
        while len(self.running) < self.cfg.width and self.waiting:
            chosen = pick([item for item, _ in self.waiting.values()], self.loaded, self.clock(), self.run,
                          self.cfg.policy)
            if chosen is None:
                return
            _, entry = self.waiting.pop(chosen.seq)
            if entry.granted.done():  # its caller is already gone
                continue
            entry.dispatched_at = self.clock()
            entry.swap = bool(entry.model) and entry.model not in self.loaded
            self._touch(entry.model)
            self.run = self.run.after(entry.model)
            self.running[entry.id] = entry
            entry.granted.set_result(True)

    def _touch(self, model: str) -> None:
        if not model:
            return
        if model in self.loaded:
            self.loaded.remove(model)
        self.loaded.insert(0, model)
        del self.loaded[self.cfg.max_loaded_models:]

    def set_loaded(self, models: list[str]) -> None:
        """The models /api/ps reports, plus any a running request is using (it may still be loading)."""
        merged = [m for m in models if m]
        for entry in self.running.values():
            if entry.model and entry.model not in merged:
                merged.insert(0, entry.model)
        self.loaded = merged


class Stats:
    """Outcomes of the last hour, for /mq/status."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.events: deque[tuple[float, str, bool, bool]] = deque()  # (monotonic, outcome, dispatched, swap)

    def add(self, outcome: str, swap: bool, dispatched: bool) -> None:
        self.events.append((self.clock(), outcome, dispatched, swap))
        self._trim()

    def _trim(self) -> None:
        horizon = self.clock() - STATS_WINDOW_SECONDS
        while self.events and self.events[0][0] < horizon:
            self.events.popleft()

    def summary(self) -> dict:
        self._trim()
        return {"dispatches": sum(1 for _, _, dispatched, _ in self.events if dispatched),
                "swaps": sum(1 for _, _, dispatched, swap in self.events if dispatched and swap),
                "outcomes": dict(Counter(outcome for _, outcome, _, _ in self.events))}


class RequestLog:
    """One JSONL line per queued request. Never raises into the request path."""

    def __init__(self, path: Path | None):
        self.path = path
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, record: dict) -> None:
        line = json.dumps(record, separators=(",", ":"), sort_keys=True)
        if self.path is None:
            log.info("request %s", line)
            return
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            log.exception("cannot write the request log")


async def _read_body(receive: Receive) -> bytes | None:
    """The whole request body, or None when the caller disconnected first or it is too large."""
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


async def _wait_disconnect(receive: Receive) -> None:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return


async def _send_json(send: Send, status: int, payload: dict,
                     headers: tuple[tuple[bytes, bytes], ...] = ()) -> None:
    body = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                            *headers]})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class UpstreamUnavailable(Exception):
    pass


class OllamaMQ:
    def __init__(self, cfg: Config | None = None, clock: Callable[[], float] = time.monotonic,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg or config_module.load()
        self.clock = clock
        self.dispatcher = Dispatcher(self.cfg, clock)
        self.stats = Stats(clock)
        self.requests = RequestLog(self.cfg.log_path)
        self._transport = transport
        self.client: httpx.AsyncClient | None = None
        self._refresher: asyncio.Task | None = None
        self.last_ps_ok: bool | None = None
        self.last_ps_at: float | None = None
        self._ids = itertools.count(1)

    # --- lifecycle --------------------------------------------------------------------------------------------------

    async def startup(self) -> None:
        timeout = httpx.Timeout(connect=self.cfg.connect_timeout_seconds, read=None, write=None, pool=None)
        limits = httpx.Limits(max_connections=None, max_keepalive_connections=32)
        self.client = httpx.AsyncClient(base_url=self.cfg.upstream, timeout=timeout, limits=limits,
                                        transport=self._transport)
        self._refresher = asyncio.create_task(self._refresh_loop())

    async def shutdown(self) -> None:
        if self._refresher:
            self._refresher.cancel()
        if self.client:
            await self.client.aclose()

    async def _refresh_loop(self) -> None:
        while True:
            await self.refresh_loaded()
            await asyncio.sleep(self.cfg.ps_refresh_seconds)

    async def refresh_loaded(self) -> None:
        assert self.client is not None
        try:
            response = await self.client.get("/api/ps", timeout=self.cfg.passthrough_timeout_seconds)
            response.raise_for_status()
            models = [entry.get("name") or entry.get("model") or "" for entry in response.json().get("models", [])]
            self.dispatcher.set_loaded(models)
            self.last_ps_ok = True
        except (httpx.HTTPError, ValueError, AttributeError):
            self.last_ps_ok = False
        self.last_ps_at = time.time()

    # --- ASGI -------------------------------------------------------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        if self.client is None:  # served without lifespan (some test harnesses)
            await self.startup()
        method = scope["method"].upper()
        profile, path = split_profile(scope["path"])
        kind = route_kind(method, path)
        if kind == "mq":
            await self._mq(path, send)
        elif kind == "refused":
            await _send_json(send, 403, {"error": f"{path} is refused by ollama-mq: model management goes to Ollama "
                                                  "directly, by an operator"})
        elif kind == "unknown":
            await _send_json(send, 404, {"error": f"ollama-mq does not serve {method} {path}"})
        else:
            body = await _read_body(receive)
            if body is None:
                return
            if kind == "passthrough":
                await self._passthrough(scope, method, path, body, send)
            else:
                await self._queued(scope, receive, send, profile, method, path, body)

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await self.startup()
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await self.shutdown()
                await send({"type": "lifespan.shutdown.complete"})
                return

    # --- routes -----------------------------------------------------------------------------------------------------

    async def _mq(self, path: str, send: Send) -> None:
        if path == "/mq/status":
            await _send_json(send, 200, self.status())
        elif path == "/mq/health":
            await _send_json(send, 200, {"ok": True, "upstream": self.cfg.upstream, "upstream_ok": self.last_ps_ok,
                                         "checked_at": self.last_ps_at})
        else:
            await _send_json(send, 404, {"error": f"ollama-mq has no {path}"})

    def status(self) -> dict:
        now = self.clock()
        waiting = [entry for _, entry in self.dispatcher.waiting.values()]
        oldest = max((now - entry.enqueued_at for entry in waiting), default=0.0)
        return {
            "upstream": self.cfg.upstream,
            "width": self.cfg.width,
            "running": [{"id": e.id, "profile": e.profile, "model": e.model, "class": e.klass, "route": e.route,
                         "elapsed_seconds": round(now - (e.dispatched_at or now), 1), "swap": e.swap}
                        for e in self.dispatcher.running.values()],
            "queue": {
                "depth": len(waiting),
                "by_class": dict(Counter(e.klass for e in waiting)),
                "by_model": dict(Counter(e.model for e in waiting)),
                "by_profile": dict(Counter(e.profile for e in waiting)),
                "oldest_wait_seconds": round(oldest, 1),
            },
            "loaded_models": list(self.dispatcher.loaded),
            "upstream_ok": self.last_ps_ok,
            "last_hour": self.stats.summary(),
        }

    async def _passthrough(self, scope: Scope, method: str, path: str, body: bytes, send: Send) -> None:
        try:
            await self._relay(scope, method, path, body, send, timeout=self.cfg.passthrough_timeout_seconds)
        except UpstreamUnavailable as exc:
            await _send_json(send, 502, {"error": f"ollama-mq could not reach Ollama: {exc}"})

    async def _queued(self, scope: Scope, receive: Receive, send: Send, profile: str, method: str, path: str,
                      body: bytes) -> None:
        dispatcher = self.dispatcher
        entry = dispatcher.new_entry(profile, model_of(body), path)
        disconnect = asyncio.ensure_future(_wait_disconnect(receive))
        outcome, status = "cancelled", 0
        dispatcher.enqueue(entry)
        try:
            remaining = entry.max_wait - (self.clock() - entry.enqueued_at)
            done, _ = await asyncio.wait({entry.granted, disconnect}, timeout=max(0.0, remaining),
                                         return_when=asyncio.FIRST_COMPLETED)
            dispatched = entry.granted.done() and not entry.granted.cancelled()
            if not dispatched:
                dispatcher.cancel(entry)
                entry.granted.cancel()
                if disconnect in done:
                    outcome, status = "disconnected_queued", 0
                else:
                    outcome, status = "queue_timeout", 503
                    await _send_json(send, 503, {
                        "error": f"ollama-mq: no GPU slot within {int(entry.max_wait)} s for class {entry.klass}",
                        "reason": "queue_wait_exceeded", "class": entry.klass, "profile": profile,
                        "waited_seconds": round(self.clock() - entry.enqueued_at, 1)},
                        headers=((b"retry-after", b"30"),))
                return
            if disconnect.done():  # dispatched, but its caller left at the same moment
                outcome, status = "disconnected_running", 0
                return
            relay = asyncio.ensure_future(self._relay(scope, method, path, body, send))
            done, _ = await asyncio.wait({relay, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if relay in done:
                try:
                    status = relay.result()
                    outcome = "ok" if status < 400 else f"http_{status}"
                except UpstreamUnavailable as exc:
                    outcome, status = "upstream_error", 502
                    await _send_json(send, 502, {"error": f"ollama-mq could not reach Ollama: {exc}"})
            else:
                relay.cancel()  # closes the upstream connection, so Ollama stops generating
                await asyncio.gather(relay, return_exceptions=True)
                outcome, status = "disconnected_running", 0
        finally:
            disconnect.cancel()
            dispatcher.cancel(entry)
            dispatcher.release(entry)
            self._record(entry, outcome, status)

    def _record(self, entry: Entry, outcome: str, status: int) -> None:
        now = self.clock()
        started = entry.dispatched_at
        self.stats.add(outcome, entry.swap, started is not None)
        wait = (now if started is None else started) - entry.enqueued_at
        self.requests.write({
            "id": entry.id, "profile": entry.profile, "model": entry.model, "class": entry.klass,
            "route": entry.route, "enqueued_at": round(entry.enqueued_wall, 3),
            "wait_seconds": round(wait, 3),
            "run_seconds": None if started is None else round(now - started, 3),
            "outcome": outcome, "status": status, "swap": entry.swap,
        })

    async def _relay(self, scope: Scope, method: str, path: str, body: bytes, send: Send,
                     timeout: float | None = None) -> int:
        """Forward one request and stream the response back unchanged. UpstreamUnavailable if nothing was sent to
        the caller yet; once the response has started, a failure just ends the body."""
        assert self.client is not None
        query = scope.get("query_string", b"").decode("latin-1")
        url = path + (f"?{query}" if query else "")
        headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in scope.get("headers", [])
                   if k.decode("latin-1").lower() not in HOP_BY_HOP]
        request = self.client.build_request(method, url, headers=headers, content=body,
                                            timeout=httpx.Timeout(timeout, connect=self.cfg.connect_timeout_seconds)
                                            if timeout else httpx.USE_CLIENT_DEFAULT)
        try:
            response = await self.client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(type(exc).__name__) from exc
        try:
            await send({"type": "http.response.start", "status": response.status_code,
                        "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in response.headers.multi_items()
                                    if k.lower() not in HOP_BY_HOP or k.lower() == "content-length"]})
            try:
                async for chunk in response.aiter_raw():
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
            except httpx.HTTPError:
                log.warning("upstream failed mid-response for %s %s", method, path)
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return response.status_code
        finally:
            await response.aclose()


def create_app() -> OllamaMQ:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return OllamaMQ()
