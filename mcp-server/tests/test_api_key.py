# mcp-server/tests/test_api_key.py
"""The machine key (NRST-26): PROPOSER_API_KEY goes on every request as a bearer; without it nothing is sent."""

import httpx

from proposer_mcp.client import ProposerClient


def _sent_authorization(client: ProposerClient) -> str | None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"ok": True})

    client._client._transport = httpx.MockTransport(handler)
    client.request("GET", "/clients")
    return seen[0]


def test_the_key_from_the_environment_is_sent_as_a_bearer(monkeypatch):
    monkeypatch.setenv("PROPOSER_API_KEY", " prop_abc ")
    assert _sent_authorization(ProposerClient(base_url="http://proposer.test")) == "Bearer prop_abc"


def test_without_a_key_no_authorization_is_sent(monkeypatch):
    monkeypatch.delenv("PROPOSER_API_KEY", raising=False)
    assert _sent_authorization(ProposerClient(base_url="http://proposer.test")) is None
