"""Thin synchronous HTTP client wrapping the Proposer REST API."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .config import get_api_key, get_backend_root, get_base_url, get_timeout


class ProposerError(ToolError, RuntimeError):
    """Raised when the Proposer API returns an error or is unreachable.

    A ToolError, so the MCP SDK returns the message to the client as the tool error (any other exception type is
    reduced to "Error executing tool <name>" in mcp 2.x).

    status and said are the API's status code and its own words, when it answered.
    """

    def __init__(self, message: str, *, status: int | None = None, said: str | None = None) -> None:
        super().__init__(message)
        self.status, self.said = status, said


# The caller's own `prop_` key while the HTTP server handles a request authenticated with one (set by http_app's
# auth middleware). Every backend call made for that request then runs as that key's organization, not as this
# server's own PROPOSER_API_KEY. Unset (None) for the shared MCP token and for the stdio server.
caller_key: ContextVar[str | None] = ContextVar("proposer_caller_key", default=None)

WRITE_STILL_RUNNING = "The write is still running on the server; poll get_review_status / get_latest_draft instead of retrying."


class ProposerClient:
    """Wraps httpx with base URL, timeout, and friendly error extraction."""

    def __init__(self, base_url: str | None = None, timeout: float | None = None, api_key: str | None = None) -> None:
        self.base_url = (base_url or get_base_url()).rstrip("/")
        # Every request says it came through MCP, so the audit trail records the channel truthfully.
        headers = {"X-Proposer-Channel": "mcp"}
        # A Proposer with sign-in on takes this server's machine key (PROPOSER_API_KEY); one without ignores it.
        api_key = api_key or get_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout or get_timeout(), headers=headers)

    def auth_headers(self) -> dict[str, str]:
        """The machine-key header this client sends to the backend (empty without a key), for other HTTP clients the
        server builds against the same backend, such as the /files pass-through."""
        key = caller_key.get()
        if key:
            return {"Authorization": f"Bearer {key}"}
        value = self._client.headers.get("Authorization")
        return {"Authorization": value} if value else {}

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        data: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """data is sent as a form, for the few routes that take one.

        timeout replaces the client default for this one call; only the long-running writes pass one. The server
        keeps working on a write whose answer did not arrive in time, so that error says the write is still running and
        tells the caller to poll rather than retry."""
        if "?" in path or "#" in path:
            # httpx reads a `?` or `#` in a path as the start of the query or fragment. A tool argument that carried one
            # could cut off the rest of the path the tool built and reach a route the tool was never meant to (such as
            # a slot's pick route, from a tool that does not pick). No call site needs it: queries go through params=.
            raise ProposerError(
                f"Refusing to send {method} {path!r}: a '?' or '#' in a path starts a query or fragment and changes "
                "the route that is reached. Pass query values as params, and keep ids free of '?' and '#'."
            )
        try:
            response = self._client.request(
                method, path, params=params, json=json, data=data, headers=self.auth_headers() if caller_key.get() else None,
                timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout
            )
        except httpx.HTTPError as exc:
            if timeout is not None and isinstance(exc, httpx.ReadTimeout):
                # The server took the request and is still running it; a retry would start a second write.
                raise ProposerError(f"{method} {path} did not answer within {timeout:g} seconds. {WRITE_STILL_RUNNING}") from exc
            raise ProposerError(
                f"Could not reach the Proposer API at {self.base_url} ({method} {path}): {exc}. "
                "Is the backend running? Set PROPOSER_API_BASE if it lives elsewhere."
            ) from exc

        if response.status_code >= 400:
            said = self._detail(response)
            raise ProposerError(f"{method} {path} -> {response.status_code}: {said}", status=response.status_code, said=said)

        if response.status_code == 204 or not response.content:
            return {"ok": True}

        if "application/json" in response.headers.get("content-type", ""):
            return response.json()
        return response.text

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return response.text or response.reason_phrase
        if isinstance(payload, dict) and "detail" in payload:
            detail = payload["detail"]
            if isinstance(detail, dict) and "message" in detail:
                detail = ProposerClient._structured_detail(detail)
            detail = str(detail)
            report = payload.get("check_report")
            if isinstance(report, dict) and report.get("findings"):
                lines = []
                for finding in report["findings"]:
                    line = f"- [{finding.get('severity')}] {finding.get('id')} in {finding.get('section')}: {finding.get('message')}"
                    if finding.get("excerpt"):
                        line += f' ("{finding['excerpt']}")'
                    lines.append(line)
                detail += "\n" + "\n".join(lines) + "\nFix the draft (update_draft) and retry, or pass force=true to export anyway."
            return detail
        return response.text

    @staticmethod
    def _structured_detail(detail: dict) -> str:
        """A dict detail with a message. The plan-limit refusal (402, it has a code) reads as its message and code;
        any other keeps everything it says after the message, a list one item a line (such as a 422's problems)."""
        if detail.get("code"):
            return f"{detail['message']} ({detail['code']})"
        lines = [str(detail["message"])]
        for key, value in detail.items():
            if key == "message":
                continue
            if isinstance(value, list):
                lines.append(f"{key}:")
                lines.extend(f"- {item}" for item in value)
            else:
                lines.append(f"{key}: {value}")
        return "\n".join(lines)

    def get_backend_json(self, path: str) -> Any:
        """GET a JSON document served at the backend root, outside the /api/v1 prefix (such as /openapi.json)."""
        url = get_backend_root() + path
        try:
            response = httpx.get(url, timeout=self._client.timeout, headers=self._client.headers)
        except httpx.HTTPError as exc:
            raise ProposerError(
                f"Could not reach the Proposer backend at {get_backend_root()} (GET {path}): {exc}. "
                "Is the backend running? Set PROPOSER_API_BASE if it lives elsewhere."
            ) from exc
        if response.status_code >= 400:
            raise ProposerError(f"GET {path} -> {response.status_code}: the Proposer backend did not serve it")
        try:
            return response.json()
        except ValueError as exc:
            raise ProposerError(f"GET {path} did not return JSON from the Proposer backend") from exc

    def get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(
        self, path: str, *, json: Any | None = None, params: dict[str, Any] | None = None, timeout: float | None = None
    ) -> Any:
        return self.request("POST", path, params=params, json=json, timeout=timeout)

    def patch(self, path: str, *, json: Any | None = None) -> Any:
        return self.request("PATCH", path, json=json)

    def put(self, path: str, *, json: Any | None = None) -> Any:
        return self.request("PUT", path, json=json)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)
