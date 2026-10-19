"""A fake OpenAI-compatible Hermes gateway: a real HTTP server on 127.0.0.1 inside the test process.

The responder returns (status, payload) or (status, payload, headers) for each POST.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def default_get(path: str):
    """A served, tool-less profile: /models lists the profile name, /toolsets lists one disabled toolset."""
    profile = path.split("/p/")[1].split("/")[0] if "/p/" in path else "default"
    if path.endswith("/models"):
        return 200, {"data": [{"id": profile}]}
    if path.endswith("/toolsets"):
        return 200, {"data": [{"name": "terminal", "enabled": False}]}
    return 404, {"error": "no such route"}


class FakeGateway:
    def __init__(self, responder):
        self.requests: list[dict] = []
        self.gets: list[str] = []
        self.responder = responder
        self.get_responder = default_get
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                gateway.gets.append(self.path)
                status, payload = gateway.get_responder(self.path)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                gateway.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                status, payload, *extra = gateway.responder(self.path, body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in (extra[0] if extra else {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def completion(content: str) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "hermes-agent",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
