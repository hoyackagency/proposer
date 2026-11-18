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


def test_root_level_gets_carry_the_key_too(monkeypatch):
    """/openapi.json (read by get_proposal_library) lives outside /api/v1 but still goes out with the bearer."""
    monkeypatch.setenv("PROPOSER_API_KEY", "prop_abc")
    monkeypatch.setenv("PROPOSER_API_BASE", "http://proposer.test/api/v1")
    seen: list[tuple[str, str | None]] = []

    def fake_get(url, timeout=None, headers=None):
        seen.append((url, (headers or {}).get("Authorization")))
        return httpx.Response(200, json={"openapi": "3.1.0"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    assert ProposerClient().get_backend_json("/openapi.json") == {"openapi": "3.1.0"}
    assert seen == [("http://proposer.test/openapi.json", "Bearer prop_abc")]
