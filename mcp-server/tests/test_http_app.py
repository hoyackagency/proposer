"""HTTP app: bearer token gate, /healthz, Streamable HTTP /mcp."""

import logging

import pytest
from starlette.testclient import TestClient

from proposer_mcp import http_app
from proposer_mcp.config import get_token
from proposer_mcp.http_app import create_app
from tests.test_planning_tools import FakeClient

TOKEN = "t" * 40
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def make_client() -> TestClient:
    return TestClient(create_app(FakeClient(), TOKEN), base_url="http://localhost")


def rpc(method: str, params: dict | None = None, id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}


INIT = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "t", "version": "1"}})


def auth(token: str = TOKEN) -> dict:
    return {**MCP_HEADERS, "Authorization": f"Bearer {token}"}


def test_healthz_open_without_token(monkeypatch) -> None:
    monkeypatch.setattr(http_app, "probe_backend", lambda: True)
    with make_client() as c:
        r = c.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True, "backend": True}


def test_healthz_reports_backend_down(monkeypatch) -> None:
    monkeypatch.setattr(http_app, "probe_backend", lambda: False)
    with make_client() as c:
        r = c.get("/healthz")
    assert r.status_code == 503 and r.json() == {"ok": False, "backend": False}


def test_probe_backend_any_failure_is_false(monkeypatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(http_app.httpx, "get", boom)
    assert http_app.probe_backend() is False


def test_mcp_requires_token() -> None:
    with make_client() as c:
        r = c.post("/mcp", json=INIT, headers=MCP_HEADERS)
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert TOKEN not in r.text


@pytest.mark.parametrize("bad", ["x" * 40, TOKEN + " junk", TOKEN + "x", TOKEN[:-1]])
def test_wrong_token_rejected(bad) -> None:
    with make_client() as c:
        r = c.post("/mcp", json=INIT, headers=auth(bad))
    assert r.status_code == 401 and TOKEN not in r.text


def test_token_with_trailing_junk_rejected() -> None:
    with make_client() as c:
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Bearer {TOKEN}  junk"})
    assert r.status_code == 401


def test_non_bearer_scheme_rejected() -> None:
    with make_client() as c:
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Authorization": f"Basic {TOKEN}"})
    assert r.status_code == 401


def test_lowercase_bearer_scheme_accepted() -> None:
    with make_client() as c:
        r = c.post("/mcp", json=rpc("tools/list"), headers={**MCP_HEADERS, "Authorization": f"bearer {TOKEN}"})
    assert r.status_code == 200, r.text
    assert len(r.json()["result"]["tools"]) == 156


def test_tools_list_with_protocol_version_header() -> None:
    with make_client() as c:
        body = rpc("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                            "io.modelcontextprotocol/clientCapabilities": {}}})
        r = c.post("/mcp", json=body, headers={**auth(), "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list"})
    assert r.status_code == 200, r.text
    assert len(r.json()["result"]["tools"]) == 156


def test_websocket_requires_token() -> None:
    from starlette.websockets import WebSocketDisconnect
    with make_client() as c:
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect("/mcp"):
                pass
    assert exc.value.code == 1008


def test_unknown_path_requires_token_too() -> None:
    with make_client() as c:
        assert c.get("/files/anything").status_code == 401


def test_tools_list_over_http() -> None:
    with make_client() as c:
        r = c.post("/mcp", json=rpc("tools/list"), headers=auth())
        assert r.status_code == 200, r.text
        assert len(r.json()["result"]["tools"]) == 156


def test_foreign_host_header_rejected() -> None:
    with TestClient(create_app(FakeClient(), TOKEN), base_url="http://evil.example") as c:
        r = c.post("/mcp", json=INIT, headers=auth())
    assert r.status_code == 421


def test_token_never_logged(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    with make_client() as c:
        c.post("/mcp", json=INIT, headers=MCP_HEADERS)
        c.post("/mcp", json=rpc("tools/list"), headers=auth())
        c.post("/mcp", json=INIT, headers=auth("y" * 40))
    text = "\n".join(r.getMessage() + str(r.args) + str(r.exc_text) for r in caplog.records)
    assert TOKEN not in text and "y" * 40 not in text


@pytest.mark.parametrize("value", [None, "", "x" * 31])
def test_get_token_refuses_short_or_missing(monkeypatch, value) -> None:
    if value is None:
        monkeypatch.delenv("PROPOSER_MCP_TOKEN", raising=False)
    else:
        monkeypatch.setenv("PROPOSER_MCP_TOKEN", value)
    with pytest.raises(RuntimeError, match="PROPOSER_MCP_TOKEN must be set and at least 32 characters") as exc:
        get_token()
    assert "x" * 31 not in str(exc.value)


def test_create_app_refuses_short_token() -> None:
    with pytest.raises(RuntimeError, match="at least 32 characters") as exc:
        create_app(FakeClient(), "short")
    assert "short" not in str(exc.value)


def test_config_getters(monkeypatch) -> None:
    from proposer_mcp import config
    monkeypatch.delenv("PROPOSER_MCP_PORT", raising=False)
    monkeypatch.setenv("PROPOSER_MCP_ALLOWED_HOSTS", "a.ts.net, b.ts.net,localhost")
    monkeypatch.setenv("PROPOSER_MCP_PUBLIC_URL", "https://x.ts.net/")
    monkeypatch.setenv("PROPOSER_API_BASE", "http://backend:8000/api/v1/")
    assert config.get_port() == 8810
    assert config.get_allowed_hosts() == ["localhost", "127.0.0.1", "a.ts.net", "b.ts.net"]
    assert config.get_public_url() == "https://x.ts.net"
    assert config.get_backend_root() == "http://backend:8000"


def test_main_keepalive_covers_long_calls(monkeypatch) -> None:
    seen = {}
    monkeypatch.setenv("PROPOSER_MCP_TOKEN", TOKEN)
    monkeypatch.setattr(http_app.uvicorn, "run", lambda app, **kw: seen.update(kw))
    http_app.main()
    assert seen["timeout_keep_alive"] >= 660 and seen["host"] == "0.0.0.0"


# --- Proposer API keys (prop_...) and any-host -------------------------------------------------------------------

KEY = "prop_" + "k" * 40


class KeyRecordingClient(FakeClient):
    """Records which caller key each backend call ran as."""

    def __init__(self) -> None:
        super().__init__()
        self.keys: list[str | None] = []

    def request(self, method, path, *, params=None, json=None, timeout=None):
        from proposer_mcp.client import caller_key

        self.keys.append(caller_key.get())
        return super().request(method, path, params=params, json=json, timeout=timeout)


def key_app(verify=lambda k: k == KEY, client=None):
    return TestClient(create_app(client or FakeClient(), TOKEN, verify=verify), base_url="http://localhost")


def call_list_proposals(c: TestClient, headers: dict):
    c.post("/mcp", json=INIT, headers=headers)
    return c.post("/mcp", json=rpc("tools/call", {"name": "list_proposals", "arguments": {}}, id=2), headers=headers)


@pytest.mark.parametrize("header", ["Authorization", "X-API-Key"])
def test_valid_api_key_is_accepted_and_forwarded(header) -> None:
    client = KeyRecordingClient()
    value = f"Bearer {KEY}" if header == "Authorization" else KEY
    with key_app(client=client) as c:
        r = call_list_proposals(c, {**MCP_HEADERS, header: value})
    assert r.status_code == 200, r.text
    assert client.keys and set(client.keys) == {KEY}


def test_mcp_token_calls_run_as_the_server_key() -> None:
    client = KeyRecordingClient()
    with key_app(client=client) as c:
        r = call_list_proposals(c, auth())
    assert r.status_code == 200 and client.keys and set(client.keys) == {None}


def test_unknown_api_key_is_refused() -> None:
    with key_app(verify=lambda k: False) as c:
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "X-API-Key": KEY})
    assert r.status_code == 401 and KEY not in r.text


def test_key_in_query_string_is_not_read() -> None:
    with key_app() as c:
        r = c.post(f"/mcp?token={KEY}", json=INIT, headers=MCP_HEADERS)
    assert r.status_code == 401


def test_non_prop_value_is_never_sent_to_the_backend() -> None:
    seen: list[str] = []
    with key_app(verify=lambda k: seen.append(k) or True) as c:
        r = c.post("/mcp", json=INIT, headers=auth("not-a-key-and-not-the-token"))
    assert r.status_code == 401 and seen == []


def test_key_verification_is_cached() -> None:
    seen: list[str] = []
    with key_app(verify=lambda k: seen.append(k) or True) as c:
        for _ in range(3):
            assert c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "X-API-Key": KEY}).status_code == 200
    assert seen == [KEY]


def test_verify_api_key_needs_sign_in_on(monkeypatch) -> None:
    class R:
        def __init__(self, code, body):
            self.status_code, self._body = code, body

        def json(self):
            return self._body

    monkeypatch.setattr(http_app.httpx, "get", lambda *a, **k: R(200, {"auth": "on", "via": "api_key"}))
    assert http_app.verify_api_key(KEY) is True
    monkeypatch.setattr(http_app.httpx, "get", lambda *a, **k: R(200, {"auth": "off"}))
    assert http_app.verify_api_key(KEY) is False
    monkeypatch.setattr(http_app.httpx, "get", lambda *a, **k: R(401, {}))
    assert http_app.verify_api_key(KEY) is False


def test_star_allows_any_host(monkeypatch) -> None:
    monkeypatch.setenv("PROPOSER_MCP_ALLOWED_HOSTS", "*")
    with TestClient(create_app(FakeClient(), TOKEN), base_url="http://anything.example:8810") as c:
        r = c.post("/mcp", json=INIT, headers=auth())
    assert r.status_code == 200


def test_unlisted_host_still_refused_without_star(monkeypatch) -> None:
    monkeypatch.delenv("PROPOSER_MCP_ALLOWED_HOSTS", raising=False)
    with TestClient(create_app(FakeClient(), TOKEN), base_url="http://anything.example:8810") as c:
        r = c.post("/mcp", json=INIT, headers=auth())
    assert r.status_code == 421


def test_real_client_sends_the_caller_key_instead_of_its_own() -> None:
    import httpx

    from proposer_mcp.client import ProposerClient, caller_key

    sent: list[str | None] = []
    client = ProposerClient(base_url="http://backend/api/v1", api_key="prop_server_own_key_xxxxxxxxxxxxxxxxxxxxxx")
    client._client = httpx.Client(
        base_url=client.base_url, headers=client._client.headers,
        transport=httpx.MockTransport(lambda req: sent.append(req.headers.get("authorization")) or httpx.Response(200, json={})),
    )
    client.request("GET", "/proposals")
    reset = caller_key.set(KEY)
    try:
        client.request("GET", "/proposals")
        assert client.auth_headers() == {"Authorization": f"Bearer {KEY}"}
    finally:
        caller_key.reset(reset)
    assert sent == ["Bearer prop_server_own_key_xxxxxxxxxxxxxxxxxxxxxx", f"Bearer {KEY}"]


@pytest.mark.parametrize("bad", ["prop_short", "prop_" + "k" * 41, "prop_" + "k" * 39 + "!"])
def test_malformed_prop_key_never_reaches_the_backend(bad) -> None:
    seen: list[str] = []
    with key_app(verify=lambda k: seen.append(k) or True) as c:
        r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "X-API-Key": bad})
    assert r.status_code == 401 and seen == []


def test_key_cache_is_bounded(monkeypatch) -> None:
    monkeypatch.setattr(http_app, "KEY_CACHE_MAX", 5)
    app = create_app(FakeClient(), TOKEN, verify=lambda k: False)
    with TestClient(app, base_url="http://localhost") as c:
        for i in range(12):
            c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "X-API-Key": "prop_" + f"{i:040d}"})
        auth_mw = app.middleware_stack
        while not isinstance(auth_mw, http_app.BearerAuth):
            auth_mw = auth_mw.app
        assert len(auth_mw._seen) <= 5


class FakeClock:
    """time.monotonic for the MCP gate's key cache, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    import types

    fake = FakeClock()
    monkeypatch.setattr(http_app, "time", types.SimpleNamespace(monotonic=fake.monotonic))
    return fake


def key_post(c: TestClient):
    return c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "X-API-Key": KEY})


def test_revoked_key_is_refused_once_the_10_second_positive_cache_expires(clock) -> None:
    """D-17 (phase 10): a valid key is checked again after 10 seconds; revoked meanwhile, it is refused."""
    backend = {"ok": True}
    seen: list[str] = []
    with key_app(verify=lambda k: seen.append(k) or backend["ok"]) as c:
        assert key_post(c).status_code == 200
        backend["ok"] = False  # the key is revoked in the Proposer API
        clock.now += 10.01
        r = key_post(c)
    assert r.status_code == 401 and seen == [KEY, KEY]
    assert http_app.KEY_OK_SECONDS == 10.0


def test_valid_key_is_not_reverified_within_10_seconds(clock) -> None:
    """The load bound stays: within the window a cached valid key costs no backend read."""
    seen: list[str] = []
    with key_app(verify=lambda k: seen.append(k) or True) as c:
        for step in (0.0, 5.0, 4.99):
            clock.now += step
            assert key_post(c).status_code == 200
    assert seen == [KEY]


def test_refused_key_stays_refused_for_key_bad_seconds(clock) -> None:
    """A refused key is cached as refused for KEY_BAD_SECONDS, as before, then checked again."""
    backend = {"ok": False}
    seen: list[str] = []
    with key_app(verify=lambda k: seen.append(k) or backend["ok"]) as c:
        assert key_post(c).status_code == 401
        backend["ok"] = True
        clock.now += http_app.KEY_BAD_SECONDS - 0.01
        assert key_post(c).status_code == 401
        assert seen == [KEY]
        clock.now += 0.02
        assert key_post(c).status_code == 200
    assert seen == [KEY, KEY] and http_app.KEY_BAD_SECONDS == 10.0


def test_delegated_bearer_is_checked_and_forwarded():
    token = "nsd_header.payload.signature"
    client = KeyRecordingClient()
    seen = []
    with key_app(verify=lambda k: seen.append(k) or k == token, client=client) as c:
        for bad in ("nsd_invalid", "nsd_a..b", "nsd_" + "a" * 2048 + ".b.c"):
            assert c.post("/mcp", json=INIT, headers=auth(bad)).status_code == 401
        assert seen == []
        assert call_list_proposals(c, auth(token)).status_code == 200
        assert seen == [token] and set(client.keys) == {token}
