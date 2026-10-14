"""Thin synchronous HTTP client wrapping the Proposer REST API."""

from __future__ import annotations

from typing import Any

import httpx

from .config import get_base_url, get_timeout


class ProposerError(RuntimeError):
    """Raised when the Proposer API returns an error or is unreachable.

    The message is surfaced to the MCP client as the tool error.
    """


class ProposerClient:
    """Wraps httpx with base URL, timeout, and friendly error extraction."""

    def __init__(self, base_url: str | None = None, timeout: float | None = None) -> None:
        self.base_url = (base_url or get_base_url()).rstrip("/")
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout or get_timeout())

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
    ) -> Any:
        if "?" in path or "#" in path:
            # httpx reads a `?` or `#` in a path as the start of the query or fragment. A tool argument that carried one
            # could cut off the rest of the path the tool built and reach a route the tool was never meant to (such as
            # the UI-only pick route). No call site needs it: queries go through params=.
            raise ProposerError(
                f"Refusing to send {method} {path!r}: a '?' or '#' in a path starts a query or fragment and changes "
                "the route that is reached. Pass query values as params, and keep ids free of '?' and '#'."
            )
        try:
            response = self._client.request(method, path, params=params, json=json)
        except httpx.HTTPError as exc:
            raise ProposerError(
                f"Could not reach the Proposer API at {self.base_url} ({method} {path}): {exc}. "
                "Is the backend running? Set PROPOSER_API_BASE if it lives elsewhere."
            ) from exc

        if response.status_code >= 400:
            raise ProposerError(f"{method} {path} -> {response.status_code}: {self._detail(response)}")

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
            detail = str(payload["detail"])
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

    def get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, *, json: Any | None = None, params: dict[str, Any] | None = None) -> Any:
        return self.request("POST", path, params=params, json=json)

    def patch(self, path: str, *, json: Any | None = None) -> Any:
        return self.request("PATCH", path, json=json)

    def put(self, path: str, *, json: Any | None = None) -> Any:
        return self.request("PUT", path, json=json)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)
