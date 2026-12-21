import httpx
import pytest

from tests.test_http_app import (
    INIT,
    MCP_HEADERS,
    KeyRecordingClient,
    auth,
    call_list_proposals,
    key_app,
)

PUBLIC = "https://mcp.example"
CONSENT = "https://app.example/consent"
META = "/.well-known/oauth-protected-resource"


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("PROPOSER_MCP_PUBLIC_URL", PUBLIC)
    monkeypatch.setenv("PROPOSER_MCP_CONSENT_URL", CONSENT)
    monkeypatch.setenv("PROPOSER_MCP_OAUTH_SECRET", "test-secret")
    sent = []

    async def proxy(self, request):
        sent.append(request)
        if request.url.path.endswith("/authorize"):
            return httpx.Response(302, headers={"Location": CONSENT + "?request=123"})
        return httpx.Response(200, json={"ok": True}, headers={"Cache-Control": "no-store", "Set-Cookie": "ignored"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", proxy)
    return sent


def test_discovery_and_proxy(enabled):
    with key_app() as client:
        response = client.post("/mcp", json=INIT, headers=MCP_HEADERS)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == f'Bearer resource_metadata="{PUBLIC}{META}/mcp", scope="proposals"'
        for path in (META, META + "/mcp"):
            assert client.get(path).json() == {
                "resource": PUBLIC + "/mcp", "authorization_servers": [PUBLIC],
                "scopes_supported": ["proposals", "setup"], "resource_documentation": PUBLIC + "/docs/connect"}
        assert client.get("/.well-known/oauth-authorization-server").json() == {"ok": True}
        query = "foo=1&state=ab%2Bcd"
        authz = client.get("/authorize?" + query, follow_redirects=False)
        assert authz.status_code == 302 and authz.headers["location"] == CONSENT + "?request=123"
        assert enabled[-1].url.query == query.encode()
        token = client.post("/token", data={"code": "example"}, headers={"Authorization": "Basic Zm9vOmJhcg=="})
        assert token.headers["cache-control"] == "no-store" and "set-cookie" not in token.headers
        assert enabled[-1].content == b"code=example"
        assert enabled[-1].headers["authorization"] == "Basic Zm9vOmJhcg=="
        for upstream in enabled:
            assert upstream.url.path.startswith("/api/v1/oauth/as/")
            assert upstream.headers["x-proposer-oauth-secret"] == "test-secret"
            assert upstream.headers["x-proposer-oauth-issuer"] == PUBLIC
            assert upstream.headers["x-proposer-oauth-consent"] == CONSENT


def test_preflight_bounds_and_host(enabled):
    with key_app() as client:
        for path in ("/token", "/register", "/revoke", META):
            assert client.options(path).headers["access-control-allow-origin"] == "*"
            assert client.get(path, headers={"Host": "outside.example"}).status_code == 421
        assert client.options("/authorize").status_code == 405
        assert client.post("/register", content=b"a"*16385).status_code == 413
        assert client.post("/token", json={}).status_code == 415
        assert not enabled


def test_docs_and_forwarding(enabled):
    token = "poa_" + "s"*40
    calls = []
    observer = KeyRecordingClient()
    with key_app(verify=lambda k: calls.append(k) or k == token, client=observer) as client:
        guide = client.get("/docs/connect")
        for text in (PUBLIC + "/mcp", "ChatGPT", "claude.ai", "Claude Desktop", "Claude Code", "Cursor"):
            assert text in guide.text
        assert "Settings → Proposals" in guide.text
        assert "Members and viewers can open Connected apps directly" in guide.text
        assert "Owners can find Connected apps under MCP access" in guide.text
        assert "test-secret" not in guide.text
        for path in ("/docs", "/docs/skill"):
            assert client.get(path).status_code == 401
        assert client.post("/mcp", json=INIT, headers=auth("poa_bad")).status_code == 401
        assert calls == []
        assert call_list_proposals(client, auth(token)).status_code == 200
        assert calls == [token, token] and set(observer.keys) == {token}


def test_disabled_with_missing_setting(enabled, monkeypatch):
    monkeypatch.delenv("PROPOSER_MCP_OAUTH_SECRET")
    with key_app() as client:
        assert client.get(META).status_code == 401
        assert client.get("/mcp").headers["www-authenticate"] == "Bearer"
        assert client.post("/token").status_code == 401
    assert not enabled


def test_revoked_oauth_token_is_rechecked_on_next_request(enabled):
    active = [True, False]
    with key_app(verify=lambda k: active.pop(0)) as client:
        for status in (200, 401):
            response = client.post("/mcp", json=INIT, headers=auth("poa_" + "z" * 40))
            assert response.status_code == status
