# ruff: noqa: F401,F811
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.services import client_metadata as cm
from app.services.setup_fill import fetch
from tests.test_oauth_routes import (
    AS,
    BASE,
    HEADERS,
    ISSUER,
    RESOURCE,
    VERIFIER,
    authorize,
    http,
    request_id,
    user,
)

CLIENT = "https://chatgpt.com/oauth/client.json"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
JWKS = "https://chatgpt.com/oauth/jwks.json"
DOCUMENT = {"client_id": CLIENT, "client_name": "ChatGPT", "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": "private_key_jwt", "jwks_uri": JWKS,
            "token_endpoint_auth_signing_alg": "RS256", "token_endpoint_auth_methods_supported": ["none", "private_key_jwt"],
            "grant_types": ["authorization_code", "refresh_token"]}


def test_metadata_limits_and_pinning(monkeypatch):
    calls = []
    def respond(request):
        calls.append(request)
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == request.extensions["sni_hostname"] == "chatgpt.com"
        return replies.pop(0)

    monkeypatch.setattr(fetch, "resolve_host", lambda host: ["93.184.216.34"] if host == "chatgpt.com" else ["127.0.0.1"])
    monkeypatch.setattr(fetch, "new_client", lambda: httpx.Client(transport=httpx.MockTransport(respond)))
    replies = [httpx.Response(302, headers={"Location": CLIENT}), httpx.Response(200, text="{}"),
               httpx.Response(200, json={"big": "a"*65536}), httpx.Response(200, json=DOCUMENT)]
    for url in ("http://chatgpt.com/client", "https://chatgpt.com:8443/client", "https://localhost/client",
                "https://127.0.0.1/client", CLIENT, CLIENT, CLIENT):
        with pytest.raises(ValueError):
            cm.fetch_document(url)
    assert cm.fetch_document(CLIENT) == DOCUMENT and len(calls) == 4


def test_document_validation():
    for changes in ({"client_id": "https://another.example/id"}, {"redirect_uris": ["http://bad.example"]},
                    {"jwks_uri": "http://bad.example"}, {"token_endpoint_auth_method": "client_secret_post"}):
        with pytest.raises(ValueError):
            cm.validate_document(CLIENT, {**DOCUMENT, **changes})


def _code(http):
    rid = request_id(http, DOCUMENT, redirect_uri=CALLBACK)
    response = http.post(f"{BASE}/requests/{rid}/decision", json={"allow": True})
    assert response.status_code == 200
    redirect = response.json()["redirect_to"]
    assert redirect.startswith(CALLBACK + "?")
    return parse_qs(urlsplit(redirect).query)["code"][0]


def exchange(http, code, **extra):
    return http.post(AS + "/token", headers=HEADERS, data={"client_id": CLIENT, "grant_type": "authorization_code",
                     "redirect_uri": CALLBACK, "resource": RESOURCE, "code_verifier": VERIFIER, "code": code, **extra})


def test_public_document_flow_and_cache(http, user, monkeypatch):
    calls = []
    monkeypatch.setattr(cm, "fetch_document", lambda url: calls.append(url) or DOCUMENT)
    response = exchange(http, _code(http))
    assert response.status_code == 200, response.text
    token = response.json()["access_token"]
    assert http.get("/api/v1/session", headers={"Authorization": "Bearer " + token}).json()["credential"] == "oauth"
    assert _code(http)
    assert calls == [CLIENT]
    assert authorize(http, DOCUMENT, redirect_uri="https://unlisted.example").status_code == 400


def test_assertion_replay_and_audience(http, user, monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True), "kid": "id", "alg": "RS256"}
    monkeypatch.setattr(cm, "fetch_document", lambda url: {CLIENT: DOCUMENT, JWKS: {"keys": [jwk]}}[url])
    def signed(**changes):
        data = {"iss": CLIENT, "sub": CLIENT, "aud": ISSUER + "/token", "jti": str(uuid4()),
                "exp": int(time.time()) + 60, **changes}
        return {"client_assertion_type": cm.ASSERTION, "client_assertion": jwt.encode(data, private, algorithm="RS256",
                                                                                   headers={"kid": "id"})}
    code = _code(http)
    for invalid in (signed(aud=ISSUER), signed(sub=ISSUER), signed(exp=int(time.time()) + 600)):
        assert exchange(http, code, **invalid).json()["error"] == "invalid_client"
    valid = signed()
    assert exchange(http, code, **valid).status_code == 200
    assert exchange(http, _code(http), **valid).json()["error"] == "invalid_client"


def _issuer_key(kid):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True)

    def assertion():
        claims = {"iss": CLIENT, "sub": CLIENT, "aud": ISSUER + "/token",
                  "jti": str(uuid4()), "exp": int(time.time()) + 60}
        return {"client_assertion_type": cm.ASSERTION,
                "client_assertion": jwt.encode(claims, private, algorithm="RS256", headers={"kid": kid})}

    return {**public, "kid": kid, "alg": "RS256"}, assertion


def test_first_rotation_is_immediate_and_later_misses_share_a_cooldown(http, user, monkeypatch):
    from datetime import timedelta

    first, sign_first = _issuer_key("first")
    second, sign_second = _issuer_key("second")
    third, sign_third = _issuer_key("third")
    replies = iter([[first], [second], [third]])
    calls = []

    def fetch_keys(url):
        if url == CLIENT:
            return DOCUMENT
        calls.append(url)
        return {"keys": next(replies)}

    start = cm.now()
    monkeypatch.setattr(cm, "fetch_document", fetch_keys)
    monkeypatch.setattr(cm, "now", lambda: start)
    assert exchange(http, _code(http), **sign_first()).status_code == 200
    assert exchange(http, _code(http), **sign_second()).status_code == 200
    assert exchange(http, _code(http), **sign_second()).status_code == 200
    code = _code(http)
    for signed in (sign_first, sign_third):
        assert exchange(http, code, **signed()).json() == {"error": "invalid_client"}
    assert calls == [JWKS, JWKS]
    monkeypatch.setattr(cm, "now", lambda: start + timedelta(seconds=61))
    assert exchange(http, code, **sign_third()).status_code == 200
    assert calls == [JWKS, JWKS, JWKS]


@pytest.mark.parametrize("response", [None, {"keys": []}, {"keys": [{"d": "invalid"}]}])
def test_failed_rotation_throttles_retries_and_preserves_cached_key(http, user, monkeypatch, response):
    first, sign_first = _issuer_key("first")
    _, sign_second = _issuer_key("second")
    calls = []

    def fetch_keys(url):
        if url == CLIENT:
            return DOCUMENT
        calls.append(url)
        if len(calls) == 1:
            return {"keys": [first]}
        if response is None:
            raise ValueError("Temporary failure")
        return response

    monkeypatch.setattr(cm, "fetch_document", fetch_keys)
    assert exchange(http, _code(http), **sign_first()).status_code == 200
    code = _code(http)
    for _ in range(2):
        assert exchange(http, code, **sign_second()).json() == {"error": "invalid_client"}
    assert exchange(http, code, **sign_first()).status_code == 200
    assert calls == [JWKS, JWKS]
