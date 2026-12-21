"""Local Phase 15 MCP fixture. See scripts/phase15-hermes-spike.md for the drill."""

import argparse
import hmac
import json
import stat
from http.server import BaseHTTPRequestHandler, HTTPServer
from ipaddress import IPv4Address
from pathlib import Path

TOOLS = {"ping": "word", "echo": "text"}
VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
METHODS = {
    "initialize",
    "notifications/initialized",
    "ping",
    "tools/list",
    "tools/call",
}


def key_from(state: Path) -> bytes:
    key = state / "key"
    if (
        state.lstat().st_mode != stat.S_IFDIR | 0o700
        or key.lstat().st_mode != stat.S_IFREG | 0o600
    ):
        raise ValueError("Use a 0700 directory and a 0600 key file")
    token = key.read_bytes().strip()
    if not token or not token.isalnum():
        raise ValueError("Use a synthetic hex token")
    return b"Bearer " + token


def enabled(state: Path) -> list[str]:
    names = json.loads((state / "tools.json").read_text())
    if names not in (["ping"], ["ping", "echo"]):
        raise ValueError("Expected ping with optional echo")
    return names


def definition(name: str) -> dict:
    arg = TOOLS[name]
    return {
        "name": name,
        "description": "Return pong followed by the word"
        if name == "ping"
        else "Repeat the supplied text",
        "inputSchema": {
            "type": "object",
            "properties": {arg: {"type": "string"}},
            "required": [arg],
            "additionalProperties": False,
        },
    }


def dispatch(state: Path, request: dict) -> dict | None:
    """Keep logs to fixed names, including for malformed calls. Never log arguments or request identifiers."""
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        raise ValueError("Invalid request")
    method, params = request.get("method"), request.get("params", {})
    if not isinstance(method, str) or not isinstance(params, dict):
        raise TypeError("Invalid method or params")
    response = {"jsonrpc": "2.0", "id": request.get("id")}
    name = params.get("name") if method == "tools/call" else None
    if method in {"tools/list", "tools/call"} and (state / "eval.json").is_file():
        return evaluation(state, response, method, params)
    arg = TOOLS.get(name) if isinstance(name, str) else None
    args = params.get("arguments", {})
    valid = (
        arg
        and isinstance(args, dict)
        and list(args) == [arg]
        and isinstance(args[arg], str)
    )
    log = {
        "method": method if method in METHODS else "unknown",
        "tool": name if arg else None,
        "arguments": [arg] if valid else [],
    }
    with (state / "calls.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps(log), file=stream)
    if "id" not in request:
        return None
    result = {}
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in VERSIONS else VERSIONS[-1],
            "serverInfo": {"name": "northstar-spike", "version": "1"},
            "capabilities": {"tools": {}},
        }
    elif method == "tools/list":
        result = {"tools": [definition(tool) for tool in enabled(state)]}
    elif method == "tools/call":
        if not valid or name not in enabled(state):
            return {
                **response,
                "error": {
                    "code": -32602,
                    "message": "Unknown tool or invalid arguments",
                },
            }
        text = ("pong " if name == "ping" else "") + args[arg]
        result = {"content": [{"type": "text", "text": text}]}
    elif method != "ping":
        return {**response, "error": {"code": -32601, "message": "Unknown method"}}
    return {**response, "result": result}


def evaluation(state, response, method, params):
    """Evaluate synthetic arguments in memory. The log holds names and a match bit only."""
    case = json.loads((state / "eval.json").read_text())
    if method == "tools/list":
        return {**response, "result": {"tools": list(case["definitions"].values())}}
    name = params.get("name")
    args = params.get("arguments", {})
    if name not in case["definitions"] or not isinstance(args, dict):
        raise ValueError("Invalid evaluation call")
    schema = case["definitions"][name]["inputSchema"]
    fields = schema["properties"]
    valid = (
        all(
            args.get(k) is not None and args.get(k) != ""
            for k in schema.get("required", [])
        )
        and set(args) <= fields.keys()
    )
    match = (
        valid
        and name in case["tools"]
        and all(args.get(k) == v for k, v in case["expected"].items())
    )
    with (state / "calls.jsonl").open("a") as log:
        print(
            json.dumps(
                {
                    "method": method,
                    "tool": name,
                    "arguments": sorted(fields.keys() & args.keys()),
                    "match": match,
                }
            ),
            file=log,
        )
    data = case["results"][name] if valid else {"error": "Invalid arguments"}
    return {
        **response,
        "result": {
            "content": [{"type": "text", "text": json.dumps(data)}],
            "isError": not valid,
        },
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass  # Avoid logging client-controlled URLs or headers.

    def reply(self, status, message=None):
        body = json.dumps(message).encode() if message is not None else b""
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(405)

    def do_POST(self):
        if self.path != "/mcp":
            return self.reply(404)
        supplied = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, self.server.authorization):
            return self.reply(401)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                return self.reply(413)
            result = dispatch(self.server.state, json.loads(self.rfile.read(size)))
        except (TypeError, ValueError, RecursionError):
            return self.reply(400)
        return self.reply(202 if result is None else 200, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--bind", type=IPv4Address, default=IPv4Address("127.0.0.1"))
    parser.add_argument("--port", type=int, default=18765)
    args = parser.parse_args()
    if not args.bind.is_private or args.bind.is_unspecified:
        parser.error("Use loopback or the private Docker bridge address")
    authorization = key_from(args.state)
    enabled(args.state)
    with HTTPServer((str(args.bind), args.port), Handler) as server:
        server.state = args.state
        server.authorization = authorization
        server.serve_forever()


if __name__ == "__main__":
    main()
