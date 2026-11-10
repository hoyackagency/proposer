"""A scripted Hermes gateway for the pipeline tests: every model call except the writer's draft sequence crosses real
HTTP to it. It serves any profile name.

Routing: a reviewer profile → "review"; the art-director profile → "scenes"; a planning request's explicit
document_kind → its planning kind; otherwise the JSON-schema title in a structured call's messages → one of the kinds
below. Unknown kinds answer 500 with the prompt head, so a new structured call fails loudly instead of hanging a worker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import socket
import threading
from typing import Callable
from urllib.parse import urlparse

SCHEMA_KINDS = {
    "MasterRevision": "master_revision",
    "OwnerAnswersRevision": "owner_answers",
    "CommitmentAudit": "commitment_audit",
    "GovNarrative": "gov_narrative",
    "GovOutline": "gov_outline",
    "MilestoneScopes": "milestone_scopes",
    "PricingCostModel": "pricing_cost_model",
    "Selection": "selection",
    "LayoutKit": "layout_kit",
    "LeanCanvas": "planning_lean_canvas",
    "BusinessRequirementsDocument": "planning_brd",
    "FunctionalRequirementsDocument": "planning_frd",
    "NonfunctionalRequirementsDocument": "planning_nfr",
    "UserExperienceDocument": "planning_ux",
    "BackendSpecification": "planning_backend",
    "OpenApiSpecification": "planning_openapi",
    "DatabaseSpecification": "planning_database",
    "JiraPlan": "planning_jira_plan",
    "JiraRegister": "planning_jira_register",
}
ART_PROFILES = {"art-director"}
SCHEMA_MARKER = "\nJSON schema:\n"


@dataclass
class Call:
    profile: str
    kind: str
    body: dict
    headers: dict[str, str]
    user_text: str
    schema_title: str | None = None
    extra: dict = field(default_factory=dict)


def last_user_text(body: dict) -> str:
    users = [m.get("content") or "" for m in body.get("messages", []) if m.get("role") == "user"]
    return users[-1] if users else ""


def schema_title(user_text: str) -> str | None:
    if SCHEMA_MARKER not in user_text:
        return None
    try:
        return json.loads(user_text.rsplit(SCHEMA_MARKER, 1)[1]).get("title")
    except ValueError:
        return None


def kind_of(profile: str, body: dict, reviewer_models: dict[str, str]) -> str:
    if profile in reviewer_models:
        return "review"
    if profile in ART_PROFILES:
        return "scenes"
    user_text = last_user_text(body)
    try:
        document_kind = json.loads(user_text).get("document_kind")
    except (ValueError, AttributeError):
        document_kind = None
    planning_kind = f"planning_{document_kind}" if document_kind else ""
    if planning_kind in SCHEMA_KINDS.values():
        return planning_kind
    return SCHEMA_KINDS.get(schema_title(user_text) or "", "unknown")


def body_schema_title(body: dict) -> str | None:
    for message in body.get("messages", []):
        title = schema_title(message.get("content") or "")
        if title:
            return title
    return None


def completion(content: str, model: str, tokens: int = 100) -> dict:
    return {
        "id": "chatcmpl-scripted",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "runtime": {"model": model},
        "usage": {"prompt_tokens": tokens // 2, "completion_tokens": tokens - tokens // 2, "total_tokens": tokens},
    }


class ScriptedGateway:
    def __init__(self, script: dict[str, Callable[[Call], dict | str]], reviewer_models: dict[str, str]):
        self.script, self.reviewer_models = script, reviewer_models
        self.calls: list[Call] = []
        self.lock = threading.Lock()
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet
                pass

            def _send(self, status: int, payload: dict) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                profile = self.path.split("/p/")[1].split("/")[0] if "/p/" in self.path else "default"
                if self.path.endswith("/models"):
                    return self._send(200, {"data": [{"id": profile}]})
                if self.path.endswith("/toolsets"):
                    return self._send(200, {"data": []})
                return self._send(404, {"error": f"no such route {self.path}"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                profile = self.path.split("/p/")[1].split("/")[0] if "/p/" in self.path else "default"
                kind = kind_of(profile, body, gateway.reviewer_models)
                user_text = last_user_text(body)
                call = Call(profile, kind, body, {k.lower(): v for k, v in self.headers.items()}, user_text, body_schema_title(body))
                with gateway.lock:
                    gateway.calls.append(call)
                handler = gateway.script.get(kind)
                if handler is None:
                    return self._send(500, {"error": f"unscripted call kind '{kind}' for profile '{profile}': {user_text[:200]}"})
                try:
                    result = handler(call)
                except Exception as exc:  # a scripting bug must surface in the test, not as a silent timeout
                    return self._send(500, {"error": f"script for '{kind}' raised {type(exc).__name__}: {exc}"})
                if isinstance(result, str):
                    result = completion(result, gateway.reviewer_models.get(profile, profile))
                return self._send(200, result)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True, name="scripted-gateway").start()

    def calls_of(self, kind: str) -> list[Call]:
        with self.lock:
            return [c for c in self.calls if c.kind == kind]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class ExternalNetworkError(RuntimeError):
    pass


def _loopback_address(family: int, address: object) -> bool:
    if family not in (socket.AF_INET, socket.AF_INET6):
        return True
    if not isinstance(address, tuple) or not address:
        return False
    host = address[0]
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="ignore")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _docker_test_postgres_configured() -> bool:
    for name in ("DATABASE_URL", "PIPELINE_DATABASE_URL"):
        value = os.environ.get(name)
        if not value:
            continue
        try:
            parsed = urlparse(value)
            if (
                parsed.scheme in {"postgresql", "postgresql+psycopg"}
                and parsed.hostname == "db-test"
                and parsed.port == 5432
            ):
                return True
        except ValueError:
            pass
    return False


def install_loopback_guard(monkeypatch) -> list[tuple[int, object]]:
    attempts: list[tuple[int, object]] = []
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    postgres_configured = _docker_test_postgres_configured()
    postgres_addresses: set[tuple[int, str]] = set()
    if postgres_configured:
        try:
            resolved = socket.getaddrinfo("db-test", 5432, type=socket.SOCK_STREAM)
        except socket.gaierror:
            resolved = []
        postgres_addresses = {
            (family, address[0])
            for family, _type, _protocol, _canonical_name, address in resolved
            if family in (socket.AF_INET, socket.AF_INET6) and address
        }

    def check(connected_socket: socket.socket, address: object) -> None:
        if _loopback_address(connected_socket.family, address):
            return
        if postgres_configured and isinstance(address, tuple) and len(address) >= 2 and address[1] == 5432:
            host = address[0].decode("ascii", errors="ignore") if isinstance(address[0], bytes) else address[0]
            if host == "db-test" or (connected_socket.family, host) in postgres_addresses:
                return
        attempts.append((connected_socket.family, address))
        raise ExternalNetworkError(f"non-loopback connection refused by pipeline guard: {address!r}")

    def connect(connected_socket: socket.socket, address: object) -> None:
        check(connected_socket, address)
        return real_connect(connected_socket, address)

    def connect_ex(connected_socket: socket.socket, address: object) -> int:
        check(connected_socket, address)
        return real_connect_ex(connected_socket, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    return attempts
